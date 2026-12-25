"""Tests for tracker_io, add_opportunity, log_coverage_gaps, resolve_ats_url and
the spreadsheet-aware parts of discover/dedup. No network.

Runnable two ways:
    pytest
    python3 tests/test_tracker_tools.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from openpyxl import Workbook, load_workbook  # noqa: E402
import discover  # noqa: E402
import tracker_io  # noqa: E402
from add_opportunity import add  # noqa: E402
from dedup_check import classify, load_rejected_opps  # noqa: E402
from log_coverage_gaps import log_gaps  # noqa: E402
from resolve_ats_url import find_entry, pick_match  # noqa: E402

HEADER = ["S.No", "Title", "Company name", "Link", "Company Posting URL", "Worth Applying"]
LI = "https://www.linkedin.com/jobs/view/999/"


def _book(d):
    path = os.path.join(d, "opps.xlsx")
    wb = Workbook()
    wb.active.title = "Opportunities"
    wb.active.append(HEADER)
    rej = wb.create_sheet("Rejected opportunities")
    rej.append(HEADER)
    rej.append([1, "Senior TPM, Security", "Acme Inc", "https://boards.greenhouse.io/acme/jobs/5", LI, "N"])
    wb.save(path)
    return path


def _raises(exc, fn):
    try:
        fn()
    except exc:
        return True
    return False


def test_add_numbers_rows_and_skips_known_roles():
    with tempfile.TemporaryDirectory() as d:
        path = _book(d)
        assert add(path, {"Title": "Staff TPM", "Company name": "Beta", "Link": "https://x"})
        assert not add(path, {"Title": "Staff TPM", "Company name": "Beta Inc", "Link": "https://y"})
        # Declined before, spelled differently: must not come back.
        assert not add(path, {"Title": "Sr. TPM - Security", "Company name": "Acme", "Link": "https://z"})
        rows = list(load_workbook(path)["Opportunities"].iter_rows(min_row=2, values_only=True))
        assert [(r[0], r[1]) for r in rows] == [(1, "Staff TPM")]


def test_second_writer_waits_for_the_lock():
    if tracker_io.fcntl is None:
        return
    with tempfile.TemporaryDirectory() as d:
        path = _book(d)

        def second():
            with tracker_io.tracker_lock(path, timeout=0):
                pass
        with tracker_io.tracker_lock(path):
            assert _raises(tracker_io.LockTimeout, second)
        second()  # released


def test_refuses_to_save_over_an_outside_change():
    with tempfile.TemporaryDirectory() as d:
        path = _book(d)

        def edit():
            with tracker_io.edit_workbook(path) as wb:
                os.utime(path, ns=(1, 1))
                wb["Opportunities"].append(["lost"])
        assert _raises(RuntimeError, edit)
        assert load_workbook(path)["Opportunities"].max_row == 1


def test_backlog_and_mirror_link_dedup():
    with tempfile.TemporaryDirectory() as d:
        path = _book(d)
        assert ("acme", "senior technical program manager security") in discover.load_backlog(path)
        # Matched only through the LinkedIn mirror column.
        out = classify([{"company": "Other", "title": "Different", "url": LI}],
                       {}, [], load_rejected_opps(path))
        assert out[0]["match_source"] == "rejected_opps_url"
    assert discover.load_backlog("/nope.xlsx") == set()


def test_coverage_gaps_queue():
    gaps = {}
    c = [{"company": n, "source": "linkedin_fallback"} for n in
         ("NewCo", "NewCo Inc", "Known", "Acme Staffing")] + [{"company": "FromATS"}]
    assert log_gaps(c, {"known"}, gaps, "2026-01-01") == {
        "new": 1, "bumped": 0, "already_covered": 1, "blocklisted": 1}
    log_gaps(c, {"known"}, gaps, "2026-01-08")
    assert gaps["newco"]["times_seen"] == "2" and gaps["newco"]["first_seen"] == "2026-01-01"


def test_resolver_matching_is_conservative():
    entries = [{"company": "Motive Studio"}, {"company": "Beta"}]
    assert find_entry("Motive", entries) is None
    assert find_entry("Beta Canada", entries)["company"] == "Beta"
    roles = [{"title": "Staff TPM - Security", "location": "San Francisco, CA", "url": "sf"},
             {"title": "Staff TPM - Security", "location": "Toronto, ON", "url": "to"}]
    assert pick_match("Staff Technical Program Manager, Security", roles)["url"] == "to"
    assert pick_match("Staff TPM, Cloud Platform Reliability", roles) is None


if __name__ == "__main__":
    failed = 0
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        try:
            fn()
            print(f"PASS  {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {fn.__name__}: {e}")
    print(f"\n{len(fns) - failed} / {len(fns)} passed")
    sys.exit(1 if failed else 0)
