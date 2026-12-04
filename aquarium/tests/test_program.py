"""Unit tests for materials, clips, releases, grants and playback."""

import json
import os
import tempfile
import unittest

from aquarium.engine import scenario as sc
from aquarium.engine.program import (CatalogError, ProgramLedger,
                                     STATUS_AUDIBLE, STATUS_MUTED,
                                     STATUS_PARTIAL)
from aquarium.engine.runner import run


def fresh(path=None):
    return ProgramLedger(run(), path=path)


class MaterialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ledger = fresh()

    def test_narration_copy_uses_frames_the_listener_really_saved(self):
        m = self.ledger.copy_material("curator", "depth", track=2,
                                      aud_from=701, aud_to=710)
        merged = self.ledger.run.listener.merged(2)
        self.assertEqual(m["origin_frames"], list(range(701, 711)))
        for i, aud in enumerate(m["origin_frames"]):
            self.assertEqual(m["frames"][i], int(merged[aud].body, 16))
        self.assertEqual(m["duration"], 10)

    def test_copy_refuses_a_range_with_any_unsaved_frame(self):
        refused = [(400, 405),   # beta link loss: played, never received
                   (890, 895),   # listener restart: in flight, never stored
                   (720, 725),   # audio cleared afterwards
                   (740, 745)]   # receiver stopped saving
        for lo, hi in refused:
            track = 2
            with self.assertRaises(CatalogError) as cm:
                self.ledger.copy_material("curator", "bad", track=track,
                                          aud_from=lo, aud_to=hi)
            self.assertEqual(cm.exception.code, "narr_missing_frames")
            self.assertIn(lo, [a for a, b in cm.exception.detail["missing"]])
        # nothing was registered by the refusals
        self.assertFalse([m for m in self.ledger.materials()["materials"]
                          if m["name"] == "bad"])

    def test_copy_reports_every_unusable_instant_with_its_reason(self):
        with self.assertRaises(CatalogError) as cm:
            self.ledger.copy_material("curator", "bad", track=2,
                                      aud_from=397, aud_to=760)
        detail = cm.exception.detail
        self.assertEqual(detail["reasons"], sorted(
            {"not_received", "audio_cleared", "saving_stopped"}))

    def test_material_is_immutable_after_registration(self):
        m = self.ledger.copy_material("curator", "keep", track=2,
                                      aud_from=701, aud_to=705)
        before = json.dumps(self.ledger.material_view(m["id"]),
                            sort_keys=True)
        self.ledger.save_clip("editor", {"seg": m["id"]}, name="x")
        self.ledger.set_grants("curator", "channel-1", m["id"], [[0, 1]])
        after = json.dumps(self.ledger.material_view(m["id"]), sort_keys=True)
        self.assertEqual(before, after)

    def test_upload_requires_integer_frames(self):
        for frames in ([], [1, "2"], [1, 2.5], [True]):
            with self.assertRaises(CatalogError):
                self.ledger.upload_material("curator", "u", frames)

    def test_channel_bound_copy_uses_the_channel_track(self):
        m = self.ledger.copy_material("curator", "by channel",
                                      channel="channel-2",
                                      aud_from=701, aud_to=702)
        self.assertEqual(m["source"]["track"], 2)
        with self.assertRaises(CatalogError):
            self.ledger.copy_material("curator", "mismatch",
                                      channel="channel-1", track=2,
                                      aud_from=701, aud_to=702)


class ClipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ledger = fresh()
        cls.src = cls.ledger.copy_material("curator", "src", track=2,
                                           aud_from=701, aud_to=710)

    def test_clip_versions_are_independent_and_crop_nested_clips(self):
        v1 = self.ledger.save_clip("editor", {"seg": self.src["id"]},
                                   name="v")
        v2 = self.ledger.save_clip(
            "editor", {"part": {"src": {"clip": v1["clip"],
                                        "version": 1},
                                "start": 2, "end": 8}},
            clip=v1["clip"])                     # new version of same clip
        self.assertEqual(v1["version"], 1)
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v1["frames"], self.src["frames"])
        self.assertEqual(v2["frames"], self.src["frames"][2:8])
        self.assertEqual(v2["pieces"][0], [[self.src["id"], 2]])
        # version 1 is untouched
        again = self.ledger.clip_view(v1["clip"], 1)
        self.assertEqual(again["frames"], self.src["frames"])

    def test_concat_repeats_the_same_selection(self):
        v = self.ledger.save_clip(
            "editor", {"seq": [{"seg": self.src["id"]},
                                {"seg": self.src["id"]}]},
            name="twice")
        self.assertEqual(v["length"], 20)
        self.assertEqual(v["frames"], self.src["frames"] * 2)
        # the same material frames are used at positions 0 and 10
        self.assertEqual(v["pieces"][0], [[self.src["id"], 0]])
        self.assertEqual(v["pieces"][10], [[self.src["id"], 0]])

    def test_overlay_sums_integer_frames_and_keeps_layers(self):
        a = self.ledger.upload_material("curator", "a", [1, 2, 3])
        b = self.ledger.upload_material("curator", "b", [10, 20, 30])
        mix = self.ledger.save_clip("editor", {"mix": [
            {"seg": a["id"]}, {"part": {"src": b["id"], "start": 0, "end": 3}}
        ]}, name="mix")
        self.assertEqual(mix["frames"], [11, 22, 33])
        self.assertIn([[a["id"], 0], [b["id"], 0]], mix["pieces"])
        with self.assertRaises(CatalogError) as cm:
            self.ledger.save_clip("editor", {"mix": [
                {"seg": a["id"]},
                {"part": {"src": b["id"], "start": 0, "end": 2}}]},
                name="bad")
        self.assertEqual(cm.exception.code, "mix_unequal_lengths")

    def test_tile_repeats_a_crop(self):
        v = self.ledger.save_clip(
            "editor", {"tile": {"src": self.src["id"], "start": 0,
                                "end": 2, "count": 3}}, name="tile")
        self.assertEqual(v["frames"], self.src["frames"][0:2] * 3)
        self.assertEqual(v["pieces"][2], [[self.src["id"], 0]])

    def test_roles_are_split(self):
        with self.assertRaises(CatalogError) as cm:
            self.ledger.save_clip("curator", {"seg": self.src["id"]},
                                  name="no")
        self.assertEqual(cm.exception.status, 403)
        with self.assertRaises(CatalogError) as cm:
            self.ledger.upload_material("editor", "no", [1])
        self.assertEqual(cm.exception.code, "forbidden_role")


class GrantAndReleaseTests(unittest.TestCase):
    def setUp(self):
        self.ledger = fresh()
        self.a = self.ledger.upload_material("curator", "a", [5, -5, 5, -5])
        self.b = self.ledger.upload_material("curator", "b", [-5, 5, -5, 5])
        self.mix = self.ledger.save_clip("editor", {"mix": [
            {"seg": self.a["id"]}, {"seg": self.b["id"]}]}, name="mix")

    def test_release_needs_every_used_frame_granted(self):
        self.ledger.set_grants("curator", "channel-1", self.a["id"],
                               [[0, 3]])
        with self.assertRaises(CatalogError) as cm:
            self.ledger.release("curator", "channel-1", self.mix["clip"],
                                self.mix["version"], 0, 4)
        self.assertEqual(cm.exception.code, "release_unauthorized")
        self.assertIn(self.b["id"], cm.exception.detail["materials"])
        self.assertEqual(cm.exception.detail["materials"][self.b["id"]]
                         ["frames"], [[0, 3]])

    def test_unused_frames_need_no_grant(self):
        self.ledger.set_grants("curator", "channel-1", self.a["id"], [[2, 3]])
        self.ledger.set_grants("curator", "channel-1", self.b["id"], [[2, 3]])
        rel = self.ledger.release("curator", "channel-1", self.mix["clip"],
                                  self.mix["version"], 2, 4)
        self.assertEqual(rel["interval"], [2, 4])
        self.assertEqual(rel["duration"], 2)
        self.assertEqual(rel["used_frames"], 4)
        self.assertEqual(self.ledger.play("channel-1", rel["id"])["statuses"],
                         [STATUS_AUDIBLE, STATUS_AUDIBLE])

    def test_release_snapshot_fixes_positions_and_survives_re_release(self):
        for mid in (self.a["id"], self.b["id"]):
            self.ledger.set_grants("curator", "channel-1", mid, [[0, 3]])
        rel = self.ledger.release("curator", "channel-1", self.mix["clip"],
                                  self.mix["version"], 0, 4,
                                  name="same name")
        frozen = json.dumps(self.ledger.release_view(rel["id"]),
                            sort_keys=True)
        # edit the clip further and release again under the same name
        self.ledger.save_clip("editor", {"seq": [{"seg": self.a["id"]},
            {"seg": self.b["id"]}]}, clip=self.mix["clip"], name="same name")
        second = self.ledger.release("curator", "channel-1",
                                     self.mix["clip"], 2, 0, 4,
                                     name="same name")
        self.assertNotEqual(rel["id"], second["id"])
        self.assertEqual(frozen,
                         json.dumps(self.ledger.release_view(rel["id"]),
                                    sort_keys=True))
        # revoking grants does not alter the stored arrangement either
        self.ledger.set_grants("curator", "channel-1", self.a["id"], [])
        self.assertEqual(frozen,
                         json.dumps(self.ledger.release_view(rel["id"]),
                                    sort_keys=True))

    def test_grant_update_is_replacement_not_accumulation(self):
        self.ledger.set_grants("curator", "channel-1", self.a["id"],
                               [[0, 1], [3, 3]])
        self.ledger.set_grants("curator", "channel-1", self.a["id"], [[0, 3]])
        view = self.ledger.grant_view("channel-1", self.a["id"])
        self.assertEqual(view["ranges"], [[0, 3]])
        self.assertEqual(self.ledger.grants()["grants"][0]["ranges"],
                         [[0, 3]])
        # explicit empty list revokes everything for that pair
        self.ledger.set_grants("curator", "channel-1", self.a["id"], [])
        self.assertEqual(self.ledger.grant_view("channel-1", self.a["id"])
                         ["ranges"], [])

    def test_play_marks_authorization_even_when_the_sum_is_zero(self):
        # every sum is 0 (5 + -5) while both layers are granted; muting one
        # layer leaves -5/+5, and the status must follow authorization.
        for mid in (self.a["id"], self.b["id"]):
            self.ledger.set_grants("curator", "channel-1", mid, [[0, 3]])
        rel = self.ledger.release("curator", "channel-1", self.mix["clip"],
                                  self.mix["version"], 0, 4)
        full = self.ledger.play("channel-1", rel["id"])
        self.assertEqual(full["frames"], [0, 0, 0, 0])
        self.assertEqual(full["statuses"], [STATUS_AUDIBLE] * 4)
        self.ledger.set_grants("curator", "channel-1", self.a["id"], [])
        muted = self.ledger.play("channel-1", rel["id"])
        self.assertEqual(muted["frames"], [-5, 5, -5, 5])
        self.assertEqual(muted["statuses"], [STATUS_PARTIAL] * 4)
        self.assertEqual(muted["runs"][STATUS_PARTIAL], [[0, 3]])
        self.ledger.set_grants("curator", "channel-1", self.b["id"], [])
        silent = self.ledger.play("channel-1", rel["id"])
        self.assertEqual(silent["frames"], [0, 0, 0, 0])
        self.assertEqual(silent["statuses"], [STATUS_MUTED] * 4)

    def test_partial_mute_keeps_the_other_layers_contribution(self):
        a = self.ledger.upload_material("curator", "x", [100, 100])
        b = self.ledger.upload_material("curator", "y", [7, 8])
        v = self.ledger.save_clip("editor", {"mix": [
            {"seg": a["id"]}, {"seg": b["id"]}]}, name="xy")
        for mid in (a["id"], b["id"]):
            self.ledger.set_grants("curator", "channel-1", mid, [[0, 1]])
        rel = self.ledger.release("curator", "channel-1", v["clip"],
                                  v["version"], 0, 2)
        self.ledger.set_grants("curator", "channel-1", a["id"], [])
        out = self.ledger.play("channel-1", rel["id"])
        self.assertEqual(out["frames"], [7, 8])
        self.assertEqual(out["statuses"], [STATUS_PARTIAL, STATUS_PARTIAL])
        self.assertEqual(out["runs"][STATUS_PARTIAL], [[0, 1]])
        self.assertEqual(out["ticks"][0]["nominal"], 107)

    def test_play_interval_is_relative_to_the_release(self):
        for mid in (self.a["id"], self.b["id"]):
            self.ledger.set_grants("curator", "channel-1", mid, [[0, 3]])
        rel = self.ledger.release("curator", "channel-1", self.mix["clip"],
                                  self.mix["version"], 1, 3)
        out = self.ledger.play("channel-1", rel["id"], 1, 2)
        self.assertEqual(out["duration"], 1)
        self.assertEqual(out["ticks"][0]["t"], 2)
        with self.assertRaises(CatalogError):
            self.ledger.play("channel-1", rel["id"], 0, 3)

    def test_channels_are_isolated_and_identities_checked(self):
        for ch in ("channel-1", "channel-2"):
            for mid in (self.a["id"], self.b["id"]):
                self.ledger.set_grants("curator", ch, mid, [[0, 3]])
        r1 = self.ledger.release("curator", "channel-1", self.mix["clip"],
                                 self.mix["version"], 0, 4)
        r2 = self.ledger.release("curator", "channel-2", self.mix["clip"],
                                 self.mix["version"], 0, 4)
        self.ledger.set_grants("curator", "channel-1", self.a["id"], [])
        out1 = self.ledger.play("channel-1", r1["id"])
        out2 = self.ledger.play("channel-2", r2["id"])
        self.assertEqual(out1["statuses"], [STATUS_PARTIAL] * 4)
        self.assertEqual(out1["frames"], [-5, 5, -5, 5])   # layer b only
        self.assertEqual(out2["statuses"], [STATUS_AUDIBLE] * 4)
        with self.assertRaises(CatalogError) as cm:
            self.ledger.play("channel-1", r2["id"])
        self.assertEqual(cm.exception.code, "not_your_release")
        self.assertEqual(cm.exception.status, 403)

    def test_one_snapshot_for_the_whole_transaction(self):
        for ch in ("channel-1", "channel-2"):
            for mid in (self.a["id"], self.b["id"]):
                self.ledger.set_grants("curator", ch, mid, [[0, 3]])
        revision = self.ledger.data["grant_rev"]
        rel = self.ledger.release("curator", "channel-1", self.mix["clip"],
                                  self.mix["version"], 0, 4)
        self.assertEqual(rel["source_grant_revision"], revision)
        out = self.ledger.play("channel-1", rel["id"])
        self.assertEqual(out["grant_revision"], revision)
        # the snapshot taken by the read is detached from later updates
        snap = self.ledger._snapshot()
        self.ledger.set_grants("curator", "channel-1", self.a["id"], [])
        self.assertTrue(snap.allowed("channel-1", self.a["id"], 0))
        self.assertFalse(self.ledger._snapshot().allowed(
            "channel-1", self.a["id"], 0))
        self.assertEqual(snap.revision, revision)


class PersistenceTests(unittest.TestCase):
    def test_restart_keeps_clips_releases_and_grants(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "programs.json")
            first = fresh(path)
            m = first.copy_material("curator", "src", track=2,
                                    aud_from=701, aud_to=710)
            v = first.save_clip("editor", {"part": {
                "src": m["id"], "start": 2, "end": 8}}, name="crop")
            first.set_grants("curator", "channel-1", m["id"], [[2, 7]])
            rel = first.release("curator", "channel-1", v["clip"],
                                v["version"], 0, 6)
            before = first.play("channel-1", rel["id"])

            second = fresh(path)
            self.assertEqual(second.clip_view(v["clip"])["frames"],
                             v["frames"])
            self.assertEqual(second.material_view(m["id"]), m)
            after = second.play("channel-1", rel["id"])
            self.assertEqual(after["frames"], before["frames"])
            self.assertEqual(after["statuses"], before["statuses"])
            self.assertEqual(second.data["material_seq"],
                             first.data["material_seq"])
            self.assertEqual(second.data["release_seq"],
                             first.data["release_seq"])
            # a new registration continues the numbering
            new = second.upload_material("curator", "n", [9])
            self.assertNotEqual(new["id"], m["id"])


if __name__ == "__main__":
    unittest.main()
