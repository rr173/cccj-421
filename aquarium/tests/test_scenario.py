"""Scenario-level invariants: the data itself must be consistent."""

import unittest

from aquarium.engine import scenario as sc


class ScenarioTests(unittest.TestCase):
    def test_no_host_frame_repeats_within_an_entry(self):
        self.assertEqual(sc.continuity_errors(), [])

    def test_each_entry_maps_onto_real_host_frames(self):
        for track, ledger in sc.LEDGER.items():
            for (eid, sidx, a0, host0, alo, ahi) in ledger:
                for aud in (alo, ahi):
                    h = host0 + (aud - a0)
                    self.assertTrue(0 <= h <= sc.host_limit(sidx),
                                    (eid, aud, h))
                self.assertLessEqual(host0, sc.host_limit(sidx))

    def test_entries_do_not_overlap_on_one_narrator(self):
        for track, ledger in sc.LEDGER.items():
            spans = sorted((alo, ahi) for (*_, alo, ahi) in ledger)
            for (_, prev_hi), (lo, _) in zip(spans, spans[1:]):
                self.assertLess(prev_hi, lo, (track, spans))

    def test_planned_early_start_presses_before_sounding(self):
        for p in sc.PRESSES:
            if p["sounded"]:
                self.assertLess(p["press"], p["start"])
                self.assertLess(p["announce"], p["press"])
            else:
                # never sounded: no ledger entry may start there
                for ledger in sc.LEDGER.values():
                    for (eid, sidx, a0, host0, alo, ahi) in ledger:
                        self.assertNotEqual(a0, p["start"], (p, eid))

    def test_save_and_loss_windows_are_inside_real_audio(self):
        for lo, hi in (sc.CLEARED_AUDIO, sc.STOPPED_SAVING):
            for t in (1, 2):
                self.assertIsNotNone(sc.played(t, lo), (t, lo))
                self.assertIsNotNone(sc.played(t, hi), (t, hi))

    def test_link_loss_frames_were_really_played(self):
        for track, (lo, hi) in sc.LINK_LOSS.items():
            for a in (lo, hi):
                self.assertIsNotNone(sc.played(track, a), (track, a))

    def test_narration_end_is_after_all_audio(self):
        max_audio = max(hi for ledger in sc.LEDGER.values()
                        for (*_, alo, hi) in ledger)
        self.assertGreaterEqual(sc.AUDIBLE_END, max_audio)

    def test_narrators_sound_simultaneously_somewhere(self):
        overlap = []
        for a in range(1, sc.AUDIBLE_END + 1):
            if sc.played(1, a) and sc.played(2, a):
                overlap.append(a)
        self.assertTrue(overlap, "scenario must exercise dual-track instants")


if __name__ == "__main__":
    unittest.main()
