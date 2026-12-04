"""HTTP tests for the group-visit routes (in-process server)."""

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))

from aquarium.server import build_server              # noqa: E402

CURATOR = {"X-Role": "curator"}


class VisitApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.state = build_server(port=0, artifacts_dir="")
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever,
                         daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def call(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data,
            method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as fh:
                return fh.status, json.loads(fh.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def post(self, path, body, headers=None):
        return self.call("POST", path, body, headers)

    def setUp(self):
        # fresh ledger per test, no disk state
        from aquarium.engine.visit import VisitLedger
        with self.state.visit._lock:
            self.state.visit = VisitLedger()
        self.register_day()

    def register_day(self):
        code, out = self.post("/api/visit/sessions", {"sessions": [
            {"exhibit": "reef", "open": 540, "close": 580, "capacity": 30},
            {"exhibit": "reef", "open": 600, "close": 640, "capacity": 30},
            {"exhibit": "kelp", "open": 600, "close": 640, "capacity": 20},
            {"exhibit": "kelp", "open": 660, "close": 700, "capacity": 20},
            {"exhibit": "otters", "open": 620, "close": 660,
             "capacity": 25},
            {"exhibit": "otters", "open": 680, "close": 720,
             "capacity": 25},
            {"exhibit": "otters", "open": 720, "close": 760,
             "capacity": 30}]}, headers=CURATOR)
        assert code == 201, out
        code, out = self.post("/api/visit/walks", {"walks": [
            {"from": "reef", "to": "kelp", "minutes": 10},
            {"from": "kelp", "to": "otters", "minutes": 10},
            {"from": "reef", "to": "otters", "minutes": 15}]},
            headers=CURATOR)
        assert code == 201, out

    def apply(self, size, route, earliest, latest):
        code, out = self.post("/api/visit/groups", {
            "size": size, "route": route,
            "earliest_open": earliest, "latest_end": latest})
        assert code == 201, out
        return out

    def test_health_lists_the_group_visit_layer(self):
        code, health = self.call("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["group_visit"])

    def test_staff_routes_need_the_curator_role(self):
        code, err = self.post("/api/visit/sessions",
                              {"exhibit": "x", "open": 1, "close": 2,
                               "capacity": 1})
        self.assertEqual(code, 403)
        self.assertEqual(err["error"], "forbidden_role")
        for path, body in (("/api/visit/walks", {"walks": []}),
                           ("/api/visit/sessions/1/close", {}),
                           ("/api/visit/groups/G0001/end", {}),
                           ("/api/visit/checkins", {"request_id": "r"})):
            code, err = self.post(path, body)
            self.assertEqual(code, 403, path)
        # applications and queries are open
        code, _ = self.post("/api/visit/groups", {
            "size": 5, "route": ["reef"],
            "earliest_open": 540, "latest_end": 600})
        self.assertEqual(code, 201)
        code, view = self.call("GET", "/api/visit/groups/G0001")
        self.assertEqual(code, 200)
        self.assertEqual(view["status"], "scheduled")

    def test_teacher_queries_the_original_reservation_number(self):
        self.apply(10, ["reef", "kelp", "otters"], 540, 780)
        code, view = self.call("GET", "/api/visit/groups/G0001")
        self.assertEqual(code, 200)
        self.assertEqual(view["next_stop"]["session"], 1)
        self.assertEqual(view["progress"], {"visited": 0, "total": 3})
        code, listing = self.call("GET", "/api/visit/groups?status=scheduled")
        self.assertEqual([g["id"] for g in listing["groups"]], ["G0001"])
        code, err = self.call("GET", "/api/visit/groups/G9999")
        self.assertEqual(code, 404)
        self.assertEqual(err["error"], "unknown_group")

    def test_closure_after_checkin_replans_inhouse_and_waiting_groups(self):
        """The required story, over HTTP.

        G0001 is already in the aquarium (checked in at reef) when the
        kelp 600 session closes.  The re-plan must keep its checked-in
        fact, give it a complete continuation ahead of every group that
        has not arrived yet, and push the not-yet-arrived G0002 to the
        waitlist; restoring the session brings everyone back.
        """
        self.apply(10, ["reef", "kelp", "otters"], 540, 780)   # G0001
        self.apply(12, ["kelp", "otters"], 600, 780)           # G0002
        self.apply(8, ["reef", "kelp", "otters"], 600, 780)    # G0003

        code, day = self.call("GET", "/api/visit/day")
        self.assertEqual(day["next_settle_minute"], 540)
        code, receipt = self.post("/api/visit/checkins", {
            "request_id": "ck-540", "minute": 540,
            "arrivals": {"1": ["G0001"]}}, headers=CURATOR)
        self.assertEqual(code, 201)
        self.assertEqual(receipt["checked_in"],
                         [{"group": "G0001", "session": 1,
                           "exhibit": "reef"}])

        # temporary closure of the kelp 600 session
        code, sess = self.post("/api/visit/sessions/3/close", {},
                               headers=CURATOR)
        self.assertEqual(code, 200)
        self.assertTrue(sess["closed"])

        # in-house group: checked-in stop kept, complete continuation
        code, g1 = self.call("GET", "/api/visit/groups/G0001")
        self.assertEqual(g1["status"], "scheduled")
        self.assertEqual([s["session"] for s in g1["visited"]], [1])
        self.assertEqual([s["session"] for s in g1["plan"]], [4, 7])
        # not-yet-arrived group with the same needs: waitlisted
        code, g2 = self.call("GET", "/api/visit/groups/G0002")
        self.assertEqual(g2["status"], "waitlisted")
        self.assertEqual(g2["plan"], [])
        # the smaller late group keeps its full plan
        code, g3 = self.call("GET", "/api/visit/groups/G0003")
        self.assertEqual([s["session"] for s in g3["plan"]], [2, 4, 7])
        # no session is ever over-promised
        code, listing = self.call("GET", "/api/visit/sessions")
        for s in listing["sessions"]:
            self.assertGreaterEqual(s["remaining"], 0)

        # the closure is lifted again before the session opens
        code, sess = self.post("/api/visit/sessions/3/restore", {},
                               headers=CURATOR)
        self.assertEqual(code, 200)
        code, g2 = self.call("GET", "/api/visit/groups/G0002")
        self.assertEqual(g2["status"], "scheduled")
        self.assertEqual([s["session"] for s in g2["plan"]], [4, 7])

    def test_checkin_receipt_is_idempotent(self):
        self.apply(10, ["reef"], 540, 600)
        body = {"request_id": "ck-1", "minute": 540,
                "arrivals": {"1": ["G0001"]}}
        code, first = self.post("/api/visit/checkins", body,
                                headers=CURATOR)
        self.assertEqual(code, 201)
        code, again = self.post("/api/visit/checkins", body,
                                headers=CURATOR)
        self.assertEqual(code, 200)
        self.assertEqual(again, first)
        # same request number, different list or minute -> refused
        code, err = self.post("/api/visit/checkins", {
            "request_id": "ck-1", "minute": 540, "arrivals": {"1": []}},
            headers=CURATOR)
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "duplicate_request")
        code, err = self.post("/api/visit/checkins", {
            "request_id": "ck-1", "minute": 600,
            "arrivals": {"1": ["G0001"]}}, headers=CURATOR)
        self.assertEqual(code, 409)
        code, listing = self.call("GET", "/api/visit/checkins")
        self.assertEqual(len(listing["checkins"]), 1)

    def test_invalid_checkin_batch_is_refused_as_a_whole(self):
        self.apply(10, ["reef"], 540, 600)
        code, err = self.post("/api/visit/checkins", {
            "request_id": "ck-1", "minute": 540,
            "arrivals": {"1": ["G0001", "G0042"]}}, headers=CURATOR)
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "invalid_checkin")
        code, view = self.call("GET", "/api/visit/groups/G0001")
        self.assertEqual(view["visited"], [])
        # wrong minute and missing sessions are refused too
        code, err = self.post("/api/visit/checkins", {
            "request_id": "ck-2", "minute": 600,
            "arrivals": {"2": []}}, headers=CURATOR)
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "wrong_minute")
        self.assertEqual(err["detail"]["expected"], 540)
        code, err = self.post("/api/visit/checkins", {
            "request_id": "ck-2", "minute": 540, "arrivals": {}},
            headers=CURATOR)
        self.assertEqual(code, 400)
        self.assertEqual(err["error"], "bad_arrivals")

    def test_ending_a_reservation_releases_its_seats(self):
        self.apply(15, ["kelp"], 600, 640)      # G0001 takes session 3
        view = self.apply(15, ["kelp"], 600, 640)
        self.assertEqual(view["status"], "waitlisted")
        code, view = self.post("/api/visit/groups/G0001/end", {},
                               headers=CURATOR)
        self.assertEqual(code, 200)
        self.assertEqual(view["end_reason"], "cancelled")
        code, view = self.call("GET", "/api/visit/groups/G0002")
        self.assertEqual(view["status"], "scheduled")
        code, err = self.post("/api/visit/groups/G0001/end", {},
                              headers=CURATOR)
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "already_ended")

    def test_concurrent_applications_never_overbook_a_session(self):
        # one session, 25 seats, 8 concurrent groups of 5
        from aquarium.engine.visit import VisitLedger
        with self.state.visit._lock:
            self.state.visit = VisitLedger()
        self.post("/api/visit/sessions", {
            "exhibit": "a", "open": 10, "close": 20, "capacity": 25},
            headers=CURATOR)

        results = []
        def worker():
            results.append(self.post("/api/visit/groups", {
                "size": 5, "route": ["a"],
                "earliest_open": 0, "latest_end": 30}))
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([c for c, _ in results], [201] * 8)
        statuses = sorted(v["status"] for _, v in results)
        self.assertEqual(statuses, ["scheduled"] * 5 + ["waitlisted"] * 3)
        code, listing = self.call("GET", "/api/visit/sessions")
        sess = listing["sessions"][0]
        self.assertEqual(sess["reserved"], 25)
        self.assertEqual(sess["remaining"], 0)

    def test_concurrent_identical_checkins_settle_exactly_once(self):
        self.apply(10, ["reef"], 540, 600)
        body = {"request_id": "ck-race", "minute": 540,
                "arrivals": {"1": ["G0001"]}}
        results = []
        def worker():
            results.append(self.post("/api/visit/checkins", body,
                                     headers=CURATOR))
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        codes = sorted(c for c, _ in results)
        self.assertEqual(codes, [200] * 5 + [201])
        receipts = {json.dumps(v, sort_keys=True) for _, v in results}
        self.assertEqual(len(receipts), 1)          # one identical receipt
        code, view = self.call("GET", "/api/visit/groups/G0001")
        self.assertEqual(len(view["visited"]), 1)   # checked in once


class VisitPersistenceApiTests(unittest.TestCase):
    def test_visit_state_survives_a_server_restart(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "visit.json")
            server, _ = build_server(port=0, artifacts_dir="",
                                     visit_path=path)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever,
                             daemon=True).start()
            try:
                def call(method, p, body=None, headers=None):
                    data = json.dumps(body).encode() \
                        if body is not None else None
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{p}", data=data,
                        method=method, headers=headers or {})
                    with urllib.request.urlopen(req) as fh:
                        return json.loads(fh.read())
                call("POST", "/api/visit/sessions", {"sessions": [
                    {"exhibit": "reef", "open": 540, "close": 580,
                     "capacity": 30},
                    {"exhibit": "kelp", "open": 600, "close": 640,
                     "capacity": 20}]}, headers=CURATOR)
                call("POST", "/api/visit/walks", {
                    "from": "reef", "to": "kelp", "minutes": 10},
                    headers=CURATOR)
                call("POST", "/api/visit/groups", {
                    "size": 10, "route": ["reef", "kelp"],
                    "earliest_open": 540, "latest_end": 700})
                receipt = call("POST", "/api/visit/checkins", {
                    "request_id": "ck-1", "minute": 540,
                    "arrivals": {"1": ["G0001"]}}, headers=CURATOR)
            finally:
                server.shutdown()
                server.server_close()

            server2, _ = build_server(port=0, artifacts_dir="",
                                      visit_path=path)
            port2 = server2.server_address[1]
            threading.Thread(target=server2.serve_forever,
                             daemon=True).start()
            try:
                def call2(method, p, body=None, headers=None):
                    data = json.dumps(body).encode() \
                        if body is not None else None
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port2}{p}", data=data,
                        method=method, headers=headers or {})
                    try:
                        with urllib.request.urlopen(req) as fh:
                            return fh.status, json.loads(fh.read())
                    except urllib.error.HTTPError as exc:
                        return exc.code, json.loads(exc.read())
                code, view = call2("GET", "/api/visit/groups/G0001")
                self.assertEqual(code, 200)
                self.assertEqual([s["session"] for s in view["visited"]],
                                 [1])
                self.assertEqual([s["session"] for s in view["plan"]], [2])
                # the same check-in request replays its original receipt
                code, again = call2("POST", "/api/visit/checkins", {
                    "request_id": "ck-1", "minute": 540,
                    "arrivals": {"1": ["G0001"]}}, headers=CURATOR)
                self.assertEqual(code, 200)
                self.assertEqual(again, receipt)
                # the day continues from the durable settled minute
                code, day = call2("GET", "/api/visit/day")
                self.assertEqual(day["last_settled_minute"], 540)
                self.assertEqual(day["next_settle_minute"], 600)
            finally:
                server2.shutdown()
                server2.server_close()


if __name__ == "__main__":
    unittest.main()
