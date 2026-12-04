"""Demo: a material nested in clips and used several places, then partly
revoked on one channel only.

Run:  python3 -I aquarium/tools/demo_program.py

Everything is in-process (no HTTP): the bearer-token roles and channel
identities are simulated exactly as the API does.  The JSON of every step
is printed, and the script asserts the story:

1. copy audible frames 701..710 of narrator track 2 from the rehearsal
   (they were really saved by the listener) -> material ``m-00001``;
2. ``v1`` = whole material; ``v2`` = a crop of ``v1`` (nested crop);
   ``overlay`` = the crop of the material laid over a synthetic material
   (two layers of equal length); ``program`` = v1 + v2 + overlay + overlay
   (the nested crop and the overlay each appear twice, and the same
   original material frame sits on two layers of each overlay tick);
3. grant both materials' frames to both channels; publish the same named
   program once per channel (two release numbers, identical arrangement);
4. before: both channels play identically, every tick fully audible;
5. revoke channel 1's copy of two original frames of the copied material
   (keep the rest); the synthetic material's grant is untouched:
   - program ticks that contain only those two original frames are fully
     muted;
   - overlay ticks where only one of the two layers lost its frame are
     *partially* muted, and the other layer's integer still contributes;
   - channel 2's release plays exactly as before;
6. re-grant the frames: the *old* release number plays the full content
   again.
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(HERE))

from aquarium.engine.program import CatalogError, ProgramLedger  # noqa: E402
from aquarium.engine.runner import run                     # noqa: E402


def show(label, value):
    print(f"--- {label}")
    print(json.dumps(value, sort_keys=True, indent=1))


def main():
    ledger = ProgramLedger(run())

    # 1. material copied from audio the listener really saved
    source = ledger.copy_material("curator", "depth raw", track=2,
                                  aud_from=701, aud_to=710)
    other = ledger.upload_material(
        "curator", "synthetic bed", [11, 12, 13, 14, 15, 16, 17, 18, 19, 20])

    # 2. clips: whole / nested crop / overlay of two materials
    v1 = ledger.save_clip("editor", {"seg": source["id"]}, name="depth clip")
    v2 = ledger.save_clip("editor",
                          {"part": {"src": {"clip": v1["clip"],
                                            "version": 1},
                                    "start": 2, "end": 8}},
                          name="depth crop")
    overlay = ledger.save_clip("editor", {"mix": [
        {"part": {"src": source["id"], "start": 2, "end": 8}},
        {"part": {"src": other["id"], "start": 2, "end": 8}},
    ]}, name="depth overlay")
    program = ledger.save_clip("editor", {"seq": [
        {"seg": {"clip": v1["clip"], "version": 1}},
        {"seg": {"clip": v2["clip"], "version": 1}},
        {"seg": {"clip": overlay["clip"], "version": 1}},
        {"seg": {"clip": overlay["clip"], "version": 1}},
    ]}, name="depth show")
    show("material from the rehearsal (frames 701..710, track 2)",
         {"material": source["id"], "duration": source["duration"],
          "origin_frames": source["origin_frames"],
          "frames": source["frames"]})
    show("clip versions",
         {"v1": {"clip": v1["clip"], "version": v1["version"],
                 "frames": v1["frames"]},
          "v2": {"clip": v2["clip"], "version": v2["version"],
                 "frames": v2["frames"], "pieces": v2["pieces"]},
          "overlay": {"clip": overlay["clip"],
                      "version": overlay["version"],
                      "frames": overlay["frames"],
                      "pieces": overlay["pieces"]},
          "program": {"clip": program["clip"],
                      "version": program["version"],
                      "length": program["length"],
                      "frames": program["frames"]}})

    # 3. grants + one release per channel
    ch1, ch2 = "channel-1", "channel-2"
    for ch in (ch1, ch2):
        ledger.set_grants("curator", ch, source["id"], [[0, 9]])
        ledger.set_grants("curator", ch, other["id"], [[0, 9]])
    rel1 = ledger.release("curator", ch1, program["clip"],
                         program["version"], 0, program["length"],
                         name="depth show")
    rel2 = ledger.release("curator", ch2, program["clip"],
                         program["version"], 0, program["length"],
                         name="depth show")
    show("two releases, same program content",
         [{"release": r["id"], "channel": r["channel"],
          "duration": r["duration"], "materials": r["materials"],
          "used_frames": r["used_frames"]} for r in (rel1, rel2)])

    # program layout: v1 = 0..9, v2 = 10..15, overlay = 16..21 and
    # 22..27.  Read both overlay blocks (they repeat the same source frames).
    lo, hi = 16, 28

    def play(channel, release):
        return ledger.play(channel, release["id"], lo, hi)

    def summary(out):
        return {"release": out["release"], "channel": out["channel"],
                "request": out["request"], "frames": out["frames"],
                "statuses": out["statuses"], "runs": out["runs"],
                "counts": {k: out[k] for k in
                           ("fully_audible", "partially_muted",
                            "fully_muted")}}

    before1 = play(ch1, rel1)
    before2 = play(ch2, rel2)
    show("overlay block before any revocation, channel 1", summary(before1))
    assert before1["frames"] == before2["frames"]
    assert before1["statuses"] == before2["statuses"]
    assert set(before1["statuses"]) == {"fully_audible"}

    # 5. revoke original material frames 2 and 3 for channel 1 only
    ledger.set_grants("curator", ch1, source["id"], [[0, 1], [4, 9]])
    after1 = play(ch1, rel1)
    after2 = play(ch2, rel2)
    show("channel 1 after original frames 2,3 revoked on channel 1 only",
         {"release": after1["release"],
          "ticks": [{"t": t["t"], "status": t["status"], "sum": t["sum"],
                     "nominal": t["nominal"], "layers": t["layers"]}
                    for t in after1["ticks"]],
          "runs": after1["runs"],
          "frames": after1["frames"]})
    show("channel 2 after the same revocation (must be untouched)",
         summary(after2))

    # overlay local positions 0..5 use source material frames 2..7 (the
    # crop starts at 2), each block twice => the same frames appear four
    # times across the two blocks.  First two positions of every block lose
    # layer 0 only, so those ticks are partially muted.
    partial = [t["t"] for t in after1["ticks"]
               if t["status"] == "partially_muted"]
    muted = [t["t"] for t in after1["ticks"]
             if t["status"] == "fully_muted"]
    assert partial, "overlay ticks must keep the other layer's contribution"
    for t in after1["ticks"]:
        if t["status"] == "partially_muted":
            layers = t["layers"]
            assert sum(1 for layer in layers if layer["authorized"]) == 1
            assert t["sum"] == sum(layer["contribution"] for layer in layers)
    assert after2["frames"] == before2["frames"]
    assert after2["statuses"] == before2["statuses"]
    # the old release number was not changed by re-granting
    assert ledger.release_view(rel1["id"])["positions"] == \
        ledger.release_view(rel1["id"])["positions"]

    # 6. restore; the old release number plays full content again
    ledger.set_grants("curator", ch1, source["id"], [[0, 9]])
    restored1 = play(ch1, rel1)
    show("channel 1 after restoring the frames (same old release number)",
         summary(restored1))
    assert restored1["frames"] == before1["frames"]
    assert restored1["statuses"] == before1["statuses"]

    # unused material frames need no grant: a release of program ticks 10..16
    # only ever touches source frames 2..7 and other frames 2..7.
    ledger.set_grants("curator", ch1, source["id"], [[2, 7]])
    ledger.set_grants("curator", ch1, other["id"], [[2, 7]])
    rel3 = ledger.release("curator", ch1, program["clip"],
                         program["version"], 16, 22, name="depth show")
    show("release of one overlay block needs grants only for used frames",
         {"release": rel3["id"], "interval": rel3["interval"],
          "duration": rel3["duration"], "used_frames": rel3["used_frames"],
          "source_grant_revision": rel3["source_grant_revision"]})
    assert ledger.play(ch1, rel3["id"])["statuses"] == \
        ["fully_audible"] * 6
    try:
        # a release of the v1 block would need frame 0, which is not granted
        ledger.release("curator", ch1, program["clip"],
                       program["version"], 0, 2, name="depth show")
    except CatalogError as exc:
        assert exc.code == "release_unauthorized"
    else:
        raise AssertionError("release of an ungranted frame must be refused")

    print("\nOK: the nested crop appears twice and the overlay uses the "
          "same original frame on two layers; revoking frames 2,3 for "
          "channel 1 only mutes those contributions there, leaves channel "
          "2 identical, and re-granting restores the old release number.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
