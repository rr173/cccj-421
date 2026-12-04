"""Simulated machines and the message bus.

* ``Narrator`` turns actually played host frames into messages.  It knows
  only its own entries.  It never sees the audience clock bookkeeping or
  the listener store.
* ``Listener`` is an append-only receipt store.  It knows only messages.
* ``Bus`` is a serialized simulated link with latency and impairment policy.
  There are no shared transactions between a player and the listener.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import scenario as sc
from .btoken import frame_body, frame_account
from .util import FRAME_US


class Narrator:
    """One narration player.  Messages are emitted at play time and drained
    by the bus independently (never synchronously with the listener)."""

    def __init__(self, track):
        self.track = track
        self.epoch = 0
        self.seq = 0
        self.entries = []
        self.outbox = []
        self.played = []             # audit of actually played frames

    # -- entries ---------------------------------------------------------
    def start_entry(self, eid, sidx, a0, host0):
        gen = sum(1 for e in self.entries if e["seg"] == sidx)
        self.entries.append({"eid": eid, "seg": sidx, "a0": a0,
                             "host0": host0, "gen": gen,
                             "epoch": self.epoch})
        return self.entries[-1]

    def entry(self, sidx):
        for e in reversed(self.entries):
            if e["seg"] == sidx:
                return e
        raise KeyError(sidx)

    # -- play ------------------------------------------------------------
    def play(self, sidx, aud, host):
        e = self.entry(sidx)
        self.seq += 1
        msg = {
            "track": self.track, "seq": self.seq, "epoch": self.epoch,
            "eid": e["eid"], "gen": e["gen"], "seg": sidx,
            "a0": e["a0"], "host0": e["host0"], "aud": aud, "host": host,
            "body": frame_body(sc.NARRATION, sidx, host),
            "acct": frame_account(sc.NARRATION, sidx, e["eid"], self.track,
                                  aud, host, e["a0"]),
            "t_send": aud * FRAME_US,
        }
        self.outbox.append(msg)
        self.played.append({"seg": sidx, "aud": aud, "host": host,
                            "eid": e["eid"], "msg_id": self.seq})
        return msg

    def drain(self, until_us):
        ready, keep = [], []
        for m in self.outbox:
            (ready if m["t_send"] <= until_us else keep).append(m)
        self.outbox = keep
        return ready

    def restart(self):
        self.epoch += 1
        self.seq += 1_000_000        # sequence lease jump, aids audit


@dataclass
class Receipt:
    track: int
    seg: int
    aud: int
    host: int
    state: str                 # content | audio_cleared | saving_stopped
    body: str | None
    acct: str
    arrive_us: int
    path: str


class Listener:
    """Append-only receipt store; the only input to the joins."""

    def __init__(self):
        self._rows: list[Receipt] = []
        self._committed = 0

    def append(self, receipt, committed=True):
        self._rows.append(receipt)
        if committed:
            self._committed = len(self._rows)

    def commit(self):
        self._committed = len(self._rows)

    def crash(self):
        """Restart: uncommitted in-flight rows are lost."""
        self._rows = self._rows[:self._committed]

    def rows(self, track=None):
        if track is None:
            return [r for r in self._rows[:self._committed]]
        return [r for r in self._rows[:self._committed] if r.track == track]

    def merged(self, track):
        """First receipt per audible frame (duplicates merged)."""
        out = {}
        for r in self.rows(track):
            out.setdefault(r.aud, r)
        return out


class Bus:
    """Serialized simulated link with delay, loss and save policy."""

    def __init__(self, listener):
        self.listener = listener
        self.delivered = []
        self.lost = {}
        self.events = []

    def send(self, msg, path="stream"):
        t, aud = msg["track"], msg["aud"]
        arrive = msg["t_send"] + sc.LATENCY * FRAME_US
        arrive_aud = int(arrive // FRAME_US)
        if sc.LISTENER_DOWN[0] <= arrive_aud <= sc.LISTENER_DOWN[1]:
            stage = ("accepted_lost_in_flight" if aud >= sc.LISTENER_DOWN[0]
                     else "unreceived_before_down")
            self._lose(t, aud, msg["seg"], stage)
            return None
        lo, hi = sc.LINK_LOSS.get(t, (1, -1))
        if lo <= aud <= hi:
            self._lose(t, aud, msg["seg"], "played_never_received")
            return None
        state, body = self._save_policy(aud, msg["body"])
        receipt = Receipt(track=t, seg=msg["seg"], aud=aud, host=msg["host"],
                          state=state, body=body, acct=msg["acct"],
                          arrive_us=arrive, path=path)
        self.listener.append(receipt)
        self.delivered.append(receipt)
        self.events.append({"kind": "receipt", "track": t, "aud": aud,
                            "state": state, "arrive_aud": arrive_aud,
                            "path": path})
        return receipt

    def _lose(self, track, aud, sidx, stage):
        self.lost.setdefault(track, {}).setdefault(
            aud, {"stage": stage, "seg": sidx})
        self.events.append({"kind": "lost", "track": track, "aud": aud,
                            "stage": stage})

    @staticmethod
    def _save_policy(aud, body):
        a_lo, a_hi = sc.CLEARED_AUDIO
        s_lo, s_hi = sc.STOPPED_SAVING
        if a_lo <= aud <= a_hi:
            return "audio_cleared", None      # fact kept, audio gone
        if s_lo <= aud <= s_hi:
            return "saving_stopped", None     # fact kept, nothing saved
        return "content", body


def build_scenario():
    narrators = {1: Narrator(1), 2: Narrator(2)}
    for track, entries in sc.LEDGER.items():
        n = narrators[track]
        for (eid, sidx, a0, host0, alo, ahi) in entries:
            n.start_entry(eid, sidx, a0, host0)
            for aud in range(alo, ahi + 1):
                host = host0 + (aud - a0)
                if 0 <= host <= sc.host_limit(sidx):
                    n.play(sidx, aud, host)
    return narrators
