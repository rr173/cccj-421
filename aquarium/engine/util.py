"""Small deterministic helpers shared by the engine and the backend.

Only the standard library is used, so everything imports cleanly under
``python -I`` and never depends on ``PYTHONHASHSEED``.
"""

from __future__ import annotations

import json

FRAME_US = 1000


def stable_json(value):
    """Canonical JSON: sorted keys, no whitespace differences."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def load_json(text):
    return json.loads(text)


def aud_us(aud):
    """Audible frame -> simulated microseconds (frame starts)."""
    return aud * FRAME_US


def us_aud(us):
    """Simulated microseconds -> audible frame containing it."""
    return int(us // FRAME_US)


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def in_ranges(a, ranges):
    return any(lo <= a <= hi for lo, hi in ranges)


def runs(values):
    """Collapse a sorted iterable of ints into inclusive [from, to] runs."""
    seq = sorted(set(values))
    out = []
    for v in seq:
        if out and out[-1][1] + 1 == v:
            out[-1][1] = v
        else:
            out.append([v, v])
    return out


def expand(spans):
    out = []
    for lo, hi in spans:
        out.extend(range(lo, hi + 1))
    return out
