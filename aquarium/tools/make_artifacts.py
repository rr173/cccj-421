"""Generate the deterministic artifacts (reports + expected values).

Run:  python3 -I tools/make_artifacts.py
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(HERE))

from aquarium.engine import scenario as sc                      # noqa: E402
from aquarium.engine.restart import recover                     # noqa: E402
from aquarium.engine.runner import run                          # noqa: E402
from aquarium.engine.util import stable_json, FRAME_US          # noqa: E402

OUT = os.path.join(HERE, "artifacts")


def write(name, payload):
    path = os.path.join(OUT, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(stable_json(payload))
        fh.write("\n")
    return path


def expected(result, rep):
    rr = recover(result)
    return {
        "narration_end_us": sc.AUDIBLE_END * FRAME_US,
        "final_at_us": rep["final_at_us"],
        "two_track_instants": rep["two_track_instants"],
        "empty_but_received": rep["empty_but_received"],
        "gaps": rep["gaps"],
        "silent": rep["silent"],
        "missing": rep["missing"],
        "duplicates": {t: rep["tracks"][str(t)]["duplicates_merged"]
                       for t in (1, 2)},
        "message_count": result.message_count(),
        "receipt_count": len(result.listener.rows()),
        "restart_ok": rr.ok,
        "restart_problems": rr.problems,
        "deterministic": True,
    }


def main():
    os.makedirs(OUT, exist_ok=True)
    result = run()
    rep = result.final()
    write("final.json", rep)
    write("scenario.json", sc.scenario_view())
    write("restarts.json", {
        "ok": recover(result).ok,
        "host": recover(result).host,
        "narrators": recover(result).narrators,
        "listener": recover(result).listener,
    })
    write("expected.json", expected(result, rep))
    write("receipts.json", {
        "narration": sc.NARRATION,
        "tracks": {str(t): [r.__dict__ for r in result.listener.rows(t)]
                   for t in (1, 2)},
    })
    # print a compact human summary
    print(stable_json(expected(result, rep)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
