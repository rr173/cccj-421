"""Scenario data: one rehearsal of the aquarium narration.

This module is pure data plus tiny lookups.  It describes *what the narrators
actually play*, *what the host announces*, the link/save impairments and the
restart windows.  It never describes the audience's final view -- that is
computed by the engine from receipts only.

Clock
-----
* audible frame ``a`` is a 1-based integer; frame ``a`` starts at simulated
  microsecond ``a * 1000``.
* a player sample ``t`` starts at ``t * 1000`` and sounds at frame ``t + 1``.
* one *stream entry* plays one segment from a host position:
  ``host(a) = host0 + (a - a0)``.  Entries on one narrator never overlap and
  never repeat a host frame.
* a segment cut is a planned start of the next segment: when the next segment
  truly sounds, frames of the previous segment already delivered to listeners
  remain valid history.  If both narrators sound at one frame, both tracks
  are kept.

Scenario number line (audible frames)::

  seg1 101..301      seg2 311..561      seg3 571..801
  seg4 701..1051 (beta planned early, overlaps seg3)   seg5 1061..1291
"""

from __future__ import annotations

from .util import runs

NARRATION = "narr-01"

SEGMENTS = [
    {"idx": 1, "key": "intro", "audio_start": 100, "end_frame": 300,
     "primary": 1, "starts": 101},
    {"idx": 2, "key": "feed", "audio_start": 310, "end_frame": 560,
     "primary": 2, "starts": 311},
    {"idx": 3, "key": "lift", "audio_start": 570, "end_frame": 800,
     "primary": 1, "starts": 571},
    {"idx": 4, "key": "depth", "audio_start": 810, "end_frame": 1050,
     "primary": 2, "starts": 701},     # announced early start
    {"idx": 5, "key": "closing", "audio_start": 1060, "end_frame": 1290,
     "primary": 1, "starts": 1061},
]

# Played ledger per narrator:
# (entry_id, seg, a0, host0, audible_lo, audible_hi)
LEDGER = {
    1: [  # nar-alpha
        ("a-intro",   1, 101, 0, 101, 199),   # restart interrupts this entry
        ("a-intro-2", 1, 230, 129, 230, 301),  # late join at host 129
        ("a-lift",    3, 571, 0, 571, 801),
        ("a-close",   5, 1061, 0, 1061, 1291),
    ],
    2: [  # nar-beta
        ("b-feed",    2, 311, 0, 311, 469),   # 400..430 swallowed by link loss
        ("b-feed-2",  2, 501, 190, 501, 561),  # restart late join at host 190
        ("b-depth",   4, 701, 0, 701, 941),    # planned early start (press 695)
    ],
}

# Host announcements.  ``sounded`` False = plan announced, never sounded.
PRESSES = [
    {"track": 2, "press": 695, "start": 701, "announce": 690,
     "sounded": True,
     "note": "beta starts segment 4 while alpha still sounds segment 3"},
    {"track": 1, "press": 935, "start": 941, "announce": 930,
     "sounded": False,
     "note": "alpha absorbed the press during downtime; the announced start "
             "never sounded; closing starts at 1061"},
]

CUT = {"track": 2, "from_seg": 3, "to_seg": 4, "press": 695, "start": 701,
       "announce": 690, "arrive": 698}

# Save policy on the audience receiver (receipt arrives first, then this):
CLEARED_AUDIO = (720, 729)       # received, audio cleared afterwards
STOPPED_SAVING = (740, 759)      # received, receiver stopped saving
LINK_LOSS = {2: (400, 430)}      # beta frames played, never reached listener
LISTENER_DOWN = (900, 919)       # listener restart: arrivals lost in flight
HOST_DOWN = (950, 999)           # host restart: plan re-read from disk

# Windows where a narrator emitted no stream at all (declared downtime).
DOWN = {1: [(200, 229)], 2: [(470, 500)]}

DUPLICATE_RESENDS = [
    {"track": 2, "from": 320, "to": 329, "at": 620, "why": "ack lost"},
    {"track": 1, "from": 1100, "to": 1109, "at": 1200, "why": "ack lost"},
]

AUDIBLE_END = 1291
FRAME_END = 1291
LOCK_DELAY = 40
LATENCY = 10          # narrator -> listener, frames
ANNOUNCE_LATENCY = 8  # host -> everyone, frames
FINAL_GRACE = 90      # frames after narration end for the final join


def seg(idx):
    return next(s for s in SEGMENTS if s["idx"] == idx)


def host_limit(idx):
    """Highest host frame index of a segment (inclusive)."""
    s = seg(idx)
    return s["end_frame"] - s["audio_start"]


def host_frame(idx, a0, host0, aud):
    return host0 + (aud - a0)


def ledger(track):
    return LEDGER[track]


def coverage(track):
    """(entry_id, seg, lo, hi) of audible frames actually sounded."""
    out = []
    for (eid, sidx, a0, host0, alo, ahi) in LEDGER[track]:
        out.append((eid, sidx, max(alo, a0 - host0),
                    min(ahi, a0 + host_limit(sidx) - host0)))
    return out


def played(track, aud):
    """(seg, host) actually played at this audible frame, or None."""
    for (eid, sidx, a0, host0, alo, ahi) in LEDGER[track]:
        if alo <= aud <= ahi:
            host = host0 + (aud - a0)
            if 0 <= host <= host_limit(sidx):
                return sidx, host
    return None


def is_down(track, aud):
    return any(lo <= aud <= hi for lo, hi in DOWN.get(track, []))


def downtime_runs(track):
    return [list(x) for x in DOWN.get(track, [])]


def save_policy():
    return {
        "audio_cleared": list(CLEARED_AUDIO),
        "saving_stopped": list(STOPPED_SAVING),
        "duplicate_resends": [dict(d) for d in DUPLICATE_RESENDS],
        "lock_delay": LOCK_DELAY,
    }


def planned_starts():
    return [dict(p) for p in PRESSES]


def announced_never_sounded():
    """Host announcements with no audio behind them at all."""
    return [dict(p) for p in PRESSES if not p["sounded"]]


def scenario_view():
    return {
        "narration": NARRATION,
        "segments": [dict(s) for s in SEGMENTS],
        "played_ledger": {t: [list(e) for e in LEDGER[t]] for t in LEDGER},
        "presses": planned_starts(),
        "cut": dict(CUT),
        "link_loss": {str(k): list(v) for k, v in LINK_LOSS.items()},
        "listener_down": list(LISTENER_DOWN),
        "host_down": list(HOST_DOWN),
        "narrator_down": {str(k): downtime_runs(k) for k in DOWN},
        "save_policy": save_policy(),
        "narration_end": AUDIBLE_END,
        "final_grace": FINAL_GRACE,
        "latency": LATENCY,
        "announce_latency": ANNOUNCE_LATENCY,
    }


# Sanity helper used by tests and the CLI self-check.
def continuity_errors():
    """No narrator entry may repeat a (seg, host) pair."""
    errs = []
    for track, ents in LEDGER.items():
        for (eid, sidx, a0, host0, alo, ahi) in ents:
            seen = set()
            for aud in range(alo, ahi + 1):
                host = host0 + (aud - a0)
                if not 0 <= host <= host_limit(sidx):
                    continue
                if host in seen:
                    errs.append({"track": track, "seg": sidx, "host": host})
                seen.add(host)
    return errs
