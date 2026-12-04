"""HTTP tests for the guide-receiver loan/deposit routes.

The required story is driven entirely through the delivered JSON entry
points: one device crosses a counter boundary offline, is returned and
immediately re-lent, the four facts are uploaded out of order (re-borrow
first, previous return last), and the two loans paid by different payers
are reconciled and refunded exactly once.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))

from aquarium.server import build_server              # noqa: E402
from aquarium.engine.receiver import ReceiverService  # noqa: E402

CURATOR = {"X-Role": "curator"}
FINANCE = {"X-Role": "finance"}


class ReceiverApiTests(unittest.TestCase):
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

    def get(self, path):
        return self.call("GET", path)

    def setUp(self):
        # fresh in-memory counter desks + center per test
        self.state.receiver = ReceiverService()
        self._register_world()

    def _register_world(self):
        code, out = self.post("/api/receiver/counters",
                              {"counter_id": "C01", "name": "entrance"},
                              headers=CURATOR)
        assert code == 201, out
        code, out = self.post("/api/receiver/counters",
                              {"counter_id": "C02", "name": "exit"},
                              headers=CURATOR)
        assert code == 201, out
        code, out = self.post("/api/receiver/devices", {
            "device_id": "RCV-01", "starting_counter": "C01",
            "name": "guide receiver"}, headers=CURATOR)
        assert code == 201, out

    def test_health_flags_the_receiver_layer(self):
        code, health = self.get("/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["receiver_loans"])

    def test_registration_needs_curator_and_refund_needs_finance(self):
        # registration without the curator role is refused
        code, err = self.post("/api/receiver/counters",
                              {"counter_id": "C99", "name": "x"})
        self.assertEqual(code, 403)
        self.assertEqual(err["error"], "forbidden_role")
        code, err = self.post("/api/receiver/devices", {
            "device_id": "RCV-9", "starting_counter": "C01"})
        self.assertEqual(code, 403)
        # the finance action needs the finance role, before any state rule
        code, err = self.post(
            "/api/receiver/finance/refunds/L-C01-0001/confirm",
            {"request_id": "x"})
        self.assertEqual(code, 403)
        self.assertEqual(err["error"], "forbidden_role")
        # with the finance role an unknown/unreconciled loan is a business
        # refusal (409), not an auth failure
        code, err = self.post(
            "/api/receiver/finance/refunds/L-C01-0001/confirm",
            {"request_id": "x"}, headers=FINANCE)
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "refund_not_ready")
        # counter borrow/return and uploads stay open to the terminal/uplink
        code, _ = self.post("/api/receiver/counters/C01/lend", {
            "request_id": "open-1", "device_id": "RCV-01",
            "payer": "alice", "deposit_cents": 100,
            "return_counter": "C01"})
        self.assertEqual(code, 201)

    def test_full_required_story_over_http(self):
        # ---- offline cross-counter borrow at the entrance ----------------
        lend1_body = {
            "request_id": "lend-alice-1", "device_id": "RCV-01",
            "payer": "alice", "deposit_cents": 10000,
            "return_counter": "C02"}
        code, l1 = self.post("/api/receiver/counters/C01/lend", lend1_body)
        self.assertEqual(code, 201, l1)
        self.assertEqual(l1["loan_id"], "L-C01-0001")
        receipt1 = l1["receipt"]
        self.assertTrue(receipt1["checksum"])
        # identical retry returns the original receipt (200, same body)
        code, l1_replay = self.post(
            "/api/receiver/counters/C01/lend", lend1_body)
        self.assertEqual(code, 200)
        self.assertEqual(l1_replay, l1)
        # same request number with changed content is refused
        code, err = self.post("/api/receiver/counters/C01/lend",
                              dict(lend1_body, deposit_cents=1))
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "duplicate_request")

        # ---- offline return at the agreed exit counter -------------------
        ret1_body = {"request_id": "ret-alice-1", "receipt": receipt1,
                     "cleaning_fee_cents": 200}
        code, r1 = self.post("/api/receiver/counters/C02/return", ret1_body)
        self.assertEqual(code, 201, r1)
        self.assertEqual(r1["refundable_cents"], 9800)
        self.assertTrue(r1["return_slip"]["checksum"])
        # the entrance counter is not the agreed return counter
        code, err = self.post("/api/receiver/counters/C01/return", {
            "request_id": "ret-wrong", "receipt": receipt1,
            "cleaning_fee_cents": 0})
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "wrong_return_counter")
        # the old receipt cannot be settled again at C02 with a new request
        code, err = self.post("/api/receiver/counters/C02/return", {
            "request_id": "ret-alice-again", "receipt": receipt1,
            "cleaning_fee_cents": 200})
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "loan_already_returned")
        # the original return request still replays its slip
        code, r1_replay = self.post(
            "/api/receiver/counters/C02/return", ret1_body)
        self.assertEqual(code, 200)
        self.assertEqual(r1_replay, r1)

        # ---- immediate re-borrow of the same device at the exit ----------
        lend2_body = {
            "request_id": "lend-bob-1", "device_id": "RCV-01",
            "payer": "bob", "deposit_cents": 5000,
            "return_counter": "C01"}
        code, l2 = self.post("/api/receiver/counters/C02/lend", lend2_body)
        self.assertEqual(code, 201, l2)
        self.assertEqual(l2["loan_id"], "L-C02-0001")
        receipt2 = l2["receipt"]

        # independent counter state: C01 still has its original loan open
        code, c01 = self.get("/api/receiver/counters/C01")
        d01 = next(d for d in c01["devices"] if d["device_id"] == "RCV-01")
        self.assertEqual(d01["status"], "on_loan")
        self.assertEqual(d01["current_loan"], "L-C01-0001")
        code, c02 = self.get("/api/receiver/counters/C02")
        d02 = next(d for d in c02["devices"] if d["device_id"] == "RCV-01")
        self.assertEqual(d02["status"], "on_loan")
        self.assertEqual(d02["current_loan"], "L-C02-0001")
        # C01 cannot lend the device while its own books show it out
        code, err = self.post("/api/receiver/counters/C01/lend", {
            "request_id": "lend-stuck", "device_id": "RCV-01",
            "payer": "carol", "deposit_cents": 100,
            "return_counter": "C01"})
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "device_not_lendable")

        # ---- L2 returned at its agreed counter C01 ----------------------
        ret2_body = {"request_id": "ret-bob-1", "receipt": receipt2,
                     "cleaning_fee_cents": 500}
        code, r2 = self.post("/api/receiver/counters/C01/return", ret2_body)
        self.assertEqual(code, 201, r2)
        self.assertEqual(r2["refundable_cents"], 4500)

        # ---- gather the real fact logs and upload scrambled -------------
        code, out1 = self.get("/api/receiver/counters/C01/outbox")
        code, out2 = self.get("/api/receiver/counters/C02/outbox")
        c1_facts, c2_facts = out1["facts"], out2["facts"]
        self.assertEqual([f["loan_id"] for f in c1_facts],
                         ["L-C01-0001", "L-C02-0001"])
        self.assertEqual([f["kind"] for f in c1_facts],
                         ["loan", "return"])
        self.assertEqual([f["loan_id"] for f in c2_facts],
                         ["L-C01-0001", "L-C02-0001"])
        self.assertEqual([f["kind"] for f in c2_facts],
                         ["return", "loan"])
        scrambled = [c2_facts[1],   # re-borrow L2 first
                     c1_facts[0],   # original loan L1
                     c1_facts[1],   # L2 return
                     c2_facts[0]]   # previous return R1 last

        def ingest_one(fact):
            code, rep = self.post("/api/receiver/center/ingest",
                                  {"facts": [fact]})
            self.assertEqual(code, 200, rep)
            return rep

        def device():
            code, view = self.get("/api/receiver/center/devices/RCV-01")
            self.assertEqual(code, 200)
            return view

        def finance_rows():
            code, fin = self.get("/api/receiver/finance/loans")
            self.assertEqual(code, 200)
            return {r["loan_id"]: r for r in fin["loans"]}

        ingest_one(scrambled[0])
        v = device()
        self.assertEqual(v["confirmed"]["state"], "available")
        self.assertTrue(any(g["code"] == "unplaced_loan"
                             and g["loan_id"] == "L-C02-0001"
                             for g in v["gaps"]))
        rows = finance_rows()
        self.assertEqual(rows["L-C02-0001"]["refund_status"],
                         "awaiting_reconciliation")

        ingest_one(scrambled[1])
        v = device()
        self.assertEqual(v["confirmed"]["loan_id"], "L-C01-0001")
        gap_codes = {(g["code"], g["loan_id"]) for g in v["gaps"]}
        self.assertIn(("missing_return", "L-C01-0001"), gap_codes)
        self.assertIn(("unplaced_loan", "L-C02-0001"), gap_codes)

        ingest_one(scrambled[2])
        rows = finance_rows()
        self.assertEqual(rows["L-C02-0001"]["refundable_cents"], 4500)
        self.assertEqual(rows["L-C02-0001"]["refund_status"],
                         "awaiting_reconciliation")

        ingest_one(scrambled[3])
        v = device()
        self.assertEqual(v["gaps"], [])
        self.assertEqual(v["confirmed"]["counter"], "C01")
        self.assertEqual([s["loan_id"] for s in v["chain"]],
                         ["L-C01-0001", "L-C02-0001"])
        code, recon = self.get("/api/receiver/center/reconciliation")
        self.assertEqual(code, 200)
        self.assertEqual(recon["counts"]["gap_records"], 0)
        rows = finance_rows()
        self.assertEqual(rows["L-C01-0001"]["payer"], "alice")
        self.assertEqual(rows["L-C01-0001"]["deposit_cents"], 10000)
        self.assertEqual(rows["L-C01-0001"]["cleaning_fee_cents"], 200)
        self.assertEqual(rows["L-C01-0001"]["refund_status"],
                         "pending_refund")
        self.assertEqual(rows["L-C01-0001"]["refund_amount_cents"], 9800)
        self.assertEqual(rows["L-C02-0001"]["payer"], "bob")
        self.assertEqual(rows["L-C02-0001"]["deposit_cents"], 5000)
        self.assertEqual(rows["L-C02-0001"]["cleaning_fee_cents"], 500)
        self.assertEqual(rows["L-C02-0001"]["refund_status"],
                         "pending_refund")
        self.assertEqual(rows["L-C02-0001"]["refund_amount_cents"], 4500)

        # ---- duplicate redelivery changes nothing -----------------------
        code, rep = self.post("/api/receiver/center/ingest",
                              {"facts": scrambled * 2})
        self.assertEqual(code, 200)
        self.assertEqual(rep["stored"], 0)
        self.assertEqual(rep["duplicate"], 8)

        # ---- finance confirms both simulated refunds --------------------
        code, rf1 = self.post(
            "/api/receiver/finance/refunds/L-C01-0001/confirm",
            {"request_id": "cf-alice"}, headers=FINANCE)
        self.assertEqual(code, 201, rf1)
        self.assertEqual(rf1["payer"], "alice")
        self.assertEqual(rf1["amount_cents"], 9800)
        self.assertEqual(rf1["status"], "refunded")
        code, rf1_again = self.post(
            "/api/receiver/finance/refunds/L-C01-0001/confirm",
            {"request_id": "cf-alice"}, headers=FINANCE)
        self.assertEqual(code, 200)
        self.assertEqual(rf1_again, rf1)

        code, rf2 = self.post(
            "/api/receiver/finance/refunds/L-C02-0001/confirm",
            {"request_id": "cf-bob"}, headers=FINANCE)
        self.assertEqual(code, 201, rf2)
        self.assertEqual(rf2["payer"], "bob")
        self.assertEqual(rf2["amount_cents"], 4500)

        code, done = self.get("/api/receiver/finance/refunds?status=refunded")
        self.assertEqual(code, 200)
        self.assertEqual({r["loan_id"] for r in done["refunds"]},
                         {"L-C01-0001", "L-C02-0001"})
        code, pending = self.get(
            "/api/receiver/finance/refunds?status=pending_refund")
        self.assertEqual(pending["refunds"], [])
        rows = finance_rows()
        self.assertEqual(rows["L-C01-0001"]["refund_status"], "refunded")
        self.assertEqual(rows["L-C02-0001"]["refund_status"], "refunded")

    def test_sync_endpoint_uploads_counter_log_and_is_idempotent(self):
        lend = {"request_id": "s1", "device_id": "RCV-01",
                "payer": "alice", "deposit_cents": 1000,
                "return_counter": "C02"}
        code, l1 = self.post("/api/receiver/counters/C01/lend", lend)
        self.assertEqual(code, 201)
        self.post("/api/receiver/counters/C02/return", {
            "request_id": "s2", "receipt": l1["receipt"],
            "cleaning_fee_cents": 10})
        code, sync = self.post("/api/receiver/counters/C01/sync", {})
        self.assertEqual(code, 200)
        self.assertEqual(sync["facts_sent"], 1)
        self.assertEqual(sync["ingest"]["stored"], 1)
        # C02's log carries the return; sync it too -> chain complete
        code, sync2 = self.post("/api/receiver/counters/C02/sync", {})
        self.assertEqual(code, 200)
        self.assertEqual(sync2["facts_sent"], 1)
        self.assertEqual(sync2["ingest"]["stored"], 1)
        code, view = self.get(
            "/api/receiver/center/devices/RCV-01")
        self.assertEqual(view["gaps"], [])
        code, rep = self.post("/api/receiver/counters/C02/sync", {})
        self.assertEqual(rep["ingest"]["duplicate"], 1)

    def test_http_concurrent_refund_confirms_confirm_once(self):
        # complete the chain through the sync endpoints
        code, l1 = self.post("/api/receiver/counters/C01/lend", {
            "request_id": "race-lend", "device_id": "RCV-01",
            "payer": "alice", "deposit_cents": 10000,
            "return_counter": "C02"})
        self.assertEqual(code, 201)
        self.post("/api/receiver/counters/C02/return", {
            "request_id": "race-ret", "receipt": l1["receipt"],
            "cleaning_fee_cents": 200})
        self.post("/api/receiver/counters/C01/sync", {})
        self.post("/api/receiver/counters/C02/sync", {})

        results = []

        def worker(i):
            code, body = self.post(
                "/api/receiver/finance/refunds/L-C01-0001/confirm",
                {"request_id": f"race-cf-{i}"}, headers=FINANCE)
            results.append((code, body))

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        codes = sorted(c for c, _ in results)
        self.assertEqual(codes.count(201), 1)
        self.assertEqual(codes.count(200), 7)
        self.assertTrue(all(b["status"] == "refunded" for _, b in results))
        self.assertTrue(all(b["amount_cents"] == 9800 for _, b in results))
        code, refunds = self.get("/api/receiver/finance/refunds")
        self.assertEqual(len(refunds["refunds"]), 1)

    def test_unknown_receiver_paths_return_404(self):
        code, err = self.get("/api/receiver/nope")
        self.assertEqual(code, 404)
        self.assertEqual(err["error"], "unknown_path")
        code, err = self.post("/api/receiver/nope", {})
        self.assertEqual(code, 404)
        self.assertEqual(err["error"], "unknown_path")
        code, err = self.get("/api/receiver/counters/NOPE")
        self.assertEqual(code, 404)
        self.assertEqual(err["error"], "unknown_counter")


class ReceiverPersistenceApiTests(unittest.TestCase):
    def _start(self, tmp):
        cdir = os.path.join(tmp, "counters")
        cpath = os.path.join(tmp, "center.json")
        server, _ = build_server(port=0, artifacts_dir="",
                                 receiver_counter_dir=cdir,
                                 receiver_center_path=cpath)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, port

    def _call(self, port, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", data=data,
            method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as fh:
                return fh.status, json.loads(fh.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_counter_and_center_state_survive_a_server_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, port = self._start(tmp)
            try:
                call = lambda *a, **k: self._call(port, *a, **k)
                self.assertEqual(call("POST", "/api/receiver/counters",
                                      {"counter_id": "C01", "name": "in"},
                                      CURATOR)[0], 201)
                self.assertEqual(call("POST", "/api/receiver/counters",
                                      {"counter_id": "C02", "name": "out"},
                                      CURATOR)[0], 201)
                self.assertEqual(call("POST", "/api/receiver/devices", {
                    "device_id": "RCV-01", "starting_counter": "C01"},
                    CURATOR)[0], 201)
                lend_body = {"request_id": "persist-lend-1",
                             "device_id": "RCV-01", "payer": "alice",
                             "deposit_cents": 10000,
                             "return_counter": "C02"}
                code, l1 = call("POST",
                                "/api/receiver/counters/C01/lend", lend_body)
                self.assertEqual(code, 201)
                code, r1 = call("POST", "/api/receiver/counters/C02/return", {
                    "request_id": "persist-ret-1",
                    "receipt": l1["receipt"], "cleaning_fee_cents": 200})
                self.assertEqual(code, 201)
                code, l2 = call("POST", "/api/receiver/counters/C02/lend", {
                    "request_id": "persist-lend-2", "device_id": "RCV-01",
                    "payer": "bob", "deposit_cents": 5000,
                    "return_counter": "C01"})
                self.assertEqual(code, 201)
                code, r2 = call("POST", "/api/receiver/counters/C01/return", {
                    "request_id": "persist-ret-2",
                    "receipt": l2["receipt"], "cleaning_fee_cents": 500})
                self.assertEqual(code, 201)
                c1f = call("GET",
                           "/api/receiver/counters/C01/outbox")[1]["facts"]
                c2f = call("GET",
                           "/api/receiver/counters/C02/outbox")[1]["facts"]
                scrambled = [c2f[1], c1f[0], c1f[1], c2f[0]]
                code, rep = call("POST", "/api/receiver/center/ingest",
                                  {"facts": scrambled})
                self.assertEqual(code, 200)
                self.assertEqual(rep["stored"], 4)
                code, rf1 = call("POST",
                                  "/api/receiver/finance/refunds/L-C01-0001/confirm",
                                  {"request_id": "persist-cf-1"}, FINANCE)
                self.assertEqual(code, 201)
                code, rf2 = call("POST",
                                  "/api/receiver/finance/refunds/L-C02-0001/confirm",
                                  {"request_id": "persist-cf-2"}, FINANCE)
                self.assertEqual(code, 201)
            finally:
                server.shutdown()
                server.server_close()

            # restart with the same durable directories
            server2, port2 = self._start(tmp)
            try:
                call = lambda *a, **k: self._call(port2, *a, **k)
                code, refunds = call(
                    "GET", "/api/receiver/finance/refunds")
                self.assertEqual(code, 200)
                by_loan = {r["loan_id"]: r for r in refunds["refunds"]}
                self.assertEqual(by_loan["L-C01-0001"]["status"], "refunded")
                self.assertEqual(by_loan["L-C01-0001"]["amount_cents"], 9800)
                self.assertEqual(by_loan["L-C02-0001"]["status"], "refunded")
                self.assertEqual(by_loan["L-C02-0001"]["amount_cents"], 4500)

                # counter books and request replays are still valid
                code, replay = call("POST",
                                    "/api/receiver/counters/C01/lend",
                                    lend_body)
                self.assertEqual(code, 200)
                self.assertEqual(replay["loan_id"], "L-C01-0001")
                code, replay_ret = call(
                    "POST", "/api/receiver/counters/C02/return", {
                        "request_id": "persist-ret-1",
                        "receipt": l1["receipt"],
                        "cleaning_fee_cents": 200})
                self.assertEqual(code, 200)
                self.assertEqual(replay_ret["refundable_cents"],
                                 r1["refundable_cents"])

                # re-receiving the old scrambled upload after restart is a
                # pure duplicate and confirmed refunds never revert
                code, rep = call("POST", "/api/receiver/center/ingest",
                                  {"facts": scrambled})
                self.assertEqual(code, 200)
                self.assertEqual(rep["duplicate"], 4)
                code, rf_again = call(
                    "POST",
                    "/api/receiver/finance/refunds/L-C01-0001/confirm",
                    {"request_id": "persist-cf-1"}, FINANCE)
                self.assertEqual(code, 200)
                self.assertEqual(rf_again, rf1)
                code, pending = call(
                    "GET",
                    "/api/receiver/finance/refunds?status=pending_refund")
                self.assertEqual(pending["refunds"], [])
                code, view = call(
                    "GET", "/api/receiver/center/devices/RCV-01")
                self.assertEqual(view["gaps"], [])
            finally:
                server2.shutdown()
                server2.server_close()


if __name__ == "__main__":
    unittest.main()
