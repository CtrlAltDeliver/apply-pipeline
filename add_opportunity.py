#!/usr/bin/env python3
"""Append a role to the `Opportunities` sheet.

Skips a role that is already on either sheet, continues `S.No`, and leaves your
own columns (`Worth Applying`, `Valid?`, `Applied`) blank. A LinkedIn link is
resolved to the ATS-native one first when possible (resolve_ats_url.py); the
LinkedIn link moves to `Company Posting URL` so dedup can still match on it.

Run:
  python3 add_opportunity.py --company "Acme" --title "Senior TPM, Payments" \
      --location "Remote - Canada" --remote Y --link "https://..." \
      --posted 2026-01-10 --fitment "4 — strong payments overlap" --salary "CAD 160-190K"
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from normalize import normalize_company, normalize_title  # noqa: E402
from tracker_io import SkipSave, edit_workbook  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def _header(ws) -> list[str]:
    return [str(c.value or "").strip().lower() for c in ws[1]]


def add(path: str, role: dict) -> bool:
    """Append `role` (keyed by column header). False if it was already there."""
    key = (normalize_company(role["Company name"]), normalize_title(role["Title"]))
    added = False
    with edit_workbook(path, label="add_opportunity") as wb:
        for name in ("Opportunities", "Rejected opportunities"):
            if name not in wb.sheetnames:
                continue
            header = _header(wb[name])
            if "company name" not in header or "title" not in header:
                continue
            ci, ti = header.index("company name"), header.index("title")
            for row in wb[name].iter_rows(min_row=2, values_only=True):
                if row[ci] and (normalize_company(str(row[ci])), normalize_title(str(row[ti] or ""))) == key:
                    print(f"already on '{name}': {role['Company name']} — {role['Title']}")
                    raise SkipSave
        ws = wb["Opportunities"]
        header = _header(ws)
        values = {k.lower(): v for k, v in role.items()}
        values["remote (y/n)"] = values.get("remote")
        if "s.no" in header:
            col = header.index("s.no")
            values["s.no"] = 1 + max((r[col] for r in ws.iter_rows(min_row=2, values_only=True)
                                      if isinstance(r[col], int)), default=0)
        ws.append([values.get(h) or None for h in header])
        added = True
    return added


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--company", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--link", required=True)
    p.add_argument("--location", default="")
    p.add_argument("--remote", default="")
    p.add_argument("--posted", default="Unknown")
    p.add_argument("--fitment", default="")
    p.add_argument("--salary", default="Unknown")
    p.add_argument("--no-resolve", action="store_true", help="write --link exactly as given")
    p.add_argument("--opps", default=os.path.join(HERE, "TPM opportunities.xlsx"))
    args = p.parse_args()

    link, mirror = args.link, ""
    if "linkedin.com" in link.lower() and not args.no_resolve:
        try:
            from resolve_ats_url import resolve
            r = resolve(args.company, args.title)
        except Exception as e:  # noqa: BLE001 — a LinkedIn link beats no row
            r = {"url": None, "reason": type(e).__name__}
        if r["url"]:
            link, mirror = r["url"], args.link
        print(f"link: {link} ({r['reason']})")

    if add(args.opps, {
        "Title": args.title, "Company name": args.company, "Location": args.location,
        "Remote": args.remote, "Link": link, "Company Posting URL": mirror,
        "Posted on": args.posted, "Fitment": args.fitment, "Salary": args.salary,
    }):
        print(f"added: {args.company} — {args.title}")


if __name__ == "__main__":
    main()
