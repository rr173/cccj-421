"""Engine tests for the group-visit ledger (reservations + check-in)."""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))

from aquarium.engine.program import CatalogError      # noqa: E402
from aquarium.engine.visit import (                   # noqa: E402
    END_ABSENT, END_CANCELLED, END_COMPLETED, SCHEDULED, WAITLISTED,
    VisitLedger)


def story_ledger():
    """The demo day: three exhibits, seven sessions, three groups."""
    led = VisitLedger()
    led.register_sessions([
        {"exhibit": "reef", "open": 540, "close": 580, "capacity": 30},
        {"exhibit": "reef", "open": 600, "close": 640, "capacity": 30},
        {"exhibit": "kelp", "open": 600, "close": 640, "capacity": 20},
        {"exhibit": "kelp", "open": 660, "close": 700, "capacity": 20},
        {"exhibit": "otters", "open": 620, "close": 660, "capacity": 25},
        {"exhibit": "otters", "open": 680, "close": 720, "capacity": 25},
        {"exhibit": "otters", "open": 720, "close": 760, "capacity": 30},
    ])
    led.register_walks([
        {"from": "reef", "to": "kelp", "minutes": 10},
        {"from": "kelp", "to": "otters", "minutes": 10},
        {"from": "reef", "to": "otters", "minutes": 15},
        {"from": "kelp", "to": "reef", "minutes": 10},
        {"from": "otters", "to": "kelp", "minutes": 10},
        {"from": "otters", "to": "reef", "minutes": 15},
    ])
    return led


def plan_ids(view):
    return [s["session"] for s in view["plan"]]


class RegistrationTests(unittest.TestCase):
    def test_sessions_get_fixed_sequential_numbers(self):
        led = VisitLedger()
        out = led.register_sessions([
            {"exhibit": "a", "open": 10, "close": 20, "capacity": 5},
            {"exhibit": "a", "open": 30, "close": 40, "capacity": 5}])
        self.assertEqual([s["id"] for s in out["sessions"]], [1, 2])
        out = led.register_sessions(
            [{"exhibit": "b", "open": 10, "close": 20, "capacity": 1}])
        self.assertEqual(out["sessions"][0]["id"], 3)

    def test_bad_sessions_are_refused_and_batches_are_atomic(self):
        led = VisitLedger()
        with self.assertRaises(CatalogError) as ctx:
            led.register_sessions([
                {"exhibit": "a", "open": 10, "close": 20, "capacity": 5},
                {"exhibit": "b", "open": 30, "close": 20, "capacity": 5}])
        self.assertEqual(ctx.exception.code, "bad_session")
        self.assertEqual(led.sessions_view()["sessions"], [])
        with self.assertRaises(CatalogError):
            led.register_sessions(
                [{"exhibit": "a", "open": 10, "close": 20, "capacity": 0}])

    def test_registration_closes_after_the_first_application(self):
        led = story_ledger()
        led.apply_group(5, ["reef"], 540, 600)
        with self.assertRaises(CatalogError) as ctx:
            led.register_sessions(
                [{"exhibit": "reef", "open": 800, "close": 820,
                  "capacity": 5}])
        self.assertEqual(ctx.exception.code, "registration_closed")
        with self.assertRaises(CatalogError) as ctx:
            led.register_walks(
                [{"from": "reef", "to": "kelp", "minutes": 5}])
        self.assertEqual(ctx.exception.code, "registration_closed")

    def test_walks_are_listed_deterministically(self):
        led = story_ledger()
        walks = led.walks_view()["walks"]
        self.assertIn({"from": "reef", "to": "kelp", "minutes": 10}, walks)
        self.assertEqual(walks, sorted(
            walks, key=lambda w: (w["from"], w["to"])))


class ApplicationTests(unittest.TestCase):
    def test_route_must_list_known_exhibits_once(self):
        led = story_ledger()
        with self.assertRaises(CatalogError) as ctx:
            led.apply_group(5, ["reef", "dolphins"], 540, 800)
        self.assertEqual(ctx.exception.code, "unknown_exhibit")
        with self.assertRaises(CatalogError) as ctx:
            led.apply_group(5, ["reef", "kelp", "reef"], 540, 800)
        self.assertEqual(ctx.exception.code, "bad_group")
        with self.assertRaises(CatalogError):
            led.apply_group(0, ["reef"], 540, 800)
        with self.assertRaises(CatalogError):
            led.apply_group(5, ["reef"], 800, 540)

    def test_first_itinerary_is_lexicographically_smallest(self):
        led = VisitLedger()
        led.register_sessions([
            {"exhibit": "a", "open": 100, "close": 200, "capacity": 5},
            {"exhibit": "a", "open": 100, "close": 150, "capacity": 5},
            {"exhibit": "a", "open": 120, "close": 140, "capacity": 5}])
        # same open minute -> lower session number wins, even though
        # session 2 closes earlier
        view = led.apply_group(3, ["a"], 0, 500)
        self.assertEqual(plan_ids(view), [1])
        view = led.apply_group(3, ["a"], 0, 500)
        self.assertEqual(plan_ids(view), [2])
        view = led.apply_group(3, ["a"], 0, 500)
        self.assertEqual(plan_ids(view), [3])

    def test_walking_time_and_windows_bound_the_itinerary(self):
        led = story_ledger()
        # kelp closes 640, +10 walk -> otters must open >= 650
        view = led.apply_group(5, ["kelp", "otters"], 600, 800)
        self.assertEqual(plan_ids(view), [3, 6])
        # latest_end cuts off every complete itinerary -> waitlisted
        view = led.apply_group(5, ["kelp", "otters"], 600, 700)
        self.assertEqual(view["status"], WAITLISTED)
        self.assertEqual(view["plan"], [])
        # earliest_open pushes the first stop later
        view = led.apply_group(5, ["kelp"], 660, 800)
        self.assertEqual(plan_ids(view), [4])

    def test_capacity_is_a_sum_over_party_sizes(self):
        led = VisitLedger()
        led.register_sessions(
            [{"exhibit": "a", "open": 10, "close": 20, "capacity": 10}])
        self.assertEqual(led.apply_group(6, ["a"], 0, 30)["status"],
                         SCHEDULED)
        self.assertEqual(led.apply_group(6, ["a"], 0, 30)["status"],
                         WAITLISTED)
        # a smaller later group still fits the remaining 4 seats
        self.assertEqual(led.apply_group(4, ["a"], 0, 30)["status"],
                         SCHEDULED)
        self.assertEqual(led.apply_group(1, ["a"], 0, 30)["status"],
                         WAITLISTED)
        sess = led.sessions_view()["sessions"][0]
        self.assertEqual(sess["reserved"], 10)
        self.assertEqual(sess["remaining"], 0)

    def test_missing_walk_means_no_itinerary(self):
        led = VisitLedger()
        led.register_sessions([
            {"exhibit": "a", "open": 10, "close": 20, "capacity": 5},
            {"exhibit": "b", "open": 30, "close": 40, "capacity": 5}])
        view = led.apply_group(3, ["a", "b"], 0, 100)
        self.assertEqual(view["status"], WAITLISTED)


class SessionChangeTests(unittest.TestCase):
    def test_close_and_restore_replan_everyone(self):
        led = story_ledger()
        led.apply_group(10, ["reef", "kelp", "otters"], 540, 780)
        led.apply_group(12, ["kelp", "otters"], 600, 780)
        led.apply_group(8, ["reef", "kelp", "otters"], 600, 780)
        view = led.set_session_closed(3, True)
        self.assertTrue(view["closed"])
        self.assertEqual(plan_ids(led.group_view("G0001")), [1, 4, 7])
        self.assertEqual(led.group_view("G0002")["status"], WAITLISTED)
        self.assertEqual(plan_ids(led.group_view("G0003")), [2, 4, 7])
        view = led.set_session_closed(3, False)
        self.assertFalse(view["closed"])
        self.assertEqual(plan_ids(led.group_view("G0001")), [1, 3, 6])
        self.assertEqual(plan_ids(led.group_view("G0002")), [4, 7])

    def test_double_close_and_restore_of_open_session_are_refused(self):
        led = story_ledger()
        led.set_session_closed(3, True)
        with self.assertRaises(CatalogError) as ctx:
            led.set_session_closed(3, True)
        self.assertEqual(ctx.exception.code, "already_closed")
        led.set_session_closed(3, False)
        with self.assertRaises(CatalogError) as ctx:
            led.set_session_closed(3, False)
        self.assertEqual(ctx.exception.code, "not_closed")

    def test_sessions_at_or_before_the_settled_minute_are_locked(self):
        led = story_ledger()
        led.apply_group(10, ["reef", "kelp"], 540, 700)
        led.settle("ck-1", 540, {"1": ["G0001"]})
        with self.assertRaises(CatalogError) as ctx:
            led.set_session_closed(1, True)
        self.assertEqual(ctx.exception.code, "session_locked")
        # later sessions can still be closed
        led.set_session_closed(3, True)


class EndGroupTests(unittest.TestCase):
    def test_ending_releases_seats_for_the_waitlist(self):
        led = VisitLedger()
        led.register_sessions(
            [{"exhibit": "a", "open": 10, "close": 20, "capacity": 10}])
        led.apply_group(6, ["a"], 0, 30)
        led.apply_group(6, ["a"], 0, 30)
        self.assertEqual(led.group_view("G0002")["status"], WAITLISTED)
        view = led.end_group("G0001")
        self.assertEqual(view["status"], "ended")
        self.assertEqual(view["end_reason"], END_CANCELLED)
        self.assertEqual(led.group_view("G0002")["status"], SCHEDULED)
        with self.assertRaises(CatalogError) as ctx:
            led.end_group("G0001")
        self.assertEqual(ctx.exception.code, "already_ended")


class SettlementTests(unittest.TestCase):
    def test_checkin_records_fact_and_continues_from_it(self):
        led = story_ledger()
        led.apply_group(10, ["reef", "kelp", "otters"], 540, 780)
        receipt, created = led.settle("ck-1", 540, {"1": ["G0001"]})
        self.assertTrue(created)
        self.assertEqual(receipt["checked_in"],
                         [{"group": "G0001", "session": 1,
                           "exhibit": "reef"}])
        view = led.group_view("G0001")
        self.assertEqual(view["visited"],
                         [{"exhibit": "reef", "session": 1, "open": 540,
                           "close": 580, "checked_minute": 540}])
        # continuation: 580 + 10 walk -> kelp at 600
        self.assertEqual(plan_ids(view), [3, 6])
        self.assertEqual(led.day_view()["last_settled_minute"], 540)

    def test_empty_lists_settle_a_minute(self):
        led = story_ledger()
        led.apply_group(10, ["kelp"], 600, 700)
        receipt, _ = led.settle("ck-1", 540, {"1": []})
        self.assertEqual(receipt["checked_in"], [])
        self.assertEqual(receipt["absent"], [])
        self.assertEqual(led.day_view()["next_settle_minute"], 600)

    def test_minutes_must_be_settled_in_order(self):
        led = story_ledger()
        led.apply_group(10, ["kelp"], 600, 700)
        with self.assertRaises(CatalogError) as ctx:
            led.settle("ck-1", 600, {"3": ["G0001"]})
        self.assertEqual(ctx.exception.code, "wrong_minute")
        self.assertEqual(ctx.exception.detail["expected"], 540)
        with self.assertRaises(CatalogError) as ctx:
            led.settle("ck-1", 540, {"3": ["G0001"]})
        self.assertEqual(ctx.exception.code, "bad_arrivals")

    def test_one_invalid_entry_refuses_the_whole_batch(self):
        led = story_ledger()
        led.apply_group(10, ["reef", "kelp"], 540, 700)
        led.apply_group(5, ["kelp"], 600, 700)
        # G0002 is not reserved at session 1 -> the batch is refused and
        # even the valid G0001 is not checked in
        with self.assertRaises(CatalogError) as ctx:
            led.settle("ck-1", 540,
                       {"1": ["G0001", "G0002"]})
        self.assertEqual(ctx.exception.code, "invalid_checkin")
        self.assertEqual(led.group_view("G0001")["visited"], [])
        self.assertIsNone(led.day_view()["last_settled_minute"])
        # unknown groups and duplicate listings are invalid too
        with self.assertRaises(CatalogError):
            led.settle("ck-2", 540, {"1": ["G0099"]})
        with self.assertRaises(CatalogError):
            led.settle("ck-2", 540, {"1": ["G0001", "G0001"]})
        # a refused batch does not burn its request id
        receipt, created = led.settle("ck-2", 540, {"1": ["G0001"]})
        self.assertTrue(created)
        self.assertEqual(receipt["checked_in"][0]["group"], "G0001")

    def test_absent_groups_end_and_release_their_seats(self):
        led = VisitLedger()
        led.register_sessions([
            {"exhibit": "reef", "open": 540, "close": 580, "capacity": 30},
            {"exhibit": "kelp", "open": 600, "close": 640, "capacity": 20},
            {"exhibit": "otters", "open": 660, "close": 700,
             "capacity": 20}])
        led.register_walks([
            {"from": "reef", "to": "kelp", "minutes": 10},
            {"from": "kelp", "to": "otters", "minutes": 10}])
        led.apply_group(10, ["reef", "kelp", "otters"], 540, 720)  # G0001
        led.apply_group(15, ["otters"], 660, 720)         # G0002 waitlisted
        led.apply_group(6, ["reef"], 540, 600)            # G0003
        self.assertEqual(led.group_view("G0002")["status"], WAITLISTED)
        receipt, _ = led.settle("ck-1", 540, {"1": ["G0001"]})
        self.assertEqual(receipt["absent"], ["G0003"])
        view = led.group_view("G0003")
        self.assertEqual(view["status"], "ended")
        self.assertEqual(view["end_reason"], END_ABSENT)
        self.assertEqual(view["plan"], [])
        # G0001 did not show up at 600 -> absent; its later otters seat
        # is released and the waitlisted G0002 is scheduled
        receipt, _ = led.settle("ck-2", 600, {"2": []})
        self.assertEqual(receipt["absent"], ["G0001"])
        self.assertEqual(led.group_view("G0001")["end_reason"], END_ABSENT)
        self.assertEqual(led.group_view("G0002")["status"], SCHEDULED)
        self.assertEqual(plan_ids(led.group_view("G0002")), [3])

    def test_idempotent_replay_and_conflicting_reuse(self):
        led = story_ledger()
        led.apply_group(10, ["reef"], 540, 600)
        receipt, created = led.settle("ck-1", 540, {"1": ["G0001"]})
        self.assertTrue(created)
        again, created = led.settle("ck-1", 540, {"1": ["G0001"]})
        self.assertFalse(created)
        self.assertEqual(again, receipt)
        self.assertEqual(len(led.checkins_view()["checkins"]), 1)
        with self.assertRaises(CatalogError) as ctx:
            led.settle("ck-1", 540, {"1": []})
        self.assertEqual(ctx.exception.code, "duplicate_request")
        with self.assertRaises(CatalogError) as ctx:
            led.settle("ck-1", 600, {"1": ["G0001"]})
        self.assertEqual(ctx.exception.code, "duplicate_request")

    def test_checking_in_the_last_stop_completes_the_group(self):
        led = story_ledger()
        led.apply_group(10, ["reef"], 540, 600)
        led.settle("ck-1", 540, {"1": ["G0001"]})
        view = led.group_view("G0001")
        self.assertEqual(view["status"], "ended")
        self.assertEqual(view["end_reason"], END_COMPLETED)
        self.assertEqual(view["progress"], {"visited": 1, "total": 1})

    def test_checked_in_groups_rank_before_newcomers(self):
        """The required story: closure after an on-site check-in."""
        led = story_ledger()
        led.apply_group(10, ["reef", "kelp", "otters"], 540, 780)  # G1
        led.apply_group(12, ["kelp", "otters"], 600, 780)          # G2
        led.apply_group(8, ["reef", "kelp", "otters"], 600, 780)   # G3
        led.settle("ck-1", 540, {"1": ["G0001"]})
        led.set_session_closed(3, True)
        # in-house G1 keeps a complete continuation ...
        g1 = led.group_view("G0001")
        self.assertEqual(g1["status"], SCHEDULED)
        self.assertEqual(g1["visited"][0]["session"], 1)
        self.assertEqual(plan_ids(g1), [4, 7])
        # ... at the price of the not-yet-arrived G2, which waitlists
        self.assertEqual(led.group_view("G0002")["status"], WAITLISTED)
        # G3 (also not arrived, smaller) keeps its plan
        self.assertEqual(plan_ids(led.group_view("G0003")), [2, 4, 7])
        # capacity is never exceeded anywhere
        for s in led.sessions_view()["sessions"]:
            self.assertGreaterEqual(s["remaining"], 0)


class PersistenceTests(unittest.TestCase):
    def test_state_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "visit.json")
            led = story_ledger()
            led.path = path
            led.apply_group(10, ["reef", "kelp", "otters"], 540, 780)
            led.apply_group(12, ["kelp", "otters"], 600, 780)
            receipt, _ = led.settle("ck-1", 540, {"1": ["G0001"]})
            led.set_session_closed(3, True)

            again = VisitLedger(path=path)
            self.assertEqual(again.day_view()["last_settled_minute"], 540)
            self.assertEqual(plan_ids(again.group_view("G0001")), [4, 7])
            self.assertEqual(again.group_view("G0002")["status"],
                             WAITLISTED)
            self.assertEqual(again.checkins_view()["checkins"], [receipt])
            # idempotency survives the restart too
            replay, created = again.settle("ck-1", 540, {"1": ["G0001"]})
            self.assertFalse(created)
            self.assertEqual(replay, receipt)
            # and scheduling continues from the durable state
            again.set_session_closed(3, False)
            self.assertEqual(plan_ids(again.group_view("G0001")), [3, 6])


if __name__ == "__main__":
    unittest.main()
