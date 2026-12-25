#!/usr/bin/env python3
"""Safe read-modify-write for the tracker workbooks.

openpyxl loads a whole workbook into memory, so a writer that saves minutes
later overwrites every cell, including ones another process changed in between.
That happens easily once a scheduled run and a live session overlap: no error,
just missing edits.

Two protections:
  * an advisory lock held across the WHOLE load-modify-save. Locking only the
    save is not enough, because the copy in memory is already stale by then;
  * an atomic save (temp file + os.replace), so an interrupted write can't leave
    a truncated .xlsx where your tracker was.

    from tracker_io import edit_workbook

    with edit_workbook(path, label="my_script") as wb:
        ...mutate...
    # saved on clean exit; left untouched if the block raises

Every write is appended to `.tracker-writes.log` beside the workbook, so an
unexpected change can be traced to the script that made it.

Limits: the lock is cooperative and local. It can't stop Excel, or a cloud-sync
client, from replacing the file; `edit_workbook` detects that and refuses to
save. On Windows (no `fcntl`) the lock is skipped and only the change check and
atomic save apply.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import errno
import os
import tempfile
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

DEFAULT_TIMEOUT = 120.0  # seconds to wait for another writer
POLL_SECONDS = 0.25


class LockTimeout(RuntimeError):
    """Another writer held the lock for longer than the timeout."""


class SkipSave(Exception):
    """Raise inside `edit_workbook` to leave without saving (nothing to do)."""


@contextlib.contextmanager
def tracker_lock(target, *, timeout: float = DEFAULT_TIMEOUT, label: str = ""):
    """Hold an exclusive lock for `target`. Released by the OS if the process
    dies, so a stale lockfile can never wedge the tracker. Not re-entrant."""
    target = Path(target)
    if fcntl is None:
        yield
        return
    fh = open(target.parent / f".{target.name}.lock", "a+")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() >= deadline:
                    fh.seek(0)
                    raise LockTimeout(
                        f"could not lock {target.name} within {timeout:.0f}s; "
                        f"held by {fh.read().strip() or 'unknown'}") from None
                time.sleep(POLL_SECONDS)
        fh.seek(0)
        fh.truncate()
        fh.write(f"pid={os.getpid()} label={label or 'unknown'}\n")
        fh.flush()
        yield
    finally:
        fh.close()  # closing releases the flock


def _mtime(target: Path) -> int:
    return target.stat().st_mtime_ns if target.exists() else 0


def _audit(target: Path, label: str, note: str) -> None:
    with contextlib.suppress(OSError):
        with open(target.parent / ".tracker-writes.log", "a", encoding="utf-8") as fh:
            fh.write(f"{dt.datetime.now().isoformat(timespec='seconds')} pid={os.getpid()} "
                     f"label={label or 'unknown'} file={target.name} {note}\n")


def save_atomic(wb, target, *, label: str = "") -> None:
    """Save so the destination is never a partially written file."""
    target = Path(target)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".tmp.xlsx",
                               dir=str(target.parent))
    os.close(fd)
    try:
        wb.save(tmp)
        if target.exists():  # mkstemp creates 0600; keep the original's mode
            os.chmod(tmp, target.stat().st_mode & 0o777)
        os.replace(tmp, target)
        _audit(target, label, "saved")
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


@contextlib.contextmanager
def edit_workbook(target, *, label: str = "", timeout: float = DEFAULT_TIMEOUT):
    """Lock, load, yield the workbook, then save atomically and unlock."""
    from openpyxl import load_workbook

    target = Path(target)
    with tracker_lock(target, timeout=timeout, label=label):
        before = _mtime(target)
        wb = load_workbook(target)
        try:
            yield wb
        except SkipSave:
            return
        if _mtime(target) != before:
            _audit(target, label, "REFUSED - changed under lock")
            raise RuntimeError(
                f"{target.name} changed while locked: something is writing it without "
                "tracker_io. Nothing saved; re-run this edit.")
        save_atomic(wb, target, label=label)
