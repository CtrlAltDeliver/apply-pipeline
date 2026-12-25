#!/usr/bin/env python3
"""
linkedin_fallback.py — the honest fallback layer.

The main engine (``discover.py``) goes straight to structured ATS JSON APIs.
That's the right source when a company is on one of the supported platforms —
but the long tail isn't. Plenty of companies run on ATSes with no clean public
JSON (custom career pages, hardened Workday, SuccessFactors, Gr8People, …), and
for those the structured path is blind.

Rather than pretend that tail doesn't exist, this module degrades gracefully to
a best-effort source: LinkedIn's logged-out job search. It is deliberately kept
*separate* from the engine and clearly labelled a fallback, because it is a
different, weaker kind of data:

  * It scrapes guest-view HTML instead of reading a structured API, so it breaks
    when LinkedIn changes its markup (the JD-body extractor below has already had
    to chase one such change — see ``JD_MARKUP_RE``).
  * It can't verify a posting against the company's own careers page.
  * Salary/location are parsed heuristically, not read from structured fields.

So the contract is: **structured-first; fall back to this only for coverage the
APIs can't reach, and treat its output as needing a human's verification.**

To stay consistent with the engine, it reuses ``discover.py``'s own location
classifier, salary parser, freshness check, title filter, and role-dict shape —
it is a second *source*, not a second set of rules. Output is the same
``{"candidates": [...], "stats": {...}}`` payload ``discover.py`` emits.

Usage:
    python3 linkedin_fallback.py [--max-enrich N] [--pretty]
    # or fold it into a single ranked list alongside the ATS pass:
    python3 discover.py --linkedin-fallback
"""
from __future__ import annotations

import argparse
import html
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402
import title_filter  # noqa: E402
from discover import classify_location, _parse_salary, _age_days  # noqa: E402
from normalize import normalize_title, normalize_company  # noqa: E402

# ---------------------------------------------------------------------------
# Search configuration

# One guest query returns the newest ~60 cards and nothing more: the `start`
# paging cursor is ignored (start=0 and start=25 return the same ids). So recall
# comes from fanning out over several narrower queries and unioning the results.
# When measured, ten queries returned 341 unique cards against 60 for one.
TPR_30_DAYS = "r2592000"
TPR_7_DAYS = "r604800"
SEARCH_TEMPLATE = (
    "https://www.linkedin.com/jobs/search"
    "?keywords={keywords}&location={location}&f_TPR={tpr}&sortBy=DD"
)
SEARCH_SLEEP = 4.0                    # bursts faster than this draw HTTP 429
SEARCH_RETRY_BACKOFF = (10, 30, 60)   # losing a search page costs ~60 cards
ENRICH_RETRY_BACKOFF = (5,)           # losing a job page costs one JD body

# Enrich the top survivors, sorted by the engine's location ranking so the
# priority tiers get the budget first. The cap is high enough that a role whose
# guest-view card location is blank (ranked lowest) still gets enriched rather
# than stranded — see the sort before the cap in run().
DEFAULT_MAX_ENRICH = 150
ENRICH_SLEEP = 1.5
CONTENT_CHARS = 3000  # tighter than the ATS path (6000): far more candidates here
REQUEST_TIMEOUT = 20

# ---------------------------------------------------------------------------
# Regexes

JOB_HREF_RE = re.compile(
    r'href="(https://[a-z]*\.?linkedin\.com/jobs/view/([^/"]+?)-at-([^/"]+?)-(\d+)[^"]*)"'
)
CARD_LOCATION_RE = re.compile(r'job-search-card__location[^>]*>\s*([^<]+)')
LOCATION_META_RE = re.compile(
    r'<span[^>]*class="[^"]*topcard__flavor[^"]*flavor--bullet[^"]*"[^>]*>(.*?)</span>',
    re.DOTALL,
)
LOCATION_FALLBACK_RE = re.compile(r'"addressLocality"\s*:\s*"([^"]+)"')
# Primary JD-body source (2026-08): the guest view renders the description as
# HTML inside <div class="show-more-less-html__markup …">…</div>, closed just
# before the show-more toggle <button class="show-more-less-html__button …">.
# Non-greedy to that specific button so inner </div>s don't truncate the capture.
# (LinkedIn dropped the old JSON-LD "description" field, which is why a naive
# JSON extractor returns nothing — the classic guest-view scraper fragility.)
JD_MARKUP_RE = re.compile(
    r'show-more-less-html__markup[^>]*>(.*?)</div>\s*<button\s+class="show-more-less-html__button',
    re.DOTALL,
)
JSON_BODY_RE = re.compile(r'"description"\s*:\s*"((?:\\.|[^"\\])*)"')  # legacy fallback
SALARY_RANGE_RE = re.compile(
    r"\$?\s*([0-9]{2,3}(?:,[0-9]{3})+)\s*(?:[-–to]+)\s*\$?\s*([0-9]{2,3}(?:,[0-9]{3})+)"
)
POSTED_DATE_RE = re.compile(r'"datePosted"\s*:\s*"([0-9]{4}-[0-9]{2}-[0-9]{2})')


# ---------------------------------------------------------------------------
# HTTP

def _fetch(url, backoff):
    """GET with retries. Returns (body or None, status), where status is "ok",
    "partial", or a short failure reason such as "http_429"."""
    req = urllib.request.Request(url, headers={
        "User-Agent": config.USER_AGENT_BROWSER,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    })
    status = "unknown"
    for pause in (0, *backoff):
        time.sleep(pause)
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
                return r.read().decode("utf-8", errors="replace"), "ok"
        except urllib.error.HTTPError as e:
            status = f"http_{e.code}"
            if e.code not in (429, 500, 502, 503, 504):
                break  # not transient (404 = posting pulled)
        except http.client.IncompleteRead as e:
            # Dropped mid-body. What arrived is often enough to parse.
            if e.partial:
                return e.partial.decode("utf-8", errors="replace"), "partial"
            status = "incomplete_read"
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
            status = type(e).__name__.lower()
    return None, status


# ---------------------------------------------------------------------------
# Search-page parsing

def _deslug(s):
    return " ".join(w.capitalize() for w in s.split("-") if w)


def _parse_search_page(body):
    """One dict per job card, capturing the card's location string (each href
    takes the nearest location span that follows it in document order)."""
    loc_spans = [(m.start(), html.unescape(m.group(1)).strip())
                 for m in CARD_LOCATION_RE.finditer(body)]

    def loc_after(pos):
        for span_pos, text in loc_spans:
            if span_pos >= pos:
                return text
        return ""

    seen, out = set(), []
    for m in JOB_HREF_RE.finditer(body):
        _full, title_slug, company_slug, job_id = m.groups()
        if job_id in seen:
            continue
        seen.add(job_id)
        out.append({
            "job_id": job_id,
            "url": f"https://www.linkedin.com/jobs/view/{job_id}/",
            "title": _deslug(title_slug),
            "company": _deslug(company_slug),
            "card_location": loc_after(m.start()),
        })
    return out


def build_queries():
    """The (keyword, location, time window) matrix to fan out over."""
    core = [q.title() for q in config.SEARCH_QUERIES]
    home = config.HOME_COUNTRY_NAME
    return ([(kw, loc, TPR_30_DAYS) for kw in core for loc in config.LINKEDIN_LOCATIONS]
            + [(kw, home, TPR_7_DAYS) for kw in core]
            + [(kw, home, TPR_30_DAYS) for kw in config.LINKEDIN_EXTRA_KEYWORDS])


def _collect(queries, stats):
    """Run every query and union the cards by job id. Failed queries are named
    in stats["truncated"] so a rate-limited run can't pass for a complete one."""
    by_id = {}
    for kw, loc, tpr in queries:
        body, status = _fetch(SEARCH_TEMPLATE.format(
            keywords=urllib.request.quote(kw), location=urllib.request.quote(loc), tpr=tpr,
        ), SEARCH_RETRY_BACKOFF)
        if body:
            for j in _parse_search_page(body):
                by_id.setdefault(j["job_id"], j)
        else:
            stats["truncated"].append(f"{kw}|{loc}|{tpr} ({status})")
        time.sleep(SEARCH_SLEEP)
    return list(by_id.values())


# ---------------------------------------------------------------------------
# Enrichment

def _enrich(job):
    """Fetch /jobs/view/<id>/ and pull location, salary, posted date, JD body."""
    body, status = _fetch(job["url"], ENRICH_RETRY_BACKOFF)
    if not body:
        # The role keeps its search-card location, so one throttled page can't
        # delete a candidate we already know is in the right city.
        job["enrich_error"] = status
        return job

    location = None
    m = LOCATION_META_RE.search(body)
    if m:
        location = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", m.group(1)))).strip()
    if not location:
        m = LOCATION_FALLBACK_RE.search(body)
        if m:
            location = html.unescape(m.group(1)).strip()
    if location:
        job["location"] = location

    m = SALARY_RANGE_RE.search(body)
    if m:
        salary_str = f"${m.group(1)} - ${m.group(2)}"
        job["salary"] = salary_str
        # Reuse the engine's currency-aware parser (returns {min,max,currency,raw}).
        job["salary_parsed"] = _parse_salary(salary_str, "", job.get("location", ""))

    m = POSTED_DATE_RE.search(body)
    if m:
        job["updated_at"] = m.group(1)

    # JD body: markup div first, then legacy JSON-LD fallback.
    raw = None
    m = JD_MARKUP_RE.search(body)
    if m:
        raw = m.group(1)
    else:
        m = JSON_BODY_RE.search(body)
        if m:
            raw = m.group(1).encode("utf-8").decode("unicode_escape", errors="replace")
    if raw is not None:
        text = re.sub(r"<[^>]+>", " ", raw)
        text = html.unescape(text)
        text = re.sub(r"\s+", " ", text).strip()
        job["content"] = text[:CONTENT_CHARS]
    return job


# ---------------------------------------------------------------------------
# Pipeline

def run(max_enrich=DEFAULT_MAX_ENRICH):
    queries = build_queries()
    stats = {"queries": len(queries), "truncated": [], "fetched": 0, "title_pass": 0,
             "location_pre_pass": 0, "enriched": 0, "enrich_errors": {},
             "location_pass": 0, "drops": {}, "no_jd": 0}

    raw = _collect(queries, stats)
    stats["fetched"] = len(raw)

    # Title filter — same rules as the ATS path.
    title_pass = []
    for j in raw:
        ok, reason = title_filter.matches(j["title"])
        if ok:
            j["title_match_reason"] = reason
            title_pass.append(j)
    stats["title_pass"] = len(title_pass)

    # Pre-enrich location filter on the card location string — drop only clear
    # rejects (foreign/other-home-onsite); keep everything the engine's classifier
    # would still consider, including blank ('maybe') locations.
    pre = [j for j in title_pass
           if classify_location(j.get("card_location", "")) != "reject"]
    stats["location_pre_pass"] = len(pre)

    # Sort by the engine's own location ranking BEFORE the cap, so priority tiers
    # get the enrichment budget first and a blank-location role isn't stranded.
    pre.sort(key=lambda j: config.RANK_ORDER.get(
        classify_location(j.get("card_location", "")), 9))

    enriched = []
    for j in pre[:max_enrich]:
        try:
            _enrich(j)
        except Exception as e:  # noqa: BLE001 — one bad page must not end the run
            j["enrich_error"] = type(e).__name__
        enriched.append(j)
        # Count every failure, including the ones _enrich() absorbs.
        err = j.get("enrich_error")
        if err:
            stats["enrich_errors"][err] = stats["enrich_errors"].get(err, 0) + 1
        else:
            stats["enriched"] += 1
        time.sleep(ENRICH_SLEEP)

    # Post-enrich decision using the enriched location + the engine's classifier
    # and salary floor — identical logic to discover.discover().
    # Drops are counted by reason: silent ones hide classifier bugs.
    candidates = []

    def drop(j, reason):
        stats["drops"][reason] = stats["drops"].get(reason, 0) + 1
        where = j.get("location") or j.get("card_location") or "no location"
        print(f"DROP {j['company']} — {j['title']} [{where}] -> {reason}", file=sys.stderr)

    for j in enriched:
        tier = classify_location(j.get("location") or j.get("card_location", ""))
        if tier == "reject":
            drop(j, "location")
            continue
        if tier == "conditional" and config.CONDITIONAL_SALARY_FLOOR:
            sp = j.get("salary_parsed")
            if sp and sp.get("max", 0) < config.CONDITIONAL_SALARY_FLOOR:
                drop(j, "salary_below_floor")
                continue
            if not sp:
                j["needs_salary_review"] = True
        j["ats"] = "linkedin"           # provenance: this came from the fallback
        j["ats_slug"] = ""
        j["location"] = j.get("location") or j.get("card_location", "")
        j.setdefault("salary", "")
        j.setdefault("salary_parsed", None)
        j.setdefault("content", "")
        j["location_tier"] = tier
        j["age_days"] = _age_days(j.get("updated_at"))
        j["source"] = "linkedin_fallback"   # so downstream can flag "verify manually"
        if not j["content"]:
            j["needs_jd_review"] = True     # no JD body: scored on title alone
            stats["no_jd"] += 1
        candidates.append(j)
    stats["location_pass"] = len(candidates)

    candidates.sort(key=lambda r: (
        config.RANK_ORDER.get(r["location_tier"], 9),
        r["age_days"] if r["age_days"] is not None else 999,
    ))
    return {"candidates": candidates, "stats": stats}


def main():
    ap = argparse.ArgumentParser(description="LinkedIn fallback source for the discovery engine.")
    ap.add_argument("--max-enrich", type=int, default=DEFAULT_MAX_ENRICH)
    ap.add_argument("--pretty", action="store_true")
    ap.add_argument("--out", help="write the JSON here instead of stdout")
    args = ap.parse_args()

    result = run(max_enrich=args.max_enrich)
    s = result["stats"]
    # Status goes to stderr so stdout stays valid JSON.
    print(f"RESULT={'degraded' if s['truncated'] else 'ok'} fetched={s['fetched']} "
          f"title_pass={s['title_pass']} "
          f"enriched={s['enriched']}/{s['enriched'] + sum(s['enrich_errors'].values())} "
          f"kept={s['location_pass']} no_jd={s['no_jd']} drops={s['drops']}", file=sys.stderr)
    for q in s["truncated"]:
        print(f"TRUNCATED {q}", file=sys.stderr)
    if args.pretty:
        for c in result["candidates"]:
            age = f"{c['age_days']}d" if c.get("age_days") is not None else "age?"
            print(f"  [{c['location_tier']:<12}] [{age:>5}] {c['company']:<22} {c['title']}")
            print(f"  {'':<23} {c['location']}  ({len(c.get('content',''))} chars JD)")
    elif args.out:
        Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
    else:
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
