"""The rehearsal runner: host, narrators, bus, listener, final join.

``run`` is fully deterministic: no wall clock, no randomness, no real
device.  It produces the same message trace and the same final report on
every run.

Restart handling (three machines):

* host      - a crash inside ``HOST_DOWN`` re-reads the durable plan; the
              absolute frame clock resumes without drift;
* narrators - a restart is represented by a fresh entry (late join) whose
              host position comes from durable audio state only.  The
              ledger in ``scenario`` already encodes it; ``check`` verifies
              no host frame repeats within an entry;
* listener  - a restart drops *uncommitted* rows: those sends are lost in
              flight, they are never converted into received-but-empty.
              The join therefore keeps them as unreceived places (never
              as "audio cleared").
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import scenario as sc
from .machines import Bus, Listener, Narrator
from .join import Join
from .util import stable_json, FRAME_US


@dataclass
class Run:
    narrators: dict
    listener: Listener
    bus: Bus
    join: Join
    trace: list = field(default_factory=list)

    def final(self):
        return self.join.final()

    def final_json(self):
        return stable_json(self.final())

    def receipt_rows(self, track=None):
        return [r.__dict__ for r in self.listener.rows(track)]

    def message_count(self):
        return sum(len(n.played) for n in self.narrators.values())

    def multiplicity(self):
        """(track, seg, host) played more than once anywhere (audit)."""
        seen, bad = set(), []
        for t, n in self.narrators.items():
            for p in n.played:
                key = (t, p["seg"], p["host"])
                if key in seen:
                    bad.append(key)
                seen.add(key)
        return bad


def run(until_us=None):
    """Run the rehearsal; returns the full ``Run``.

    ``until_us`` optionally stops message delivery early (streaming view).
    """
    narrators = {}
    for track, entries in sc.LEDGER.items():
        n = Narrator(track)
        for (eid, sidx, a0, host0, alo, ahi) in entries:
            n.start_entry(eid, sidx, a0, host0)
            for aud in range(alo, ahi + 1):
                host = host0 + (aud - a0)
                if 0 <= host <= sc.host_limit(sidx):
                    n.play(sidx, aud, host)
        narrators[track] = n

    listener = Listener()
    bus = Bus(listener)
    trace = []

    horizon_us = (sc.AUDIBLE_END + sc.FINAL_GRACE) * FRAME_US
    stop_us = horizon_us if until_us is None else min(until_us, horizon_us)

    # one serialized pass: every send in (time, track, seq) order
    sends = []
    for t, n in narrators.items():
        for m in n.outbox:
            sends.append((m["t_send"], t, m["seq"], m))
    sends.sort(key=lambda x: (x[0], x[1], x[2]))

    for send_us, t, seq, msg in sends:
        if send_us > stop_us:
            break
        receipt = bus.send(msg, path="stream")
        if receipt is not None:
            trace.append({"when_us": send_us, "kind": "receipt",
                          "aud": receipt.aud, "track": t,
                          "arrive_us": receipt.arrive_us})

    resend_report = []
    for d in sc.DUPLICATE_RESENDS:
        report = {"track": d["track"], "from": d["from"], "to": d["to"],
                  "at": d["at"], "why": d["why"]}
        if until_us is None:
            # duplicate re-sends: same bus, later; the store must merge them
            for m in narrators[d["track"]].outbox:
                if d["from"] <= m["aud"] <= d["to"]:
                    at = (d["at"] + (m["aud"] - d["from"])) * FRAME_US
                    m2 = dict(m, t_send=at)
                    bus.send(m2, path="resend")
            report["received_rows"] = len(
                [r for r in listener.rows(d["track"]) if r.path == "resend"])
        resend_report.append(report)

    listener.commit()
    j = Join(listener, bus.lost, resend_report,
             sc.AUDIBLE_END, sc.FINAL_GRACE)
    return Run(narrators=narrators, listener=listener, bus=bus, join=j,
               trace=trace)


def streaming(now_us):
    """Streaming view at a wall-clock instant (delivery truncated there)."""
    r = run(until_us=now_us)
    return r.join.final(), r


def verify_determinism():
    a = run()
    b = run()
    return (a.final_json() == b.final_json()
            and a.message_count() == b.message_count())
