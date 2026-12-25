"""Parallel ATS job-discovery engine.

Reads ``ats-targets.yaml``, queries each verified company's public JSON
endpoint in parallel, and filters the roles by title, location, and freshness.
Optionally dedupes against a ``seen.json`` of roles you've already applied to
or declined, and against the backlog in your opportunities spreadsheet. Emits a ranked JSON candidate list on stdout.

Supported ATS platforms: Greenhouse, Lever, Ashby, SmartRecruiters, Workday,
HiBob, Rippling, Freshteam, Oracle Recruiting Cloud, plus the Amazon, Apple and
Netflix careers APIs.

Usage:
    python3 discover.py                    # discover + print JSON to stdout
    python3 discover.py --pretty           # human-readable summary
    python3 discover.py --max-age N        # override freshness cutoff (days)
    python3 discover.py --seen seen.json   # dedupe against prior applications
    python3 discover.py --opps "TPM opportunities.xlsx"   # skip backlog roles
"""

import argparse
import concurrent.futures
import datetime as dt
import html
import http.client
import http.cookiejar
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

import yaml

import config
import title_filter
from normalize import normalize_title, normalize_company

_HERE = os.path.dirname(os.path.abspath(__file__))
YAML_PATH = os.path.join(_HERE, "ats-targets.yaml")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _fetch(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT})
        with urllib.request.urlopen(req, timeout=config.HTTP_TIMEOUT) as r:
            return r.read().decode("utf-8", errors="ignore")
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        return None


def _post_json(url, payload):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "User-Agent": config.USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=config.HTTP_TIMEOUT) as r:
            return r.read().decode("utf-8", errors="ignore")
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        return None


def _strip_html(s):
    if not s:
        return ""
    # Some ATSes double-escape content (&amp;mdash;). Loop until stable.
    for _ in range(3):
        new = html.unescape(s)
        if new == s:
            break
        s = new
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# ---------------------------------------------------------------------------
# Salary parsing — currency-aware.
# ---------------------------------------------------------------------------

# Salary digit shape: comma-separated (120,000) OR plain int (120000) OR K-suffix.
_SALARY_NUM = r"(?:\d{2,3}(?:[,\.]\d{3})+|\d{4,7}|\d{2,3}[KkMm])(?:\.\d+)?"
_SALARY_RX = re.compile(
    r"(?:(?P<cur1>USD|CAD|US\$|C\$|\$))?\s*"
    r"(?P<min>" + _SALARY_NUM + r")"
    r"\s*(?:[-–—]|to|\bto\b)\s*"
    r"(?:(?P<cur2>USD|CAD|US\$|C\$|\$))?\s*"
    r"(?P<max>" + _SALARY_NUM + r")"
    r"(?:\s*(?P<cur3>USD|CAD))?",
)


def _looks_home(location):
    """True if the location string carries any home-region signal — used only
    to guess currency when a salary band uses a bare '$'."""
    return bool(
        config.PREFERRED.search(location)
        or config.HOME_COUNTRY.search(location)
        or config.CONDITIONAL.search(location)
        or config.CONDITIONAL_ABBR.search(location)
        or config.HOME_OTHER.search(location)
    )


def _to_int(n):
    """Convert '120,000' / '120K' / '120k' to int."""
    n = n.replace(",", "").replace(".", "")
    if n.lower().endswith("k"):
        return int(n[:-1]) * 1000
    if n.lower().endswith("m"):
        return int(n[:-1]) * 1_000_000
    return int(n)


def _parse_salary(salary_string, content="", location=""):
    """Parse a salary string (or fall back to JD content).

    Returns {min, max, currency, raw} normalized into the home currency, or
    None. Prefers a home-country-specific band in multi-region JDs.
    """
    candidates = []
    if salary_string:
        candidates.append(salary_string)
    if content:
        home_idx = re.search(r"(?i)\bcanada\b", content)
        if home_idx:
            candidates.append(content[home_idx.start():home_idx.start() + 800])
        candidates.append(content)

    for text in candidates:
        if not text:
            continue
        for m in _SALARY_RX.finditer(text):
            try:
                lo = _to_int(m.group("min"))
                hi = _to_int(m.group("max"))
            except (ValueError, TypeError):
                continue
            if lo < 30_000 or hi > 5_000_000 or lo > hi:
                continue  # likely not a salary (hours, IDs, equity, etc.)

            cur_token = (m.group("cur1") or m.group("cur2") or m.group("cur3") or "").upper()
            if "CAD" in cur_token or cur_token == "C$":
                currency = "CAD"
            elif "USD" in cur_token or cur_token == "US$":
                currency = "USD"
            elif _looks_home(location):
                # Bare "$" in a home-region role → assume home currency.
                currency = "CAD"
            else:
                currency = "USD"

            factor = 1.0 if currency == "CAD" else config.USD_TO_CAD
            return {
                "min": int(lo * factor),
                "max": int(hi * factor),
                "currency": currency,
                "raw": m.group(0).strip(),
            }
    return None


# ---------------------------------------------------------------------------
# Per-ATS adapters — normalize each payload into a common role dict.
# ---------------------------------------------------------------------------

def _parse_greenhouse(company, slug, body):
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    roles = []
    for job in data.get("jobs", []):
        location = (job.get("location") or {}).get("name", "")
        content = _strip_html(job.get("content", ""))[:6000]
        salary_string = ""
        salary_parsed = None
        for meta in job.get("metadata") or []:
            name = (meta.get("name") or "").lower()
            value = meta.get("value")
            if not ("salary" in name or "pay" in name or "compensation" in name):
                continue
            if isinstance(value, dict) and value.get("min_value") and value.get("max_value"):
                try:
                    lo = float(value["min_value"])
                    hi = float(value["max_value"])
                    cur = (value.get("unit") or "USD").upper()
                    factor = 1.0 if cur == "CAD" else config.USD_TO_CAD
                    salary_parsed = {
                        "min": int(lo * factor),
                        "max": int(hi * factor),
                        "currency": cur,
                        "raw": f"{cur} {int(lo):,} - {int(hi):,}",
                    }
                    salary_string = salary_parsed["raw"]
                except (ValueError, TypeError):
                    pass
            elif value:
                salary_string = str(value)
            break
        if not salary_parsed:
            salary_parsed = _parse_salary(salary_string, content, location)
        roles.append({
            "company": company, "ats": "greenhouse", "ats_slug": slug,
            "title": job.get("title", ""), "location": location,
            "url": job.get("absolute_url", ""), "updated_at": job.get("updated_at", ""),
            "salary": salary_string, "salary_parsed": salary_parsed, "content": content,
        })
    return roles


def _parse_lever(company, slug, body):
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    roles = []
    for job in data:
        cats = job.get("categories") or {}
        location = cats.get("location") or ""
        workplace = job.get("workplaceType") or ""
        if workplace and workplace.lower() == "remote" and "remote" not in location.lower():
            location = f"Remote — {location}".strip(" —")
        ts = job.get("createdAt") or 0  # unix ms
        updated_iso = ""
        if ts:
            try:
                updated_iso = dt.datetime.utcfromtimestamp(ts / 1000).isoformat() + "Z"
            except (ValueError, OSError):
                pass
        content = _strip_html(job.get("descriptionPlain") or job.get("description", ""))[:6000]
        sr = job.get("salaryRange") or {}
        salary_string = ""
        if isinstance(sr, dict) and sr.get("min") and sr.get("max"):
            cur = sr.get("currency") or ""
            salary_string = f"{cur} {sr['min']} - {sr['max']}".strip()
        roles.append({
            "company": company, "ats": "lever", "ats_slug": slug,
            "title": job.get("text", ""), "location": location,
            "url": job.get("hostedUrl", ""), "updated_at": updated_iso,
            "salary": salary_string,
            "salary_parsed": _parse_salary(salary_string, content, location),
            "content": content,
        })
    return roles


def _parse_ashby(company, slug, body):
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    roles = []
    for job in data.get("jobs", []):
        locs = [job.get("location") or ""]
        for sl in job.get("secondaryLocations") or []:
            ln = sl.get("location")
            if ln:
                locs.append(ln)
        location = " / ".join(l for l in locs if l)
        if job.get("isRemote") and "remote" not in location.lower():
            location = (location + " — Remote") if location else "Remote"

        salary = ""
        comp = job.get("compensation") or {}
        if isinstance(comp, dict):
            salary = comp.get("compensationTierSummary") or ""
        salary_parsed = None
        tiers = comp.get("compensationTiers") if isinstance(comp, dict) else None
        if isinstance(tiers, list):
            for tier in tiers:
                for c in (tier.get("components") or []):
                    if c.get("compensationType") == "Salary" and c.get("minValue") and c.get("maxValue"):
                        cur = (c.get("currencyCode") or "USD").upper()
                        factor = 1.0 if cur == "CAD" else config.USD_TO_CAD
                        salary_parsed = {
                            "min": int(c["minValue"] * factor),
                            "max": int(c["maxValue"] * factor),
                            "currency": cur, "raw": salary,
                        }
                        break
                if salary_parsed:
                    break
        if not salary_parsed:
            salary_parsed = _parse_salary(salary, "", location)
        content = _strip_html(job.get("descriptionHtml") or job.get("descriptionPlain", ""))[:6000]
        roles.append({
            "company": company, "ats": "ashby", "ats_slug": slug,
            "title": job.get("title", ""), "location": location,
            "url": job.get("jobUrl", ""),
            "updated_at": job.get("publishedAt") or job.get("updatedAt", ""),
            "salary": salary, "salary_parsed": salary_parsed, "content": content,
        })
    return roles


def _parse_smartrecruiters(company, slug, body):
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    roles = []
    for job in data.get("content", []):
        loc = job.get("location") or {}
        parts = [loc.get("fullLocation")] if loc.get("fullLocation") else [
            loc.get("city"), loc.get("region"), loc.get("country", "").upper()
        ]
        location = ", ".join(p for p in parts if p)
        if loc.get("remote") and "remote" not in location.lower():
            location = f"{location} — Remote" if location else "Remote"
        roles.append({
            "company": company, "ats": "smartrecruiters", "ats_slug": slug,
            "title": job.get("name", ""), "location": location,
            "url": f"https://jobs.smartrecruiters.com/{slug}/{job.get('id', '')}",
            "updated_at": job.get("releasedDate", ""),
            "salary": "", "salary_parsed": None,  # list endpoint omits comp
            "content": "",  # list endpoint omits JD; fetch URL if needed
        })
    return roles


_RELATIVE_AGE_RX = re.compile(r"(\d+)\s*\+?\s*(day|week|month)s?", re.IGNORECASE)


def _workday_age_days(posted_on):
    """Workday returns relative strings like 'Posted 5 Days Ago'."""
    if not posted_on:
        return None
    s = posted_on.lower()
    if "today" in s or "yesterday" in s:
        return 0 if "today" in s else 1
    m = _RELATIVE_AGE_RX.search(s)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    return {"day": n, "week": n * 7, "month": n * 30}.get(unit)


def _parse_workday(company, tenant, wd_host, board, body):
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    roles = []
    for job in data.get("jobPostings", []):
        path = job.get("externalPath") or ""
        url = f"https://{tenant}.{wd_host}.myworkdayjobs.com/en-US/{board}{path}"
        age = _workday_age_days(job.get("postedOn", ""))
        updated_iso = ""
        if age is not None:
            d = dt.datetime.utcnow() - dt.timedelta(days=age)
            updated_iso = d.strftime("%Y-%m-%dT%H:%M:%S")
        roles.append({
            "company": company, "ats": "workday", "ats_slug": f"{tenant}/{board}",
            "title": job.get("title", ""), "location": job.get("locationsText", ""),
            "url": url, "updated_at": updated_iso,
            "salary": "", "salary_parsed": None, "content": "",
        })
    return roles


def _parse_hibob(company, slug, body):
    """HiBob careers board — /api/job-ad returns {jobAdDetails: [...]}. Each job
    carries HTML description/responsibilities/requirements/benefits, a
    workspaceType (Remote/Hybrid/Onsite), site/country, publishedAt, and optional
    payTransparency* comp fields. Salary, when present, usually lives in the
    benefits HTML rather than the structured fields, so fall back to regex."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    roles = []
    for job in data.get("jobAdDetails", []):
        location = (job.get("site") or job.get("country") or "").strip()
        ws = (job.get("workspaceType") or "").strip()
        if ws and ws.lower() not in location.lower():
            location = f"{location} — {ws}" if location else ws

        salary = ""
        salary_parsed = None
        smin = job.get("payTransparencyMinSalary")
        smax = job.get("payTransparencyMaxSalary")
        if smin and smax:
            cur = (job.get("payTransparencySalaryCurrency") or "USD").upper()
            factor = 1.0 if cur == "CAD" else config.USD_TO_CAD
            try:
                salary = f"{smin}-{smax} {cur}"
                salary_parsed = {
                    "min": int(_to_int(str(smin)) * factor),
                    "max": int(_to_int(str(smax)) * factor),
                    "currency": cur, "raw": salary,
                }
            except (ValueError, TypeError):
                salary_parsed = None
        benefits = job.get("benefits") or ""
        content = _strip_html(" ".join(filter(None, [
            job.get("description"), job.get("responsibilities"),
            job.get("requirements"), benefits,
        ])))[:6000]
        if not salary_parsed:
            salary_parsed = _parse_salary(_strip_html(benefits), content, location)
            if salary_parsed:
                salary = salary_parsed.get("raw", "")

        # HiBob emits nanosecond precision (9 fractional digits); strptime's %f
        # caps at 6, so trim the fraction or the freshness gate can't parse it.
        pub = re.sub(r"(\.\d{6})\d+", r"\1", job.get("publishedAt", "") or "")

        jid = job.get("id", "")
        base = f"https://{slug}.careers.hibob.com/jobs"
        roles.append({
            "company": company, "ats": "hibob", "ats_slug": slug,
            "title": job.get("title", ""), "location": location,
            "url": f"{base}/{jid}" if jid else base,
            "updated_at": pub,
            "salary": salary, "salary_parsed": salary_parsed, "content": content,
        })
    return roles


def _query_hibob(company, slug):
    """HiBob's /api/job-ad is Cloudflare-gated: GET the public careers page first
    to pick up the __cf_bm cookie, then fetch the JSON reusing it — without the
    handshake the API returns 401. Still no login and no API key. `slug` is the
    careers subdomain (e.g. 'evenergy' → evenergy.careers.hibob.com). Returns None
    on a failed handshake, else the parsed (possibly empty) list."""
    base = f"https://{slug}.careers.hibob.com"
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [
        ("User-Agent", config.USER_AGENT_BROWSER),
        ("Accept", "application/json, text/plain, */*"),
    ]
    try:
        opener.open(f"{base}/jobs", timeout=config.HTTP_TIMEOUT).read()
        req = urllib.request.Request(f"{base}/api/job-ad", headers={"Referer": f"{base}/jobs"})
        body = opener.open(req, timeout=config.HTTP_TIMEOUT).read().decode("utf-8", "ignore")
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        return None
    return _parse_hibob(company, slug, body)


def _iso_from_human_date(s):
    """Parse Amazon-style 'July 23, 2026' / 'Jul 23, 2026' into an ISO string."""
    if not s:
        return ""
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return dt.datetime.strptime(s.strip(), fmt).strftime("%Y-%m-%dT%H:%M:%S")
        except (ValueError, AttributeError):
            continue
    return ""


def _parse_amazon(company, body):
    """amazon.jobs/en/search.json — the search results carry the JD, location,
    and posted date inline, so no per-job fetch is needed. Amazon uses 'Virtual'
    for remote; normalize it so the location filter reads it as remote. The API is
    already country-filtered (config.AMAZON_COUNTRY), so append the country name to
    guarantee the home signal survives (the payload carries a code, not the word)."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    roles = []
    for job in data.get("jobs", []):
        loc = job.get("normalized_location") or job.get("location") or ""
        if "virtual" in loc.lower():
            loc = "Remote — " + loc
        if config.HOME_COUNTRY_NAME.lower() not in loc.lower():
            loc = f"{loc}, {config.HOME_COUNTRY_NAME}".lstrip(", ")
        content = _strip_html(
            (job.get("description_short") or "") + " " + (job.get("basic_qualifications") or "")
        )[:6000]
        path = job.get("job_path") or ""
        url = ("https://www.amazon.jobs" + path) if path.startswith("/") else path
        roles.append({
            "company": company,
            "ats": "amazon",
            "ats_slug": "",
            "title": job.get("title", ""),
            "location": loc,
            "url": url,
            "updated_at": _iso_from_human_date(job.get("posted_date", "")),
            "salary": "",
            "salary_parsed": _parse_salary("", content, loc),
            "content": content,
        })
    return roles


def _parse_netflix(company, body):
    """Netflix runs on Eightfold (/api/apply/v2/jobs). The list endpoint carries
    location + timestamps; job_description is sometimes present, sometimes empty
    (fetch the URL if you need the full JD)."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    roles = []
    for job in data.get("positions", []):
        loc = job.get("location") or ", ".join(job.get("locations") or [])
        if (job.get("work_location_option") or "").lower() == "remote" and "remote" not in loc.lower():
            loc = "Remote — " + loc
        ts = job.get("t_update") or job.get("t_create") or 0
        updated_iso = ""
        if ts:
            try:
                updated_iso = dt.datetime.utcfromtimestamp(int(ts)).strftime("%Y-%m-%dT%H:%M:%S")
            except (ValueError, OSError, TypeError):
                pass
        content = _strip_html(job.get("job_description") or "")[:6000]
        roles.append({
            "company": company,
            "ats": "netflix",
            "ats_slug": "",
            "title": job.get("name", ""),
            "location": loc,
            "url": job.get("canonicalPositionUrl") or f"https://explore.jobs.netflix.net/careers/job/{job.get('id', '')}",
            "updated_at": updated_iso,
            "salary": "",
            "salary_parsed": _parse_salary("", content, loc),
            "content": content,
        })
    return roles


def _parse_apple(company, body):
    """jobs.apple.com/api/v1/search response. Needs the cookie handshake in
    _query_apple to return data (see there). Builds the canonical details URL
    from positionId + slug + team code. postDateInGMT is clean ISO."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    roles = []
    for job in (data.get("res") or {}).get("searchResults", []):
        parts = []
        for L in job.get("locations") or []:
            nm = L.get("name") or L.get("city") or ""
            sp = L.get("stateProvince") or ""
            cn = L.get("countryName") or ""
            joined = ", ".join(p for p in (nm, sp, cn) if p)
            if joined:
                parts.append(joined)
        loc = " / ".join(parts)
        if job.get("homeOffice"):
            loc = ("Remote — " + loc) if loc else "Remote"
        pid = job.get("positionId") or ""
        slug = job.get("transformedPostingTitle") or ""
        team = (job.get("team") or {}).get("teamCode") or ""
        url = f"https://jobs.apple.com/en-ca/details/{pid}/{slug}" + (f"?team={team}" if team else "")
        content = _strip_html(job.get("jobSummary") or "")[:6000]
        roles.append({
            "company": company,
            "ats": "apple",
            "ats_slug": "",
            "title": job.get("postingTitle", ""),
            "location": loc,
            "url": url,
            "updated_at": job.get("postDateInGMT", ""),
            "salary": "",
            "salary_parsed": _parse_salary("", content, loc),
            "content": content,
        })
    return roles


def _iso_from_oracle_date(s):
    """Oracle ORC PostedDate is a clean date like '2026-10-05'. Normalize to the
    adapter's standard 'YYYY-MM-DDTHH:MM:SS' so the downstream age filter parses it."""
    if not s:
        return ""
    try:
        return dt.datetime.strptime(str(s).strip()[:10], "%Y-%m-%d").strftime("%Y-%m-%dT%H:%M:%S")
    except (ValueError, TypeError):
        return ""


def _parse_oracle_orc(company, host, site, body):
    """Oracle Recruiting Cloud (Fusion CX / 'ORC') public REST feed —
    /hcmRestApi/resources/latest/recruitingCEJobRequisitions. Response shape is
    {items:[{TotalJobsCount, requisitionList:[...]}]}. The list carries Title,
    PrimaryLocation (+ secondaryLocations), PostedDate (clean ISO date), and the
    JD split across ShortDescriptionStr / ExternalResponsibilitiesStr /
    ExternalQualificationsStr. The feed is NOT country-filtered, so the downstream
    location filter does the gating. Job URL =
    <host>/hcmUI/CandidateExperience/en/sites/<site>/job/<Id>."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    items = data.get("items") or []
    if not items or not isinstance(items[0], dict):
        return []
    roles = []
    for job in items[0].get("requisitionList") or []:
        if not isinstance(job, dict):
            continue
        jid = job.get("Id") or ""
        loc = job.get("PrimaryLocation") or ""
        extra = ", ".join(
            s.get("Name", "") for s in (job.get("secondaryLocations") or [])
            if isinstance(s, dict) and s.get("Name")
        )
        if extra:
            loc = f"{loc}; {extra}" if loc else extra
        wtype = str(job.get("WorkplaceType") or job.get("WorkplaceTypeCode") or "")
        if "remote" in wtype.lower() and "remote" not in loc.lower():
            loc = ("Remote — " + loc) if loc else "Remote"
        content = _strip_html(" ".join(filter(None, [
            job.get("ShortDescriptionStr") or "",
            job.get("ExternalResponsibilitiesStr") or "",
            job.get("ExternalQualificationsStr") or "",
        ])))[:6000]
        roles.append({
            "company": company,
            "ats": "oracle_orc",
            "ats_slug": site,
            "title": job.get("Title", ""),
            "location": loc,
            "url": f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{jid}",
            "updated_at": _iso_from_oracle_date(job.get("PostedDate", "")),
            "salary": "",
            "salary_parsed": _parse_salary("", content, loc),
            "content": content,
        })
    return roles


def _query_oracle_orc(company, host, site):
    """Oracle Recruiting Cloud public REST feed. `host` is the full Fusion host
    (e.g. 'efpv.fa.us6.oraclecloud.com' or 'fa-evmr-saasfaprod1.fa.ocs.oraclecloud.com')
    and `site` the CE site number (usually 'CX_1') — both from the YAML entry,
    since Oracle hosts vary per tenant. The feed is not country-filtered, so pull
    newest-first and let the location filter gate it. Paginates by the server-honored
    page size until the total is exhausted (6-page safety cap)."""
    if not (host and site):
        return None
    seen = {}
    offset = 0
    for _ in range(6):
        url = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
               f"?onlyData=true&expand=requisitionList.secondaryLocations"
               f"&finder=findReqs;siteNumber={site},limit=200,offset={offset},"
               f"sortBy=POSTING_DATES_DESC")
        body = _fetch(url)
        if not body:
            break
        page = _parse_oracle_orc(company, host, site, body)
        if not page:
            break
        for r in page:
            if r["url"]:
                seen[r["url"]] = r
        offset += len(page)
        try:
            total = (json.loads(body).get("items") or [{}])[0].get("TotalJobsCount")
        except (ValueError, TypeError, IndexError):
            total = None
        if total is not None and offset >= total:
            break
    return list(seen.values()) or None


def _query_amazon(company):
    """Query amazon.jobs for each search keyword, country-filtered, dedup by URL."""
    seen = {}
    for q in config.SEARCH_QUERIES:
        url = (
            "https://www.amazon.jobs/en/search.json"
            f"?base_query={urllib.parse.quote_plus(q)}"
            f"&normalized_country_code%5B%5D={config.AMAZON_COUNTRY}&result_limit=100&sort=recent"
        )
        body = _fetch(url)
        if not body:
            continue
        for r in _parse_amazon(company, body):
            if r["url"]:
                seen[r["url"]] = r
    return list(seen.values()) or None


def _query_netflix(company):
    """Query the Netflix Eightfold board for each search keyword, country-filtered."""
    seen = {}
    for q in config.SEARCH_QUERIES:
        url = (
            "https://explore.jobs.netflix.net/api/apply/v2/jobs?domain=netflix.com"
            f"&query={urllib.parse.quote(q)}&location={urllib.parse.quote(config.HOME_COUNTRY_NAME)}&start=0&num=100&sort_by=relevance"
        )
        body = _fetch(url)
        if not body:
            continue
        for r in _parse_netflix(company, body):
            if r["url"]:
                seen[r["url"]] = r
    return list(seen.values()) or None


def _query_apple(company):
    """Apple's /api/v1/search needs a session: GET the search page first to pick
    up the AWS-ALB cookies, then POST the (specific) search payload reusing them.
    Without the handshake the API returns 401/436. Paginates up to 3 pages/keyword."""
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", config.USER_AGENT_BROWSER)]
    try:
        opener.open(
            "https://jobs.apple.com/en-ca/search", timeout=config.HTTP_TIMEOUT
        ).read()
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        return None
    seen = {}
    for q in config.SEARCH_QUERIES:
        for page in range(1, 4):
            payload = {
                "query": q,
                "filters": {
                    "range": {"standardWeeklyHours": {"start": None, "end": None}},
                    "locations": [config.APPLE_LOCATION],
                },
                "page": page,
                "locale": "en-us",
                "sort": "newest",
                "format": {"longDate": "MMMM D, YYYY", "mediumDate": "MMM D, YYYY"},
            }
            req = urllib.request.Request(
                "https://jobs.apple.com/api/v1/search",
                data=json.dumps(payload).encode(),
                method="POST",
                headers={
                    "User-Agent": config.USER_AGENT_BROWSER,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Referer": "https://jobs.apple.com/en-ca/search",
                },
            )
            try:
                resp = opener.open(req, timeout=config.HTTP_TIMEOUT).read().decode("utf-8", "ignore")
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
                break
            page_roles = _parse_apple(company, resp)
            if not page_roles:
                break
            for r in page_roles:
                if r["url"]:
                    seen[r["url"]] = r
            if len(page_roles) < 20:
                break
    return list(seen.values()) or None


def _parse_freshteam(company, slug, body):
    """Freshteam /api/job_postings — public boards return a JSON list of postings
    (per Freshworks' public job-board API). Written defensively: many Freshteam
    orgs gate this behind an API key (401/403), so it is untested against a live
    public board and a shape mismatch yields [] rather than raising."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return []
    if isinstance(data, list):
        jobs = data
    elif isinstance(data, dict):
        jobs = data.get("job_postings") or data.get("jobs") or []
    else:
        jobs = []
    roles = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        branch = job.get("branch") or {}
        loc_parts = [branch.get("city"), branch.get("state"),
                     (branch.get("country_code") or branch.get("country") or "").upper()]
        location = ", ".join(p for p in loc_parts if p)
        if job.get("remote") and "remote" not in location.lower():
            location = f"{location} — Remote" if location else "Remote"
        content = _strip_html(job.get("description") or "")[:6000]
        jid = job.get("id", "")
        roles.append({
            "company": company,
            "ats": "freshteam",
            "ats_slug": slug,
            "title": job.get("title", ""),
            "location": location,
            "url": f"https://{slug}.freshteam.com/jobs/{jid}" if jid else f"https://{slug}.freshteam.com/jobs",
            "updated_at": job.get("updated_at") or job.get("created_at", ""),
            "salary": "",
            "salary_parsed": _parse_salary("", content, location),
            "content": content,
        })
    return roles


def _query_freshteam(company, slug):
    """Freshteam public job board. Hits the public JSON endpoint
    (/api/job_postings). When an org gates it behind an API key (401/403), _fetch
    returns None → no clean public JSON, so return None and let the
    LinkedIn fallback cover the company instead. `slug` is the Freshteam
    subdomain (e.g. 'ev' for ev.freshteam.com)."""
    body = _fetch(f"https://{slug}.freshteam.com/api/job_postings")
    if not body:
        return None
    return _parse_freshteam(company, slug, body)


# ---------------------------------------------------------------------------
# Rippling ATS — public JSON, but a 2-step (list + per-job detail) board.
# ---------------------------------------------------------------------------
#
# Unlike Greenhouse/Lever/Ashby (one list call carries JD + salary), Rippling's
# board endpoint is lean — the list only gives uuid/name/department/url/
# workLocation. JD content, posted date and the pay range live on a per-job
# detail endpoint. So this adapter is N+1: fetch the list, then fetch detail
# ONLY for jobs that already pass the title + location gates (same filters the
# discover() pipeline applies downstream), so a 30-job board costs ~1-2 detail
# fetches, not 30. A hard cap bounds a pathological board.
#
#   list   → api.rippling.com/platform/api/ats/v1/board/<slug>/jobs
#   detail → api.rippling.com/platform/api/ats/v1/board/<slug>/jobs/<uuid>
RIPPLING_BOARD = "https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs"
MAX_RIPPLING_DETAIL = 40  # safety cap on per-job detail fetches per company


def _parse_rippling_detail(company, slug, uuid, body,
                           fallback_title="", fallback_location="", fallback_url=""):
    """Normalize one Rippling job-detail payload into the common role dict.

    Detail fields used: name, workLocations (list of strings), url, createdOn
    (ISO w/ microseconds + tz offset — _age_days handles it), description (dict
    {company, role} of HTML, or a plain string), payRangeDetails (list of
    {location, currency, frequency, rangeStart, rangeEnd}).
    """
    try:
        d = json.loads(body)
    except (ValueError, TypeError):
        return None

    title = d.get("name") or fallback_title

    wl = d.get("workLocations")
    if isinstance(wl, list) and any(wl):
        location = " / ".join(str(x) for x in wl if x)
    else:
        location = fallback_location

    url = d.get("url") or fallback_url
    updated_iso = str(d.get("createdOn") or "")

    # description is {company: <html>, role: <html>} (or occasionally a string).
    desc = d.get("description")
    parts = []
    if isinstance(desc, dict):
        parts = [v for v in desc.values() if isinstance(v, str)]
    elif isinstance(desc, str):
        parts = [desc]
    content = _strip_html(" ".join(parts))[:6000]

    # Salary: prefer a structured annual range; among those prefer a home-currency entry.
    salary_string = ""
    salary_parsed = None
    prd = d.get("payRangeDetails")
    if isinstance(prd, list) and prd:
        def _valid(p):
            return p.get("rangeStart") and p.get("rangeEnd")
        annual = [p for p in prd if str(p.get("frequency", "")).upper() == "YEAR" and _valid(p)]
        pool = annual or [p for p in prd if _valid(p)]
        if pool:
            pick = next((p for p in pool if str(p.get("currency", "")).upper() == "CAD"), pool[0])
            try:
                lo = float(pick["rangeStart"])
                hi = float(pick["rangeEnd"])
                cur = (pick.get("currency") or "USD").upper()
                # Only annual ranges are comparable to the salary floor; skip hourly/monthly.
                if str(pick.get("frequency", "")).upper() in ("", "YEAR", "YEARLY", "ANNUAL"):
                    factor = 1.0 if cur == "CAD" else config.USD_TO_CAD
                    salary_parsed = {
                        "min": int(lo * factor),
                        "max": int(hi * factor),
                        "currency": cur,
                        "raw": f"{cur} {int(lo):,} - {int(hi):,}",
                    }
                    salary_string = salary_parsed["raw"]
            except (ValueError, TypeError):
                pass
    if not salary_parsed:
        salary_parsed = _parse_salary(salary_string, content, location)

    return {
        "company": company,
        "ats": "rippling",
        "ats_slug": slug,
        "title": title,
        "location": location,
        "url": url,
        "updated_at": updated_iso,
        "salary": salary_string,
        "salary_parsed": salary_parsed,
        "content": content,
    }


def _query_rippling(company, slug):
    """Rippling board (list + per-job detail). Returns a list of role dicts, or
    None if the board 404s / returns no clean JSON (→ LinkedIn fallback)."""
    body = _fetch(RIPPLING_BOARD.format(slug=slug))
    if not body:
        return None
    try:
        listing = json.loads(body)
    except (ValueError, TypeError):
        return None
    if not isinstance(listing, list):
        return None

    # The list repeats a uuid once per work location — dedup, collecting the
    # lean location labels so the title+location pre-filter can run per job.
    seen = {}
    for job in listing:
        uid = job.get("uuid")
        if not uid:
            continue
        entry = seen.setdefault(uid, {"name": job.get("name", ""),
                                      "url": job.get("url", ""), "locs": []})
        wl = job.get("workLocation") or {}
        label = wl.get("label") if isinstance(wl, dict) else ""
        if label:
            entry["locs"].append(label)

    roles = []
    fetched = 0
    for uid, entry in seen.items():
        # Pre-filter with the SAME gates discover() applies downstream, so the
        # N+1 detail fetch only runs for jobs that could actually survive.
        ok, _ = title_filter.matches(entry["name"])
        if not ok:
            continue
        # Drop only if EVERY listed location is a hard reject; an empty/unknown
        # location ("maybe") passes through so the detail call can clarify.
        if entry["locs"] and all(classify_location(l) == "reject" for l in entry["locs"]):
            continue
        if fetched >= MAX_RIPPLING_DETAIL:
            break
        detail = _fetch(RIPPLING_BOARD.format(slug=slug) + "/" + uid)
        fetched += 1
        if not detail:
            continue
        role = _parse_rippling_detail(
            company, slug, uid, detail,
            fallback_title=entry["name"],
            fallback_location=" / ".join(entry["locs"]),
            fallback_url=entry["url"],
        )
        if role:
            roles.append(role)
    return roles  # the board answered; empty just means no matching titles


def _query_company(entry):
    ats = entry.get("ats")
    slug = entry.get("slug")
    company = entry.get("company")
    if ats == "hibob":
        return (company, slug, ats, _query_hibob(company, slug))
    if ats == "freshteam":
        return (company, slug, ats, _query_freshteam(company, slug))
    if ats == "rippling":
        return (company, slug, ats, _query_rippling(company, slug))
    if ats == "amazon":
        return (company, slug, ats, _query_amazon(company))
    if ats == "netflix":
        return (company, slug, ats, _query_netflix(company))
    if ats == "apple":
        return (company, slug, ats, _query_apple(company))
    if ats == "oracle_orc":
        return (company, slug, ats, _query_oracle_orc(
            company, entry.get("host"), entry.get("site") or "CX_1"))
    if ats == "greenhouse":
        body = _fetch(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
        return (company, slug, ats, _parse_greenhouse(company, slug, body) if body else None)
    if ats == "lever":
        body = _fetch(f"https://api.lever.co/v0/postings/{slug}?mode=json")
        return (company, slug, ats, _parse_lever(company, slug, body) if body else None)
    if ats == "ashby":
        body = _fetch(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true")
        return (company, slug, ats, _parse_ashby(company, slug, body) if body else None)
    if ats == "smartrecruiters":
        roles = []
        for offset in range(0, 500, 100):  # paginate, cap at 500
            body = _fetch(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={offset}")
            if not body:
                break
            page = _parse_smartrecruiters(company, slug, body)
            if not page:
                break
            roles.extend(page)
            if len(page) < 100:
                break
        return (company, slug, ats, roles or None)
    if ats == "workday":
        tenant, wd_host, board = entry.get("tenant"), entry.get("wd_host"), entry.get("board")
        if not (tenant and wd_host and board):
            return (company, slug, ats, None)
        roles = []
        for offset in range(0, 100, 20):  # paginate, cap at 100
            body = _post_json(
                f"https://{tenant}.{wd_host}.myworkdayjobs.com/wday/cxs/{tenant}/{board}/jobs",
                {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": ""},
            )
            if not body:
                break
            page = _parse_workday(company, tenant, wd_host, board, body)
            if not page:
                break
            roles.extend(page)
            if len(page) < 20:
                break
        return (company, slug, ats, roles or None)
    return (company, slug, ats, None)


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def classify_location(location):
    """Assign a role's location string to a preference tier.

    Returns one of: 'preferred', 'remote_home', 'conditional', 'maybe',
    'reject'. Tiers and their patterns are defined in config.py — this
    function is geography-agnostic.
    """
    if not location:
        return "maybe"

    has_preferred = bool(config.PREFERRED.search(location))
    has_home = bool(config.HOME_COUNTRY.search(location))
    has_remote = bool(config.REMOTE.search(location))
    has_conditional = bool(config.CONDITIONAL.search(location)) or bool(config.CONDITIONAL_ABBR.search(location))
    has_home_other = bool(config.HOME_OTHER.search(location))
    has_foreign = any(rx.search(location) for rx in (
        config.FOREIGN_COUNTRY, config.FOREIGN_CITY,
        config.FOREIGN_REGION, config.FOREIGN_REGION_ABBR))

    # City names collide across borders: "Vancouver, WA" and "Richmond,
    # Virginia" match home-city patterns but are not home. When an explicit
    # foreign signal is present, trust a bare city match only if a strong home
    # anchor (country, province name or abbreviation) appears too. Genuine
    # multi-location roles carry one: "Remote, US; Toronto, ON, Canada".
    has_anchor = has_home or has_preferred or bool(config.HOME_ANCHOR.search(location))
    if has_foreign and not has_anchor:
        has_conditional = False

    if has_preferred:
        return "preferred"
    # Remote + any home-country signal → hireable from home.
    if has_remote and (has_home or has_conditional or has_home_other):
        return "remote_home"
    # Conditional tier passes regardless of foreign cities also listed
    # (multi-location role hireable in the conditional region). Caller still
    # checks the salary floor.
    if has_conditional:
        return "conditional"
    # The country and nothing else ("Canada") → open country-wide, so it ranks
    # with remote. Without this the best signal available was a rejection.
    if has_home and not has_home_other:
        return "remote_home"
    # Other home-country city, onsite only → reject.
    if has_home_other and not has_remote:
        return "reject"
    if has_foreign:
        return "reject"
    # Unspecified remote with no foreign city → possibly home-eligible.
    if has_remote:
        return "maybe"
    return "reject"


def _age_days(updated_at):
    """Return age in days, or None if unparseable."""
    if not updated_at:
        return None
    s = updated_at.rstrip("Z")
    s = re.sub(r"[+\-]\d{2}:?\d{2}$", "", s)  # strip trailing tz offset
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            d = dt.datetime.strptime(s, fmt)
            return (dt.datetime.utcnow() - d).days
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# Dedup — optional, against a seen.json you maintain.
# ---------------------------------------------------------------------------

def load_seen(path):
    """Load a seen.json describing roles already applied to / declined.

    Schema (all fields optional):
        {
          "applied_companies": ["Acme", "Foo Inc"],
          "declined_roles":    [{"company": "Acme", "title": "Senior TPM"}]
        }

    Returns (applied_companies: set, declined_roles: set of (company, title)),
    both normalized. Missing/invalid file → two empty sets.
    """
    applied, declined = set(), set()
    if not path or not os.path.exists(path):
        return applied, declined
    try:
        with open(path) as f:
            data = json.load(f)
    except (ValueError, OSError):
        return applied, declined
    for c in data.get("applied_companies", []):
        applied.add(normalize_company(str(c)))
    for r in data.get("declined_roles", []):
        company = normalize_company(str(r.get("company", "")))
        title = normalize_title(str(r.get("title", "")))
        if company and title:
            declined.add((company, title))
    return applied, declined


def load_backlog(path):
    """Roles already sitting in the opportunities spreadsheet, as a set of
    normalized (company, title) keys, from both the live `Opportunities` sheet
    and `Rejected opportunities`.

    Without this a role you haven't acted on yet comes back on every run for as
    long as it stays inside the freshness window. Needs openpyxl; a missing
    file, sheet, or column yields an empty set.
    """
    if not path or not os.path.exists(path):
        return set()
    try:
        from openpyxl import load_workbook
    except ImportError:
        print("discover: openpyxl not installed; skipping backlog dedup", file=sys.stderr)
        return set()
    wb = load_workbook(path, read_only=True, data_only=True)
    out = set()
    for name in ("Opportunities", "Rejected opportunities"):
        if name not in wb.sheetnames:
            continue
        rows = wb[name].iter_rows(values_only=True)
        header = [str(h or "").strip().lower() for h in next(rows, ())]
        if "title" not in header:
            continue
        ti = header.index("title")
        ci = next((header.index(n) for n in ("company name", "company") if n in header), None)
        if ci is None:
            continue
        for row in rows:
            if len(row) > max(ci, ti) and row[ci] and row[ti]:
                out.add((normalize_company(str(row[ci])), normalize_title(str(row[ti]))))
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def discover(max_age_days=None, seen_path=None, opps_path=None):
    if max_age_days is None:
        max_age_days = config.DEFAULT_MAX_AGE_DAYS

    with open(YAML_PATH) as f:
        targets = yaml.safe_load(f) or []
    verified = [e for e in targets if e.get("status") == "verified"]

    applied_companies, declined_roles = load_seen(seen_path)
    skip_roles = declined_roles | load_backlog(opps_path)

    stats = {
        "companies_queried": len(verified), "companies_failed": 0,
        "roles_seen": 0, "title_pass": 0, "location_pass": 0,
        "fresh_pass": 0, "dedup_pass": 0,
    }
    candidates = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=config.MAX_WORKERS) as ex:
        for company, slug, ats, roles in ex.map(_query_company, verified):
            if roles is None:
                stats["companies_failed"] += 1
                continue
            stats["roles_seen"] += len(roles)
            for r in roles:
                ok, reason = title_filter.matches(r["title"])
                if not ok:
                    continue
                stats["title_pass"] += 1

                loc = classify_location(r["location"])
                if loc == "reject":
                    continue
                if loc == "conditional" and config.CONDITIONAL_SALARY_FLOOR:
                    sp = r.get("salary_parsed")
                    if sp and sp.get("max", 0) < config.CONDITIONAL_SALARY_FLOOR:
                        continue  # salary listed and entirely below the floor
                    if not sp:
                        r["needs_salary_review"] = True  # surface, flag to verify
                stats["location_pass"] += 1

                age = _age_days(r["updated_at"])
                if age is not None and age > max_age_days:
                    continue
                stats["fresh_pass"] += 1

                key_company = normalize_company(r["company"])
                key_title = normalize_title(r["title"])
                if key_title and (key_company, key_title) in skip_roles:
                    continue  # exact role already declined or in the backlog
                if key_company in applied_companies:
                    # Second role at a company you've applied to: keep, but flag.
                    r["dedup_note"] = "company already applied — verify different role"
                stats["dedup_pass"] += 1

                r["location_tier"] = loc
                r["age_days"] = age
                r["title_match_reason"] = reason
                candidates.append(r)

    candidates.sort(key=lambda r: (
        config.RANK_ORDER.get(r["location_tier"], 9),
        r["age_days"] if r["age_days"] is not None else 999,
    ))
    return {"candidates": candidates, "stats": stats}


def _merge_linkedin_fallback(result, seen_path=None, opps_path=None):
    """Append best-effort LinkedIn-fallback candidates to a structured result.

    Structured-first: the ATS pass in discover() is the source of truth. This
    only adds roles the JSON APIs can't reach (companies not on a supported
    ATS), deduped against what the ATS pass already found and the seen list,
    and each carries source="linkedin_fallback" so it reads as verify-manually.
    Deliberately defensive — a fallback failure must never break the core run.
    """
    try:
        import linkedin_fallback
        fb = linkedin_fallback.run()
    except Exception as e:  # noqa: BLE001 — fallback is best-effort by contract
        result["stats"]["linkedin_fallback_error"] = str(e)
        return result

    applied_companies, declined_roles = load_seen(seen_path)
    skip_roles = declined_roles | load_backlog(opps_path)
    have = {(normalize_company(c["company"]), normalize_title(c["title"]))
            for c in result["candidates"]}
    added = 0
    for c in fb["candidates"]:
        key = (normalize_company(c["company"]), normalize_title(c["title"]))
        if key in have or key in skip_roles:
            continue
        if key[0] in applied_companies:
            c["dedup_note"] = "company already applied — verify different role"
        have.add(key)
        result["candidates"].append(c)
        added += 1

    result["stats"]["linkedin_fallback"] = {**fb["stats"], "merged_new": added}
    result["candidates"].sort(key=lambda r: (
        config.RANK_ORDER.get(r["location_tier"], 9),
        r["age_days"] if r["age_days"] is not None else 999,
    ))
    return result


def main():
    p = argparse.ArgumentParser(description="Parallel ATS job-discovery engine.")
    p.add_argument("--pretty", action="store_true", help="human-readable summary")
    p.add_argument("--max-age", type=int, default=config.DEFAULT_MAX_AGE_DAYS,
                   help=f"max age in days (default {config.DEFAULT_MAX_AGE_DAYS})")
    p.add_argument("--seen", default=None,
                   help="path to a seen.json to dedupe against")
    p.add_argument("--opps", default=None,
                   help="path to the opportunities xlsx; roles already on either "
                        "sheet are skipped (needs openpyxl)")
    p.add_argument("--linkedin-fallback", action="store_true",
                   help="also query the LinkedIn fallback source for companies "
                        "not on a supported ATS (best-effort; needs manual "
                        "verification — see linkedin_fallback.py)")
    args = p.parse_args()

    result = discover(max_age_days=args.max_age, seen_path=args.seen, opps_path=args.opps)
    if args.linkedin_fallback:
        result = _merge_linkedin_fallback(result, seen_path=args.seen, opps_path=args.opps)
    if args.pretty:
        s = result["stats"]
        print(f"Queried {s['companies_queried']} companies ({s['companies_failed']} failed)")
        print(f"  {s['roles_seen']} roles seen")
        print(f"  {s['title_pass']} passed title filter")
        print(f"  {s['location_pass']} passed location filter")
        print(f"  {s['fresh_pass']} passed freshness filter (<{args.max_age}d)")
        print(f"  {s['dedup_pass']} passed dedup")
        print()
        for c in result["candidates"]:
            note = f"  [{c['dedup_note']}]" if c.get("dedup_note") else ""
            age = f"{c['age_days']}d" if c.get("age_days") is not None else "age?"
            print(f"  [{c['location_tier']:<12}] [{age:>5}] {c['company']:<20} {c['title']}")
            print(f"  {'':<23} {c['location']}")
            print(f"  {'':<23} {c['url']}{note}")
            print()
    else:
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
