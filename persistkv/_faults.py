"""Crash-injection hook used only by tests.

When PERSISTKV_CRASH_AT=<point> is set, the process dies instantly
(os._exit, no cleanup, no flushing) the first time that named point is hit
after PERSISTKV_CRASH_SKIP hits have been skipped. Unset => a cheap no-op.
"""
import os

_hits: dict = {}


def maybe_crash(point: str) -> None:
    if os.environ.get("PERSISTKV_CRASH_AT") != point:
        return
    _hits[point] = _hits.get(point, 0) + 1
    if _hits[point] > int(os.environ.get("PERSISTKV_CRASH_SKIP", "0")):
        os._exit(137)
