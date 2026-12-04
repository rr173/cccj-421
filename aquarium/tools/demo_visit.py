"""Demo: a school group checks in, a session closes, the day is re-planned.

Run:  python3 -I aquarium/tools/demo_visit.py

Everything is in-process (no HTTP): the staff role is simulated exactly as
the API does.  Every step prints its JSON and the script asserts the
story:

1. the staff registers the day's sessions and walking minutes, then three
   groups apply and receive complete itineraries;
2. group G0001 checks in at its first stop (minute 540 is settled);
3. the kelp 600 session closes temporarily -- the re-plan keeps G0001's
   checked-in fact and gives the in-house group a complete continuation
   ahead of every group that has not arrived yet; the not-yet-arrived
   G0002 loses its itinerary and is waitlisted;
4. the closure is lifted before the session opens -- everyone is
   scheduled again;
5. minute 600 is settled: G0001 checks in at kelp, G0003 never arrives
   and is marked absent, ending its day and releasing its later seats;
6. the same check-in request is re-submitted and returns the original
   receipt; reusing the request number with a different list is refused.
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(HERE))

from aquarium.engine.program import CatalogError          # noqa: E402
from aquarium.engine.visit import VisitLedger             # noqa: E402


def show(label, value):
    print(f"--- {label}")
    print(json.dumps(value, sort_keys=True, indent=1))


def plan_of(ledger, gid):
    return [s["session"] for s in ledger.group_view(gid)["plan"]]


def main():
    ledger = VisitLedger()

    # 1. the day's sessions and walking minutes, then three applications
    show("sessions", ledger.register_sessions([
        {"exhibit": "reef", "open": 540, "close": 580, "capacity": 30},
        {"exhibit": "reef", "open": 600, "close": 640, "capacity": 30},
        {"exhibit": "kelp", "open": 600, "close": 640, "capacity": 20},
        {"exhibit": "kelp", "open": 660, "close": 700, "capacity": 20},
        {"exhibit": "otters", "open": 620, "close": 660, "capacity": 25},
        {"exhibit": "otters", "open": 680, "close": 720, "capacity": 25},
        {"exhibit": "otters", "open": 720, "close": 760, "capacity": 30},
    ]))
    show("walks", ledger.register_walks([
        {"from": "reef", "to": "kelp", "minutes": 10},
        {"from": "kelp", "to": "otters", "minutes": 10},
        {"from": "reef", "to": "otters", "minutes": 15},
    ]))
    show("G0001 applies", ledger.apply_group(
        10, ["reef", "kelp", "otters"], 540, 780))
    show("G0002 applies", ledger.apply_group(12, ["kelp", "otters"],
                                             600, 780))
    show("G0003 applies", ledger.apply_group(
        8, ["reef", "kelp", "otters"], 600, 780))
    assert plan_of(ledger, "G0001") == [1, 3, 6]
    assert plan_of(ledger, "G0002") == [4, 7]
    assert plan_of(ledger, "G0003") == [2, 4, 7]

    # 2. minute 540 is settled: G0001 really shows up at the reef
    show("settle minute 540", ledger.settle(
        "ck-540", 540, {"1": ["G0001"]})[0])
    assert ledger.group_view("G0001")["visited"][0]["session"] == 1

    # 3. the kelp 600 session closes: in-house first, newcomers wait
    show("close session 3", ledger.set_session_closed(3, True))
    g1 = ledger.group_view("G0001")
    show("G0001 (in-house) after the closure", g1)
    show("G0002 (not arrived) after the closure",
         ledger.group_view("G0002"))
    assert g1["status"] == "scheduled"
    assert plan_of(ledger, "G0001") == [4, 7]
    assert ledger.group_view("G0002")["status"] == "waitlisted"
    assert plan_of(ledger, "G0003") == [2, 4, 7]
    for s in ledger.sessions_view()["sessions"]:
        assert s["remaining"] >= 0, "a seat was promised twice"

    # 4. the closure is lifted before the session opens
    show("restore session 3", ledger.set_session_closed(3, False))
    assert plan_of(ledger, "G0001") == [3, 6]
    assert plan_of(ledger, "G0002") == [4, 7]

    # 5. minute 600: G0001 checks in at kelp, G0003 never arrives
    show("settle minute 600", ledger.settle(
        "ck-600", 600, {"2": [], "3": ["G0001"]})[0])
    g3 = ledger.group_view("G0003")
    show("G0003 ended as absent", g3)
    assert g3["status"] == "ended" and g3["end_reason"] == "absent"
    g1 = ledger.group_view("G0001")
    assert [s["session"] for s in g1["visited"]] == [1, 3]
    assert plan_of(ledger, "G0001") == [6]

    # 6. the check-in request is idempotent
    replay, created = ledger.settle("ck-600", 600,
                                    {"2": [], "3": ["G0001"]})
    assert not created
    show("replayed receipt for ck-600", replay)
    try:
        ledger.settle("ck-600", 600, {"2": [], "3": []})
        raise AssertionError("conflicting reuse was accepted")
    except CatalogError as exc:
        assert exc.code == "duplicate_request"
        show("reusing ck-600 with another list is refused",
             {"error": exc.code, "detail": exc.detail})

    show("day summary", ledger.day_view())
    print("demo_visit: all assertions passed")


if __name__ == "__main__":
    main()
