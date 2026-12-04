"""Join semantics: every required fact is visible and exclusive."""

import unittest

from aquarium.engine.runner import run
from aquarium.engine import scenario as sc


def _runs_of(merged, state):
    return [r for r in merged if r["state"] == state]


class JoinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run()
        cls.rep = cls.result.final()

    def track(self, t):
        return self.rep["tracks"][str(t)]["merged"]

    def test_duplicate_frames_are_merged(self):
        # A resent frame is received twice but appears once per (track, aud).
        for t in (1, 2):
            rows = _runs_of(self.track(t), "content")
            for r in rows:
                self.assertLessEqual(r["to"] - r["from"] + 1,
                                     sc.AUDIBLE_END)
        dups = self.rep["tracks"]["1"]["duplicates_merged"]
        self.assertIn([1100, 1109], dups)
        self.assertIn([320, 329],
                      self.rep["tracks"]["2"]["duplicates_merged"])
        # merged instants never carry two entries of one track
        for aud, it in self.result.join.instants().items():
            self.assertLessEqual(it["n_sources"], 2)
            self.assertEqual(it["n_sources"], len(it["sources"]))

    def test_two_tracks_at_the_same_instant(self):
        self.assertIn([701, 801], self.rep["two_track_instants"])
        for lo, hi in self.rep["two_track_instants"]:
            for a in range(lo, hi + 1):
                self.assertEqual(len(self.result.join.instants()[a]["sources"]), 2)
        self.assertEqual(self.rep["two_track_instants"], [[701, 801]])

    def test_audio_cleared_but_previously_received(self):
        expected = [[720, 729], [740, 759]]
        self.assertEqual(self.rep["empty_but_received"], expected)
        for t in (1, 2):
            states = {(r["from"], r["to"]): r["state"]
                      for r in self.track(t)}
            self.assertEqual(states.get((720, 729)), "audio_cleared")
            self.assertEqual(states.get((740, 759)), "saving_stopped")

    def test_planned_but_never_received_is_a_gap_not_empty(self):
        # beta link loss: played frames never arrived -> gap, no audio
        for lo, hi in self.rep["gaps"]["2"]:
            for a in range(lo, hi + 1):
                self.assertNotIn(a, self.result.listener.merged(2))
        self.assertIn([400, 430], self.rep["gaps"]["2"])
        self.assertIn([890, 909], self.rep["gaps"]["2"])
        # the joined content must not contain anything for those frames
        inst = self.result.join.instants()
        for a in range(400, 431):
            self.assertNotIn(a, inst)
            self.assertNotIn(2, inst.get(a, {"sources": {}})["sources"])

    def test_unreceived_is_never_shown_as_empty(self):
        for t in (1, 2):
            for r in self.track(t):
                if r["state"] in ("audio_cleared", "saving_stopped"):
                    aud = r["from"]
                    self.assertIn(aud, self.result.listener.merged(t),
                                  "empty state without receipt")

    def test_no_frame_is_ever_missing(self):
        self.assertEqual(self.rep["missing"], [])

    def test_announced_start_that_never_sounded_is_reported(self):
        never = self.rep["announced_never_sounded"]
        self.assertEqual(len(never), 1)
        self.assertEqual(never[0]["track"], 1)
        self.assertEqual(never[0]["start"], 941)
        self.assertIsNone(sc.played(1, 941))
        # and it must not appear in any merged row as audio
        for t in (1, 2):
            for row in self.track(t):
                self.assertNotEqual(row["from"], 941, row)

    def test_downtime_is_silent_not_missing(self):
        self.assertEqual(self.rep["silent"]["1"], [[200, 229]])
        self.assertEqual(self.rep["silent"]["2"], [[470, 500]])

    def test_at_most_one_entry_per_track_per_instant(self):
        merged = {t: self.track(t) for t in (1, 2)}
        for t in (1, 2):
            prev_to = 0
            for r in merged[t]:
                self.assertGreater(r["from"], prev_to)
                prev_to = r["to"]

    def test_final_join_is_bounded_after_narration_end(self):
        self.assertEqual(self.rep["final_at_us"],
                         (sc.AUDIBLE_END + sc.FINAL_GRACE) * 1000)
        self.assertGreater(self.rep["final_at_us"],
                           sc.AUDIBLE_END * 1000)
        self.assertLessEqual(sc.FINAL_GRACE, 90)


if __name__ == "__main__":
    unittest.main()
