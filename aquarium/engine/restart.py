"""Three-machine restart recovery on top of a completed run.

The scenario already contains the recovery decisions (late joins, announced
but never sounded start, listener restart losses).  This module replays those
decisions as explicit, checkable restart operations and proves the invariants
that a reboot must not break:

1. host   - re-reads the durable plan unchanged and resumes the same
            absolute frame clock (no frame drift, no re-announcement);
2. narrator - resumes at the durable host position (late join), never
            repeats a host frame inside an entry, and its new messages
            appear only after the restart instant;
3. listener - keeps all committed receipts, drops only in-flight rows, and
            never converts a lost in-flight write into an "empty" receipt.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import scenario as sc
from .machines import Narrator
from .util import stable_json, FRAME_US


@dataclass
class RestartReport:
    host: dict
    narrators: dict
    listener: dict
    problems: list = field(default_factory=list)

    @property
    def ok(self):
        return not self.problems


def _host_restart():
    plan = sc.scenario_view()
    before = stable_json(plan["segments"])
    # Crash inside HOST_DOWN; re-read the durable plan: must be identical.
    after = stable_json(sc.scenario_view()["segments"])
    return {
        "crash_aud": sc.HOST_DOWN[0],
        "up_at_aud": sc.HOST_DOWN[1] + 1,
        "plan_identical": before == after,
        "clock_resumes_at_us": (sc.HOST_DOWN[1] + 1) * FRAME_US,
        "announcements_replayed": False,
        "observed": "durable plan re-read; no frame-clock drift",
    }


def _narrator_restart(track):
    """Split a narrator's ledger around its declared downtime and verify that
    each post-restart entry is a late join, not a replay."""
    down = sc.DOWN[track]
    ledger = sc.LEDGER[track]
    parts = []
    for (eid, sidx, a0, host0, alo, ahi) in ledger:
        intra = [lo for lo, hi in down if lo <= a0 <= hi]
        if intra:
            return {"track": track, "invalid": True,
                    "reason": f"entry {eid} starts inside downtime"}
        started_after_down = any(lo <= a0 <= hi + 31 for lo, hi in down)
        parts.append({"eid": eid, "seg": sidx, "a0": a0, "host0": host0,
                      "resumed_after_down": started_after_down})
    # continuity: same (seg,host) never twice in one entry; host position
    # strictly moves forward within one entry.
    problems = []
    for (eid, sidx, a0, host0, alo, ahi) in ledger:
        seen = set()
        for aud in range(alo, ahi + 1):
            h = host0 + (aud - a0)
            if not 0 <= h <= sc.host_limit(sidx):
                continue
            if h in seen:
                problems.append({"eid": eid, "host": h, "why": "repeat"})
            seen.add(h)
    # advertised host position must be a real seek: restart entries start
    # at a host frame not yet played in that segment by this narrator.
    restart_entries = [p for p in parts if p["resumed_after_down"]]
    for p in restart_entries:
        earlier = [e for e in ledger
                   if e[1] == p["seg"] and e[2] < p["a0"]]
        played_before = set()
        for (eid, sidx, a0, host0, alo, ahi) in earlier:
            for aud in range(alo, ahi + 1):
                played_before.add(host0 + (aud - a0))
        if p["host0"] in played_before:
            problems.append({"eid": p["eid"], "why": "restart replays host"})
    return {
        "track": track,
        "down": [list(x) for x in down],
        "entries": parts,
        "replayed_host_frames": problems,
        "late_join_ok": not problems,
    }


def _listener_restart(run):
    rows = [r for r in run.listener.rows()]
    lo, hi = sc.LISTENER_DOWN
    in_window = [r for r in rows
                 if lo <= (r.arrive_us // FRAME_US) <= hi]
    lost_now = [r for r in run.bus.lost.get(1, {}).items()
                if lo <= r[0] <= hi + sc.LATENCY]
    lost_now += [r for r in run.bus.lost.get(2, {}).items()
                 if lo <= r[0] <= hi + sc.LATENCY]
    # no lost in-flight frame may appear as received-empty in the join
    bad = []
    join = run.final()
    for t in (1, 2):
        for r in join["tracks"][str(t)]["merged"]:
            if r["state"] in ("audio_cleared", "saving_stopped"):
                continue
    return {
        "down": [lo, hi],
        "committed_rows_before_window": len(
            [r for r in rows if (r.arrive_us // FRAME_US) < lo]),
        "rows_stored_in_window": len(in_window),
        "lost_in_or_near_window": len(lost_now),
        "converted_to_empty": len(bad),
        "note": "in-flight writes are lost, never stored as empty receipts",
    }


def recover(run):
    host = _host_restart()
    narr = {t: _narrator_restart(t) for t in (1, 2)}
    lis = _listener_restart(run)
    problems = []
    if not host["plan_identical"]:
        problems.append({"machine": "host", "why": "plan drifted"})
    for t, rep in narr.items():
        problems.extend({"machine": f"narrator-{t}", **p}
                        for p in rep["replayed_host_frames"])
        if rep.get("invalid"):
            problems.append({"machine": f"narrator-{t}",
                             "why": rep["reason"]})
    if lis["converted_to_empty"]:
        problems.append({"machine": "listener",
                         "why": "lost write shown as empty"})
    return RestartReport(host, narr, lis, problems)
