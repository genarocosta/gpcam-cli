"""Small helpers shared by everything: time formats, retries, bounded concurrency."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

BACKOFF = 2.0  # seconds; doubles after every failed attempt


def retry(fn, retries, when=lambda e: True):
    """Call fn(attempt), retrying failures that satisfy `when` with exponential backoff."""
    for n in range(retries + 1):
        try:
            return fn(n)
        except Exception as e:
            if n == retries or not when(e):
                raise
            time.sleep(BACKOFF * 2**n)


def pooled(workers, fn, items):
    """Map fn over items with at most `workers` threads.  The first failure propagates."""
    with ThreadPoolExecutor(max_workers=workers) as ex:
        try:
            return list(ex.map(fn, items))
        except BaseException:
            ex.shutdown(wait=False, cancel_futures=True)
            raise


def chunks(n, xs):
    return [xs[i : i + n] for i in range(0, len(xs), n)]


def parse_time(s):
    """Parse an ISO-ish timestamp ('T' or space, optional zone).  No zone means UTC."""
    t = datetime.fromisoformat(s)
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


def _base(t):
    return t.astimezone(timezone.utc).replace(microsecond=0, tzinfo=None)


def sql_time(t):
    """The text format the Haskell version stores in SQLite: no zone, no trailing zeros."""
    frac = f".{t.microsecond:06d}".rstrip("0") if t.microsecond else ""
    return _base(t).isoformat(" ") + frac


def show_time(t):
    return sql_time(t) + " UTC"


def iso_time(t):
    us = t.microsecond
    frac = "" if not us else f".{us // 1000:03d}" if us % 1000 == 0 else f".{us:06d}"
    return _base(t).isoformat() + frac + "Z"
