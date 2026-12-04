"""Three-machine restart recovery tests."""

import unittest

from aquarium.engine import scenario as sc
from aquarium.engine.machines import Listener, Narrator
from aquarium.engine.restart import recover
from aquarium.engine.runner import run
from aquarium.engine.util import FRAME_US


class RestartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run()

    def test_recovery_report_is_clean(self):
        rr = recover(self.result)
        self.assertTrue(rr.ok, rr.problems)
        self.assertTrue(rr.host["plan_identical"])
        self.assertFalse(rr.host["announcements_replayed"])

    def test_host_restart_resumes_absolute_clock(self):
        rr = recover(self.result)
        self.assertEqual(rr.host["clock_resumes_at_us"],
                         (sc.HOST_DOWN[1] + 1) * FRAME_US)
        self.assertEqual(rr.host["crash_aud"], sc.HOST_DOWN[0])

    def test_narrator_restart_is_late_join_not_replay(self):
        rr = recover(self.result)
        for t in (1, 2):
            rep = rr.narrators[t]
            self.assertTrue(rep["late_join_ok"])
            entries = rep["entries"]
            restart_entries = [e for e in entries if e["resumed_after_down"]]
            self.assertTrue(restart_entries)
            for e in restart_entries:
                self.assertGreater(e["host0"], 0,
                                   "restart must seek, not restart at 0")

    def test_narrator_never_repeats_a_host_frame(self):
        self.assertEqual(self.result.multiplicity(), [])
        for t, n in self.result.narrators.items():
            per_entry = {}
            for p in n.played:
                per_entry.setdefault(p["eid"], []).append(p["host"])
            for eid, hosts in per_entry.items():
                self.assertEqual(len(hosts), len(set(hosts)), (t, eid))

    def test_restart_announced_but_never_sounded(self):
        planned = [p for p in sc.PRESSES if not p["sounded"]]
        self.assertTrue(planned)
        for p in planned:
            self.assertIsNone(sc.played(p["track"], p["start"]),
                              "announced start must not be claimed as played")

    def test_listener_restart_loses_only_uncommitted_rows(self):
        lis = Listener()
        lis.append("row-0")            # committed before the crash
        lis.append("row-1", committed=False)  # accepted, in flight
        lis.append("row-2", committed=False)
        lis.crash()
        self.assertEqual(lis.rows(), ["row-0"])

    def test_in_flight_loss_is_not_empty_in_join(self):
        rr = recover(self.result)
        self.assertEqual(rr.listener["converted_to_empty"], 0)
        rep = self.result.final()
        inst = self.result.join.instants()
        lo, hi = sc.LISTENER_DOWN
        for t in (1, 2):
            merged = self.result.listener.merged(t)
            for a in range(lo - sc.LATENCY, hi + 1):
                row = merged.get(a)
                if row is None:
                    continue
                self.assertNotEqual(row.state, "audio_cleared")
                self.assertNotEqual(row.state, "saving_stopped")

    def test_each_machine_has_a_declared_restart_window(self):
        self.assertEqual(sc.HOST_DOWN[0] < sc.HOST_DOWN[1], True)
        self.assertEqual(len(sc.LISTENER_DOWN), 2)
        for t in (1, 2):
            self.assertTrue(sc.DOWN[t])


if __name__ == "__main__":
    unittest.main()
