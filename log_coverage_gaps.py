#!/usr/bin/env python3
"""Queue companies that only LinkedIn found, so they can get native coverage.

A company that surfaced through `linkedin_fallback.py` but isn't in
`ats-targets.yaml` is a blind spot: it was only seen because it happened to post
on LinkedIn. This records each one in `ats-coverage-gaps.csv`, a work queue. Look
up the company's ATS, probe the endpoint, add it to the YAML, then clear the row.

  * Companies already in the YAML, in any status, are skipped.
  * Obvious consulting and staffing firms are skipped (edit BLOCKLIST).
  * A company already queued bumps `times_seen` instead of adding a row, so the
    most persistent gaps sort to the top.

Run:
  python3 linkedin_fallback.py --out linkedin_candidates.json
  python3 log_coverage_gaps.py --candidates linkedin_candidates.json
  python3 log_coverage_gaps.py --remove "Company A" "Company B"
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import yaml  # noqa: E402
from normalize import normalize_company  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
FIELDS = ["company", "sample_url", "role_title", "location",
          "first_seen", "last_seen", "times_seen"]

# EDIT: employers never worth native coverage. A coarse pre-filter to keep the
# queue readable; judge each company properly before adding it to the YAML.
BLOCKLIST = re.compile(
    r"\b(?:deloitte|kpmg|pwc|ernst|accenture|capgemini|infosys|tcs|tata consultancy|"
    r"wipro|cognizant|hcl|dxc|teksystems|insight global|robert half|randstad|adecco|"
    r"staffing|recruit(?:ing|ment)|manpower|talent solutions|it services|"
    r"professional services|consulting (?:group|services|solutions|partners|inc|llc))\b",
    re.IGNORECASE,
)


def load_gaps(path: str) -> dict[str, dict]:
    if not os.path.exists(path):
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {normalize_company(r["company"]): r for r in csv.DictReader(f) if r.get("company")}


def write_gaps(path: str, gaps: dict[str, dict]) -> None:
    rows = sorted(gaps.values(), key=lambda r: (-int(r["times_seen"]), r["company"].lower()))
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def log_gaps(candidates: list[dict], covered: set[str], gaps: dict[str, dict], today: str) -> dict:
    """Fold LinkedIn-sourced candidates into `gaps` in place; returns counts."""
    counts = {"new": 0, "bumped": 0, "already_covered": 0, "blocklisted": 0}
    seen = set()
    for c in candidates:
        if c.get("source") != "linkedin_fallback":
            continue
        company = (c.get("company") or "").strip()
        key = normalize_company(company)
        if not key or key in seen:
            continue
        seen.add(key)
        if key in covered:
            counts["already_covered"] += 1
        elif BLOCKLIST.search(company):
            counts["blocklisted"] += 1
        elif key in gaps:
            gaps[key]["times_seen"] = str(int(gaps[key]["times_seen"]) + 1)
            gaps[key]["last_seen"] = today
            counts["bumped"] += 1
        else:
            gaps[key] = {"company": company, "sample_url": c.get("url", ""),
                         "role_title": c.get("title", ""), "location": c.get("location", ""),
                         "first_seen": today, "last_seen": today, "times_seen": "1"}
            counts["new"] += 1
    return counts


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--candidates", help="JSON from linkedin_fallback.py or discover.py")
    p.add_argument("--remove", nargs="+", metavar="COMPANY", help="clear handled companies")
    p.add_argument("--csv", default=os.path.join(HERE, "ats-coverage-gaps.csv"))
    p.add_argument("--targets", default=os.path.join(HERE, "ats-targets.yaml"))
    args = p.parse_args()
    if not (args.candidates or args.remove):
        p.error("pass --candidates or --remove")

    gaps = load_gaps(args.csv)
    if args.remove:
        for name in args.remove:
            print(("removed" if gaps.pop(normalize_company(name), None) else "not found") + f": {name}")
    if args.candidates:
        with open(args.candidates, encoding="utf-8") as f:
            raw = json.load(f)
        with open(args.targets, encoding="utf-8") as f:
            covered = {normalize_company(e["company"]) for e in yaml.safe_load(f) or []}
        print(json.dumps(log_gaps(raw.get("candidates", raw) if isinstance(raw, dict) else raw,
                                  covered, gaps, dt.date.today().isoformat())))
    write_gaps(args.csv, gaps)
    print(f"{len(gaps)} companies queued")


if __name__ == "__main__":
    main()
