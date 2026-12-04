"""Streaming behaviour: cuts do not wait for the listener; joins are early."""

import unittest

from aquarium.engine.runner import run, streaming
from aquarium.engine import scenario as sc
from aquarium.engine.util import FRAME_US


class StreamingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.full = run()

    def test_cut_is_announced_before_it_sounds(self):
        cut = sc.CUT
        self.assertLess(cut["announce"], cut["start"])
        self.assertLessEqual(cut["press"], cut["start"] - 1)
        self.assertIsNotNone(sc.played(1, 701))
        self.assertEqual(sc.played(1, 701)[0], 3)
        self.assertEqual(sc.played(2, 701)[0], 4)

    def test_new_segment_receipts_join_immediately(self):
        result = run(until_us=720 * FRAME_US)
        rows = result.final()["tracks"]["2"]["merged"]
        seg4 = [r for r in rows if r["seg"] == 4]
        self.assertTrue(seg4, "segment 4 receipts must stream in")
        self.assertLessEqual(seg4[0]["from"] + sc.LATENCY, 720)

    def test_old_segment_history_stays_after_cut(self):
        result = run(until_us=800 * FRAME_US)
        rows = result.final()["tracks"]["1"]["merged"]
        seg3 = [r for r in rows if r["seg"] == 3]
        self.assertTrue(seg3, "old-segment frames already heard stay history")
        self.assertGreaterEqual(seg3[0]["from"], 571)

    def test_streaming_rows_exclude_unarrived_future_frames(self):
        result = run(until_us=520 * FRAME_US)
        rows = result.final()["tracks"]["2"]["merged"]
        self.assertTrue([r for r in rows if r["to"] <= 520])
        self.assertFalse([r for r in rows if r["from"] > 540],
                         "future rows may not be claimed as received")

    def test_final_join_is_bounded_and_not_blocked_by_organization(self):
        rep = self.full.final()
        bound = (sc.AUDIBLE_END + sc.FINAL_GRACE) * FRAME_US
        self.assertEqual(rep["final_at_us"], bound)
        self.assertLessEqual(rep["final_at_us"] - sc.AUDIBLE_END * FRAME_US,
                             sc.FINAL_GRACE * FRAME_US)

    def test_streaming_rows_never_look_ahead(self):
        for now in (701, 720, 800, 941):
            rep, _ = streaming(now * FRAME_US)
            for t in (1, 2):
                for row in rep["tracks"][str(t)]["merged"]:
                    if row["state"] in ("audio_cleared", "saving_stopped",
                                        "content"):
                        self.assertLessEqual(row["to"], now + sc.LATENCY)


if __name__ == "__main__":
    unittest.main()
