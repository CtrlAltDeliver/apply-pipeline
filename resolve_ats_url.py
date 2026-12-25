#!/usr/bin/env python3
"""Resolve a role to its ATS-native posting URL.

LinkedIn often sees a role before the ATS pass does, so trackers fill up with
LinkedIn mirrors. Those rot faster and hide the real apply page. They also never
self-correct: once a row exists, the ATS version of the role is deduped away.
So links are resolved before a row is written (`add_opportunity.py` does this).

Only companies marked `status: verified` in `ats-targets.yaml` can be resolved,
using the same adapters as `discover.py`. Matching is conservative, because a
wrong apply link is worse than a LinkedIn one: below the title-overlap floor
nothing is returned and the caller keeps what it had. Every resolved URL is
fetched before it is trusted.

Run:
  python3 resolve_ats_url.py --company "Acme" --title "Senior TPM, Payments"
  python3 resolve_ats_url.py --verify-links     # check links in the spreadsheet
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import yaml  # noqa: E402
import config  # noqa: E402
import discover  # noqa: E402
from normalize import normalize_company, normalize_title  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))

# Jaccard floor between the two titles' words. 0.6 keeps "TPM, Security" matching
# "TPM - Security" while refusing "TPM, Cloud Platform" for "TPM, Systems".
MIN_TITLE_OVERLAP = 0.6
_STOPWORDS = {"and", "the", "of", "for", "a", "an", "to", "in", "at"}
# Words that may differ between two spellings of the SAME employer. "Motive" is
# "Motive Technologies"; it is not "Motive Studio".
_SAME_COMPANY_WORDS = {"international", "global", "plc", "gmbh", "canada", "usa", "us"}


def _words(title: str) -> list[str]:
    return [w for w in normalize_title(title).split() if w not in _STOPWORDS]


def title_overlap(a: str, b: str) -> float:
    ta, tb = set(_words(a)), set(_words(b))
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def find_entry(company: str, entries: list[dict]) -> dict | None:
    """The company's ats-targets.yaml entry, tolerant of harmless name drift."""
    want = normalize_company(company)
    if not want:
        return None
    named = [(normalize_company(e["company"]), e) for e in entries]
    for have, e in named:
        if have == want:
            return e
    for have, e in named:
        shorter, longer = sorted((have, want), key=len)
        if shorter and longer.startswith(shorter + " ") and all(
                w in _SAME_COMPANY_WORDS for w in longer[len(shorter):].split()):
            return e
    return None


def _query_workday(entry: dict, title: str) -> list[dict]:
    """Search Workday by title. discover.py reads only the first 100 postings,
    which can't find a named role on a board with thousands."""
    tenant, wd_host, board = entry.get("tenant"), entry.get("wd_host"), entry.get("board")
    if not (tenant and wd_host and board):
        return []
    url = f"https://{tenant}.{wd_host}.myworkdayjobs.com/wday/cxs/{tenant}/{board}/jobs"
    roles = []
    for offset in range(0, 120, 20):
        body = discover._post_json(url, {"appliedFacets": {}, "limit": 20, "offset": offset,
                                         "searchText": " ".join(_words(title))})
        page = discover._parse_workday(entry["company"], tenant, wd_host, board, body) if body else []
        roles.extend(page)
        if len(page) < 20:
            break
    return roles


def verify_url(url: str, timeout: int = 20) -> tuple[bool | None, str]:
    """(True, ...) if the page loads, (False, ...) on a definite 404/410, and
    (None, ...) when we can't tell. ATS hosts throttle constantly, so a 403, 429
    or timeout is never treated as a dead posting."""
    req = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT_BROWSER})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return (False if e.code in (404, 410) else None), f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 — any network failure means "unknown"
        return None, type(e).__name__


def pick_match(title: str, roles: list[dict]) -> dict | None:
    """Best title match above the floor; home-region location breaks ties, since
    boards list the same req once per city."""
    scored = [(title_overlap(title, r.get("title", "")),
               discover.classify_location(r.get("location", "")) not in ("reject", "maybe"), i)
              for i, r in enumerate(roles)]
    scored = [s for s in scored if s[0] >= MIN_TITLE_OVERLAP]
    if not scored:
        return None
    best = max(scored, key=lambda s: (s[0], s[1], -s[2]))
    return roles[best[2]]


def resolve(company: str, title: str) -> dict:
    """Return {"url": str | None, "reason": str, "matched_title": str | None}."""
    out = {"url": None, "reason": "", "matched_title": None}
    with open(discover.YAML_PATH, encoding="utf-8") as f:
        entry = find_entry(company, yaml.safe_load(f) or [])
    if not entry:
        return {**out, "reason": "no_ats_entry"}
    if entry.get("status") != "verified":
        return {**out, "reason": "no_json_api"}
    roles = (_query_workday(entry, title) if entry["ats"] == "workday"
             else discover._query_company(entry)[3])
    if not roles:
        return {**out, "reason": "board_unreachable_or_empty"}
    role = pick_match(title, roles)
    if not role or not role.get("url"):
        return {**out, "reason": "no_title_match"}
    ok, detail = verify_url(role["url"])
    if ok is False:
        return {**out, "reason": f"url_dead ({detail})"}
    return {"url": role["url"], "matched_title": role["title"],
            "reason": entry["ats"] + ("" if ok else f", unverified ({detail})")}


def verify_links(path: str) -> int:
    """Check every link in the Opportunities sheet. Read-only; returns the
    number that are definitely dead."""
    from openpyxl import load_workbook
    ws = load_workbook(path, read_only=True, data_only=True)["Opportunities"]
    rows = ws.iter_rows(values_only=True)
    header = [str(h or "").strip().lower() for h in next(rows, ())]
    cols = [i for i, h in enumerate(header) if h in ("link", "company posting url")]
    dead = 0
    for row in rows:
        for i in cols:
            if i < len(row) and row[i]:
                ok, detail = verify_url(str(row[i]).strip())
                dead += ok is False
                print(f"{ {True: 'ok', False: 'DEAD', None: '?'}[ok]:<5}{detail:<12}{row[i]}")
                time.sleep(2)
    print(f"dead: {dead}   (? = throttled or blocked, not evidence of a dead link)")
    return dead


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--company")
    p.add_argument("--title")
    p.add_argument("--verify-links", action="store_true")
    p.add_argument("--opps", default=os.path.join(HERE, "TPM opportunities.xlsx"))
    args = p.parse_args()
    if args.verify_links:
        sys.exit(1 if verify_links(args.opps) else 0)
    if not (args.company and args.title):
        p.error("--company and --title are required (or use --verify-links)")
    r = resolve(args.company, args.title)
    print(r["url"] or "unresolved")
    print(f"  {r['reason']}" + (f" | matched: {r['matched_title']}" if r["url"] else ""), file=sys.stderr)
    sys.exit(0 if r["url"] else 1)


if __name__ == "__main__":
    main()
