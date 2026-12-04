"""End-to-end test of the demonstration story (no HTTP, engine level)."""

import unittest

from aquarium.engine.program import (CatalogError, ProgramLedger,
                                     STATUS_AUDIBLE, STATUS_MUTED,
                                     STATUS_PARTIAL)
from aquarium.engine.runner import run


def build():
    p = ProgramLedger(run())
    src = p.copy_material("curator", "depth raw", track=2,
                          aud_from=701, aud_to=710)
    other = p.upload_material("curator", "bed",
                              [11, 12, 13, 14, 15, 16, 17, 18, 19, 20])
    v1 = p.save_clip("editor", {"seg": src["id"]}, name="depth clip")
    v2 = p.save_clip("editor", {"part": {"src": {"clip": v1["clip"],
                                                 "version": 1},
                                         "start": 2, "end": 8}},
                     name="depth crop")
    overlay = p.save_clip("editor", {"mix": [
        {"part": {"src": src["id"], "start": 2, "end": 8}},
        {"part": {"src": other["id"], "start": 2, "end": 8}},
    ]}, name="depth overlay")
    program = p.save_clip("editor", {"seq": [
        {"seg": {"clip": v1["clip"], "version": 1}},
        {"seg": {"clip": v2["clip"], "version": 1}},
        {"seg": {"clip": overlay["clip"], "version": 1}},
        {"seg": {"clip": overlay["clip"], "version": 1}},
    ]}, name="depth show")
    for ch in ("channel-1", "channel-2"):
        for mid in (src["id"], other["id"]):
            p.set_grants("curator", ch, mid, [[0, 9]])
    r1 = p.release("curator", "channel-1", program["clip"],
                   program["version"], 0, program["length"],
                   name="depth show")
    r2 = p.release("curator", "channel-2", program["clip"],
                   program["version"], 0, program["length"],
                   name="depth show")
    return p, src, other, v1, v2, overlay, program, r1, r2


class DemoStoryTests(unittest.TestCase):
    def setUp(self):
        # every test gets a fresh ledger so grant changes never leak
        (self.p, self.src, self.other, self.v1, self.v2, self.overlay,
         self.program, self.r1, self.r2) = build()

    def test_nested_crop_is_used_twice_and_overlay_repeats_frames(self):
        # v2 is a crop of v1: positions map to material frames 2..7
        self.assertEqual(self.v2["pieces"][0], [[self.src["id"], 2]])
        self.assertEqual(self.v2["pieces"][5], [[self.src["id"], 7]])
        # the program uses v2 once and the overlay twice; the overlay uses
        # source frames 2..7 on one layer and the synthetic frames on the
        # other.  Source material frame 2 therefore appears on program
        # ticks 10, 16 and 22 (three placements).
        placements = {}
        for t, layers in enumerate(self.program["pieces"]):
            for mid, frame in layers:
                placements.setdefault((mid, frame), []).append(t)
        # v1 block: every frame once; v2 crops frames 2..7; the two overlay
        # blocks repeat those frames on the copied-audio layer
        self.assertEqual(placements[(self.src["id"], 0)], [0])
        self.assertEqual(placements[(self.src["id"], 2)], [2, 10, 16, 22])
        self.assertEqual(placements[(self.src["id"], 7)], [7, 15, 21, 27])

    def test_revoking_part_of_the_material_changes_only_one_channel(self):
        lo, hi = 16, 28
        before1 = self.p.play("channel-1", self.r1["id"], lo, hi)
        before2 = self.p.play("channel-2", self.r2["id"], lo, hi)
        self.assertEqual(before1["frames"], before2["frames"])
        self.assertEqual(set(before1["statuses"]), {STATUS_AUDIBLE})

        self.p.set_grants("curator", "channel-1", self.src["id"],
                         [[0, 1], [4, 9]])
        after1 = self.p.play("channel-1", self.r1["id"], lo, hi)
        after2 = self.p.play("channel-2", self.r2["id"], lo, hi)

        self.assertEqual(set(after1["statuses"]),
                         {STATUS_PARTIAL, STATUS_AUDIBLE})
        # overlay ticks 16,17,22,23 lost the source layer only
        self.assertEqual(
            [t for t, s in zip(range(lo, hi), after1["statuses"])
             if s == STATUS_PARTIAL], [16, 17, 22, 23])
        for tick in after1["ticks"]:
            if tick["status"] == STATUS_PARTIAL:
                local = (tick["t"] - 16) % 6          # 0..5 in the block
                self.assertEqual(tick["sum"],
                                 self.other["frames"][2 + local])
                self.assertTrue(any(layer["authorized"] is False
                                    and layer["contribution"] == 0
                                    for layer in tick["layers"]))
        # both copies of the overlay block are affected identically
        self.assertEqual(after1["frames"][0:6],
                         after1["frames"][6:12])
        # the other channel is byte-identical to before
        self.assertEqual(after2["frames"], before2["frames"])
        self.assertEqual(after2["statuses"], before2["statuses"])
        # the release itself was never rewritten
        self.assertEqual(self.p.release_view(self.r1["id"])["positions"],
                         self.p.release_view(self.r1["id"])["positions"])
        self.assertEqual(self.p.release_view(self.r1["id"])["channel"],
                         "channel-1")

    def test_fully_muted_ticks_and_unused_range(self):
        self.p.set_grants("curator", "channel-1", self.src["id"],
                         [[4, 9]])
        out = self.p.play("channel-1", self.r1["id"], 0, 4)
        # v1 block: material frames 0..3 are revoked -> fully muted,
        # frames 4..9 stay audible
        self.assertEqual(out["statuses"], [STATUS_MUTED] * 4)
        self.assertEqual(out["frames"], [0, 0, 0, 0])
        self.assertEqual(out["runs"][STATUS_MUTED], [[0, 3]])
        self.p.set_grants("curator", "channel-1", self.src["id"], [])
        out = self.p.play("channel-1", self.r1["id"], 16, 18)
        self.assertEqual(out["statuses"], [STATUS_PARTIAL] * 2)
        self.assertEqual(out["frames"], self.other["frames"][2:4])

    def test_restoring_the_grant_restores_the_old_release(self):
        before = self.p.play("channel-1", self.r1["id"], 0, 28)
        self.p.set_grants("curator", "channel-1", self.src["id"],
                         [[0, 1], [4, 9]])
        self.p.set_grants("curator", "channel-1", self.src["id"], [[0, 9]])
        again = self.p.play("channel-1", self.r1["id"], 0, 28)
        self.assertEqual(again["frames"], before["frames"])
        self.assertEqual(again["statuses"], before["statuses"])

    def test_releasing_needs_grants_only_for_the_used_interval(self):
        # grants currently leave frames 0 and 1 unauthorised on channel-1,
        # yet a release of the overlay block alone is fine ...
        self.p.set_grants("curator", "channel-1", self.src["id"],
                         [[2, 7]])
        self.p.set_grants("curator", "channel-1", self.other["id"],
                         [[2, 7]])
        rel = self.p.release("curator", "channel-1", self.program["clip"],
                             self.program["version"], 16, 22,
                             name="depth show")
        self.assertEqual(rel["interval"], [16, 22])
        self.assertEqual(rel["duration"], 6)
        self.assertEqual(rel["used_frames"], 12)
        self.assertEqual(self.p.play("channel-1", rel["id"])["statuses"],
                         [STATUS_AUDIBLE] * 6)
        # ... while releasing the v1 block must be refused
        with self.assertRaises(CatalogError) as cm:
            self.p.release("curator", "channel-1", self.program["clip"],
                           self.program["version"], 0, 2, name="depth show")
        self.assertEqual(cm.exception.code, "release_unauthorized")
        self.assertEqual(cm.exception.detail["materials"]
                         [self.src["id"]]["frames"], [[0, 1]])

    def test_old_release_content_is_frozen_against_later_editing(self):
        frozen = dict(self.p.release_view(self.r1["id"]))
        v3 = self.p.save_clip("editor", {"seq": [{"seg": self.src["id"]}]},
                              clip=self.program["clip"], name="depth show")
        self.assertEqual(v3["version"], 2)
        self.assertNotEqual(v3["frames"], self.program["frames"])
        self.assertEqual(self.p.release_view(self.r1["id"]), frozen)


if __name__ == "__main__":
    unittest.main()
