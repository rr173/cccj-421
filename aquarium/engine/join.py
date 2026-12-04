"""Audience join: streaming view and final view.

The only input is the listener's receipt store (plus scenario constants for
declared downtimes).  The output distinguishes all required facts:

==============  ============================================================
state           meaning
==============  ============================================================
content         received, audio present
audio_cleared   received, audio was cleared later (receipt fact retained)
saving_stopped  received, receiver had stopped saving (fact retained)
silent          narrator had no stream (declared downtime / restart)
gap             played or accepted but never received -- never invented
missing         history older than the durable prefix, unrecoverable
idle            nobody had a stream at that instant
==============  ============================================================

Streaming semantics: rows become visible as their receipts are committed.
A cut has no wait on the listener: the new segment's receipts join as they
arrive, while the previous segment's already-received frames stay history.
The final join is emitted at ``narration_end + FINAL_GRACE`` once the bus
delivered every recoverable message; it is independent of the listener's
locking/organizing of older segments.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import scenario as sc
from .util import runs, FRAME_US

LOCK_DELAY = sc.LOCK_DELAY


@dataclass
class TrackView:
    track: int
    span: list | None
    prefix: list | None
    rows: list = field(default_factory=list)

    def merged(self):
        out = []
        for r in self.rows:
            if (out and out[-1]["state"] == r["state"]
                    and out[-1]["seg"] == r["seg"]
                    and out[-1]["to"] + 1 == r["aud"]):
                out[-1]["to"] = r["aud"]
            else:
                out.append({"from": r["aud"], "to": r["aud"],
                            "state": r["state"], "seg": r["seg"],
                            "track": self.track})
        return out


class Join:
    def __init__(self, listener, lost, duplicates, narration_end, grace):
        self.listener = listener
        self.lost = lost
        self.duplicates = duplicates
        self.narration_end = narration_end
        self.grace = grace

    # ------------------------------------------------------------- helpers
    def prefix(self, track):
        rs = self.listener.merged(track)
        if not rs:
            return None
        first = min(rs)
        end = first - 1
        a = first
        while a in rs:
            end = a
            a += 1
        return [first, end]

    def duplicate_frames(self, track):
        counts = {}
        for r in self.listener.rows(track):
            counts[r.aud] = counts.get(r.aud, 0) + 1
        return runs([a for a, n in counts.items() if n > 1])

    def track_view(self, track):
        merged = self.listener.merged(track)
        lost = self.lost.get(track, {})
        if not merged and not lost:
            return TrackView(track, None, None)
        lo = min(list(merged) + list(lost))
        hi = max(list(merged) + list(lost))
        prefix = self.prefix(track)
        prefix_end = prefix[1] if prefix else lo - 1
        rows = []
        for a in range(lo, hi + 1):
            r = merged.get(a)
            if r is not None:
                rows.append({"aud": a, "state": r.state, "seg": r.seg,
                             "host": r.host, "body": r.body,
                             "received": True})
                continue
            l = lost.get(a)
            if l is not None:
                rows.append({"aud": a, "state": "gap", "seg": l["seg"],
                             "stage": l["stage"], "received": False})
                continue
            if sc.is_down(track, a):
                rows.append({"aud": a, "state": "silent", "seg": None,
                             "received": False})
                continue
            segn = self.covered(track, a)
            if segn is not None:
                rows.append({"aud": a,
                             "state": "missing" if a <= prefix_end else "gap",
                             "seg": segn, "stage": "no_receipt",
                             "received": False})
                continue
            rows.append({"aud": a, "state": "idle", "seg": None,
                         "received": False})
        return TrackView(track, [lo, hi], prefix, rows)

    @staticmethod
    def covered(track, aud):
        for (eid, sidx, lo, hi) in sc.coverage(track):
            if lo <= aud <= hi:
                return sidx
        return None

    # ------------------------------------------------------------- reports
    def instants(self):
        """One entry per source track; duplicates already merged."""
        by = {}
        for t in (1, 2):
            for aud, r in self.listener.merged(t).items():
                slot = by.setdefault(aud, {"aud": aud, "sources": {}})
                slot["sources"][t] = {"state": r.state, "seg": r.seg,
                                      "host": r.host, "body": r.body}
        for a, it in by.items():
            it["n_sources"] = len(it["sources"])
            it["two_tracks"] = it["n_sources"] == 2
        return by

    def final(self):
        tracks = {t: self.track_view(t) for t in (1, 2)}
        inst = self.instants()

        def flat(state):
            vals = [r["aud"] for t in (1, 2) for r in tracks[t].rows
                    if r["state"] == state]
            return [[a, a] for a in sorted(set(vals))]

        return {
            "tracks": {
                str(t): {
                    "track": t,
                    "span": tracks[t].span,
                    "prefix": tracks[t].prefix,
                    "merged": tracks[t].merged(),
                    "duplicates_merged": self.duplicate_frames(t),
                } for t in (1, 2)
            },
            "two_track_instants": runs(
                [a for a, it in inst.items() if it["two_tracks"]]),
            "empty_but_received": runs(
                [a for a, it in inst.items()
                 if any(s["state"] in ("audio_cleared", "saving_stopped")
                        for s in it["sources"].values())]),
            "missing": flat("missing"),
            "gaps": {str(t): runs([r["aud"] for r in tracks[t].rows
                                   if r["state"] == "gap"])
                     for t in (1, 2)},
            "silent": {str(t): runs([r["aud"] for r in tracks[t].rows
                                     if r["state"] == "silent"])
                       for t in (1, 2)},
            "duplicate_resends": self.duplicates,
            "planned_starts": sc.planned_starts(),
            "announced_never_sounded": sc.announced_never_sounded(),
            "narration_end_us": self.narration_end * FRAME_US,
            "grace_us": self.grace * FRAME_US,
            "final_at_us": (self.narration_end + self.grace) * FRAME_US,
        }
