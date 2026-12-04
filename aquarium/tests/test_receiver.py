"""Engine tests for the offline counter desks and the center reconciler.

These tests exercise the two independent state machines directly: a counter
desk never sees the center, and the center rebuilds device continuations
from possibly duplicated, out-of-order facts.
"""

import copy
import os
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))

from aquarium.engine.receiver import (          # noqa: E402
    ReceiverService, CenterLedger, CounterDesk,
    receipt_checksum,
    REFUND_PENDING, REFUND_DONE, REFUND_UNRECONCILED,
)
from aquarium.engine.program import CatalogError  # noqa: E402


def fresh_service(tmp=None):
    if tmp is None:
        return ReceiverService()
    cdir = os.path.join(tmp, "counters")
    cpath = os.path.join(tmp, "center.json")
    return ReceiverService(counter_dir=cdir, center_path=cpath)


def build_story(svc):
    """Register C01/C02 + RCV-01 and run the required two-loan story.

    Loan 1: RCV-01 lent at C01 to alice (10000c, agreed C02), returned at
    C02 with a 200c fee.  Loan 2: the same device immediately re-lent at
    C02 to bob (5000c, agreed C01), returned at C01 with a 500c fee.

    Returns the handles and the four facts in the required scrambled
    delivery order (re-borrow L2 first, previous return R1 last).
    """
    svc.register_counter("C01", "entrance")
    svc.register_counter("C02", "exit")
    svc.register_device("RCV-01", "C01", "guide receiver")
    c1, c2 = svc.desk("C01"), svc.desk("C02")

    l1, created1 = c1.lend("lend-alice-1", "RCV-01", "alice", 10000, "C02")
    r1, created_ret1 = c2.accept_return("ret-alice-1", l1["receipt"], 200)
    l2, created2 = c2.lend("lend-bob-1", "RCV-01", "bob", 5000, "C01")
    r2, created_ret2 = c1.accept_return("ret-bob-1", l2["receipt"], 500)

    c1_out = c1.outbox_view()["facts"]   # [loan L-C01-0001, return L-C02-0001]
    c2_out = c2.outbox_view()["facts"]   # [return L-C01-0001, loan L-C02-0001]
    scrambled = [
        c2_out[1],   # re-borrow L2 arrives first
        c1_out[0],   # original loan L1
        c1_out[1],   # L2's return
        c2_out[0],   # L1's previous return arrives last
    ]
    return {
        "c1": c1, "c2": c2, "l1": l1, "r1": r1, "l2": l2, "r2": r2,
        "created": (created1, created_ret1, created2, created_ret2),
        "ordered_facts": c1_out + c2_out,
        "scrambled": scrambled,
    }


def expect_error(testcase, code, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except CatalogError as exc:
        testcase.assertEqual(exc.code, code,
                             f"expected {code}, got {exc.code}: {exc.detail}")
        return exc
    raise AssertionError(f"expected CatalogError {code}")


class CounterDeskTests(unittest.TestCase):
    def test_lend_issues_independent_namespaced_number_and_checksummed_receipt(self):
        svc = fresh_service()
        svc.register_counter("C01", "entrance")
        svc.register_counter("C02", "exit")
        svc.register_device("RCV-01", "C01")
        svc.register_device("RCV-02", "C02")
        c1, c2 = svc.desk("C01"), svc.desk("C02")
        payload, created = c1.lend("r1", "RCV-01", "alice", 10000, "C01")
        self.assertTrue(created)
        self.assertEqual(payload["loan_id"], "L-C01-0001")
        receipt = payload["receipt"]
        self.assertEqual(receipt["loan_id"], "L-C01-0001")
        self.assertEqual(receipt["checksum"], receipt_checksum(
            "L-C01-0001", "RCV-01", "C01", "C01", "alice", 10000, 1))
        # another counter's loan gets its own namespaced number
        p2, _ = c2.lend("r2", "RCV-02", "bob", 500, "C02")
        self.assertEqual(p2["loan_id"], "L-C02-0001")
        # after the return at the agreed counter, C01's next loan continues
        # its own sequence with an independent number
        c1.accept_return("rr", receipt, 0)
        p3, _ = c1.lend("r3", "RCV-01", "carol", 1, "C01")
        self.assertEqual(p3["loan_id"], "L-C01-0002")

    def test_counter_can_only_lend_a_device_it_holds_and_can_lend(self):
        svc = fresh_service()
        svc.register_counter("C01")
        svc.register_counter("C02")
        svc.register_device("RCV-01", "C01")
        c1, c2 = svc.desk("C01"), svc.desk("C02")
        c1.lend("r1", "RCV-01", "alice", 100, "C02")
        expect_error(self, "device_not_lendable",
                     c1.lend, "r2", "RCV-01", "bob", 100, "C01")
        expect_error(self, "unknown_device",
                     c1.lend, "r3", "RCV-999", "bob", 100, "C01")
        # C02 has no physical copy of RCV-01 in its own books
        expect_error(self, "unknown_device",
                     c2.lend, "r4", "RCV-01", "bob", 100, "C01")
        view = c1.devices_view()
        self.assertEqual(view["devices"][0]["status"], "on_loan")
        self.assertEqual(view["devices"][0]["current_loan"], "L-C01-0001")

    def test_money_must_be_integer_cents_and_fee_within_deposit(self):
        svc = fresh_service()
        svc.register_counter("C01")
        svc.register_device("RCV-01", "C01")
        c1 = svc.desk("C01")
        for bad in (-1, 1.5, "100", True, None):
            expect_error(self, "bad_money",
                         c1.lend, f"r-{type(bad).__name__}-{str(bad)[:4]}",
                         "RCV-01", "alice", bad, "C01")
        p, _ = c1.lend("r1", "RCV-01", "alice", 1000, "C01")
        # negative / non-integer fees are malformed money
        for bad_fee in (-1, 1.0, "200"):
            expect_error(self, "bad_money",
                         c1.accept_return, f"rr-bad-{bad_fee!r}",
                         p["receipt"], bad_fee)
        # a fee above the deposit is a business refusal, not a crash
        expect_error(self, "bad_cleaning_fee",
                     c1.accept_return, "rr-too-much", p["receipt"], 1001)
        # fee exactly at the deposit is allowed (full deduction)
        slip, created = c1.accept_return("rr-ok", p["receipt"], 1000)
        self.assertTrue(created)
        self.assertEqual(slip["refundable_cents"], 0)

    def test_only_the_agreed_return_counter_accepts_the_receipt(self):
        svc = fresh_service()
        story = build_story(svc)
        receipt = story["l1"]["receipt"]
        # C01 lent it but the agreed return is C02
        expect_error(self, "wrong_return_counter",
                     story["c1"].accept_return, "rx-c1", receipt, 0)
        svc.register_counter("C03", "service")
        expect_error(self, "wrong_return_counter",
                     svc.desk("C03").accept_return, "rx-c3", receipt, 0)
        # the agreed counter already accepted it in the story
        expect_error(self, "loan_already_returned",
                     story["c2"].accept_return, "rx-c2-new", receipt, 200)

    def test_return_makes_device_available_and_immediate_relend_works(self):
        svc = fresh_service()
        svc.register_counter("C01", "entrance")
        svc.register_counter("C02", "exit")
        svc.register_device("RCV-01", "C01")
        c1, c2 = svc.desk("C01"), svc.desk("C02")
        l1, _ = c1.lend("lend-1", "RCV-01", "alice", 10000, "C02")
        # C02 has no holding of the device before the agreed return
        self.assertEqual(c2.devices_view()["devices"], [])
        c2.accept_return("ret-1", l1["receipt"], 200)
        dev = next(d for d in c2.devices_view()["devices"]
                   if d["device_id"] == "RCV-01")
        self.assertEqual(dev["status"], "available")
        self.assertIsNone(dev["current_loan"])
        # the device is immediately re-lent at the same counter
        l2, created = c2.lend("lend-2", "RCV-01", "bob", 5000, "C01")
        self.assertTrue(created)
        self.assertEqual(l2["loan_id"], "L-C02-0001")
        dev = next(d for d in c2.devices_view()["devices"]
                   if d["device_id"] == "RCV-01")
        self.assertEqual(dev["status"], "on_loan")
        self.assertEqual(dev["current_loan"], "L-C02-0001")
        # C01's independent book still shows its own original loan open;
        # offline counters do not share their state
        d1 = next(d for d in c1.devices_view()["devices"]
                   if d["device_id"] == "RCV-01")
        self.assertEqual(d1["status"], "on_loan")
        self.assertEqual(d1["current_loan"], "L-C01-0001")
        # when L2 comes back to its agreed counter C01, C01 holds it again
        c1.accept_return("ret-2", l2["receipt"], 500)
        d1 = next(d for d in c1.devices_view()["devices"]
                  if d["device_id"] == "RCV-01")
        self.assertEqual(d1["status"], "available")

    def test_request_id_retry_replays_original_and_refuses_changed_content(self):
        svc = fresh_service()
        svc.register_counter("C01")
        svc.register_device("RCV-01", "C01")
        c1 = svc.desk("C01")
        body = dict(request_id="req-1", device_id="RCV-01", payer="alice",
                    deposit_cents=10000, return_counter="C01")
        first, created = c1.lend(**body)
        self.assertTrue(created)
        replay, created2 = c1.lend(**body)
        self.assertFalse(created2)
        self.assertEqual(replay, first)
        self.assertEqual(len(c1.loans_view()["loans"]), 1)
        # same request number, different content -> refused
        changed = dict(body, deposit_cents=1)
        expect_error(self, "duplicate_request", c1.lend, **changed)
        # the request number is scoped to this counter and to one operation
        # shape: reusing a lend request id for a return is a content change
        receipt = first["receipt"]
        expect_error(self, "duplicate_request",
                     c1.accept_return, "req-1", receipt, 200)
        # the return under its own request id replays its original slip
        ret_first, rc = c1.accept_return("ret-1", receipt, 200)
        self.assertTrue(rc)
        ret_replay, rc2 = c1.accept_return("ret-1", receipt, 200)
        self.assertFalse(rc2)
        self.assertEqual(ret_replay, ret_first)
        expect_error(self, "duplicate_request",
                     c1.accept_return, "ret-1", receipt, 201)
        # request ids are independent across counters: C02 has its own
        # namespace and may process the same receipt only if it is the
        # agreed counter -- here the receipt names C01, so it is refused
        # by the counter rule rather than the request map.
        svc.register_counter("C02")
        expect_error(self, "wrong_return_counter",
                     svc.desk("C02").accept_return, "req-1", receipt, 200)

    def test_old_receipt_or_repeated_return_cannot_settle_again(self):
        svc = fresh_service()
        story = build_story(svc)
        # L1's old receipt, presented again at C02 with a fresh request id
        expect_error(self, "loan_already_returned",
                     story["c2"].accept_return, "again-l1",
                     story["l1"]["receipt"], 200)
        # L2's receipt after L2 was returned at C01 and the device is
        # available there again: still one return per loan
        expect_error(self, "loan_already_returned",
                     story["c1"].accept_return, "again-l2",
                     story["l2"]["receipt"], 500)
        # exactly four facts were ever appended (no duplicate side effects)
        self.assertEqual(len(story["c1"].outbox_view()["facts"]), 2)
        self.assertEqual(len(story["c2"].outbox_view()["facts"]), 2)

    def test_tampered_or_malformed_receipt_is_refused(self):
        svc = fresh_service()
        story = build_story(svc)
        good = story["l1"]["receipt"]
        tampered = copy.deepcopy(good)
        tampered["deposit_cents"] = 1
        expect_error(self, "bad_receipt_checksum",
                     story["c2"].accept_return, "tamper", tampered, 0)
        bad = copy.deepcopy(good)
        del bad["checksum"]
        expect_error(self, "bad_receipt",
                     story["c2"].accept_return, "malformed", bad, 0)
        expect_error(self, "bad_receipt",
                     story["c2"].accept_return, "notobj", "nope", 0)

    def test_concurrent_lends_of_one_device_never_double_lend(self):
        svc = fresh_service()
        svc.register_counter("C01")
        svc.register_device("RCV-01", "C01")
        c1 = svc.desk("C01")
        outcomes = []
        lock = threading.Lock()

        def lend(i):
            try:
                payload, created = c1.lend(
                    f"race-lend-{i}", "RCV-01", f"payer-{i}",
                    1000, "C01")
                with lock:
                    outcomes.append(("ok", created, payload["loan_id"]))
            except CatalogError as exc:
                with lock:
                    outcomes.append(("err", exc.code, None))

        threads = [threading.Thread(target=lend, args=(i,))
                   for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        oks = [o for o in outcomes if o[0] == "ok"]
        self.assertEqual(len(oks), 1)
        self.assertTrue(oks[0][1])
        self.assertEqual(oks[0][2], "L-C01-0001")
        self.assertTrue(all(o[1] == "device_not_lendable"
                             for o in outcomes if o[0] == "err"))
        self.assertEqual(c1.devices_view()["devices"][0]["status"],
                         "on_loan")

        # identical request id raced concurrently: one creation, one receipt
        outcomes2 = []

        def lend_same():
            try:
                payload, created = c1.lend(
                    "same-lend", "RCV-02", "alice", 1000, "C01")
                with lock:
                    outcomes2.append((created, payload["loan_id"]))
            except CatalogError as exc:
                with lock:
                    outcomes2.append(("err", exc.code))

        c1.add_device("RCV-02")
        threads = [threading.Thread(target=lend_same) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # RCV-02 was free; the first request creates, the rest replay the
        # same request record because they share the request id
        created_flags = [c for c, _ in outcomes2 if c is True]
        self.assertEqual(len(created_flags), 1)
        self.assertEqual({lid for _, lid in outcomes2
                          if isinstance(lid, str)}, {"L-C01-0002"})

    def test_counter_restart_keeps_books_receipts_and_replays(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc1 = fresh_service(tmp)
            build_story(svc1)
            l1 = svc1.desk("C01").loan_view("L-C01-0001")
            r1 = svc1.desk("C02").return_view("L-C01-0001")

            svc2 = fresh_service(tmp)
            c1, c2 = svc2.desk("C01"), svc2.desk("C02")
            self.assertEqual(c1.loan_view("L-C01-0001")["receipt"],
                             l1["receipt"])
            self.assertEqual(c2.return_view("L-C01-0001")["loan_id"],
                             r1["loan_id"])
            # the original lend request replays its original result
            replay, created = c1.lend(
                "lend-alice-1", "RCV-01", "alice", 10000, "C02")
            self.assertFalse(created)
            self.assertEqual(replay["loan_id"], "L-C01-0001")
            # and the original return request replays its slip
            replay_r, created_r = c2.accept_return(
                "ret-alice-1", l1["receipt"], 200)
            self.assertFalse(created_r)
            self.assertEqual(replay_r["refundable_cents"], 9800)
            # holdings survived: RCV-01 is available at C02 after R1
            self.assertEqual(
                next(d for d in c2.devices_view()["devices"]
                     if d["device_id"] == "RCV-01")["status"],
                "on_loan")  # L2 was lent at C02 in the story
            self.assertEqual(len(c1.outbox_view()["facts"]), 2)
            self.assertEqual(len(c2.outbox_view()["facts"]), 2)


class CenterReconciliationTests(unittest.TestCase):
    def test_sync_in_any_batch_order_settles_both_loans(self):
        svc = fresh_service()
        story = build_story(svc)
        rep1 = svc.sync_counter("C01")   # [loan L1, return L2]
        self.assertEqual(rep1["ingest"]["stored"], 2)
        rep2 = svc.sync_counter("C02")   # [return L1, loan L2]
        self.assertEqual(rep2["ingest"]["stored"], 2)
        view = svc.center.device_view("RCV-01")
        self.assertEqual(view["gaps"], [])
        self.assertEqual([s["status"] for s in view["chain"]],
                         ["closed", "closed"])
        rows = {r["loan_id"]: r
                for r in svc.center.finance_loans_view()["loans"]}
        self.assertEqual(rows["L-C01-0001"]["payer"], "alice")
        self.assertEqual(rows["L-C01-0001"]["deposit_cents"], 10000)
        self.assertEqual(rows["L-C01-0001"]["cleaning_fee_cents"], 200)
        self.assertEqual(rows["L-C01-0001"]["refund_status"],
                         REFUND_PENDING)
        self.assertEqual(rows["L-C01-0001"]["refund_amount_cents"], 9800)
        self.assertEqual(rows["L-C02-0001"]["payer"], "bob")
        self.assertEqual(rows["L-C02-0001"]["refund_amount_cents"], 4500)
        # syncing again is pure duplication
        again = svc.sync_counter("C01")
        self.assertEqual(again["ingest"]["duplicate"], 2)
        self.assertEqual(again["ingest"]["stored"], 0)

    def test_scrambled_delivery_shows_gaps_then_complete_continuation(self):
        svc = fresh_service()
        story = build_story(svc)
        seq = story["scrambled"]

        def codes(did="RCV-01"):
            v = svc.center.device_view(did)
            return v, [g["code"] + ":" + str(g["loan_id"]) for g in v["gaps"]]

        svc.ingest([seq[0]])   # re-borrow L2 first
        v, gaps = codes()
        self.assertEqual(v["confirmed"]["state"], "available")
        self.assertEqual(v["confirmed"]["counter"], "C01")
        self.assertIn("unplaced_loan:L-C02-0001", gaps)
        fin = {r["loan_id"]: r
               for r in svc.center.finance_loans_view()["loans"]}
        self.assertEqual(fin["L-C02-0001"]["refund_status"],
                         REFUND_UNRECONCILED)

        svc.ingest([seq[1]])   # original loan L1
        v, gaps = codes()
        self.assertEqual(v["confirmed"]["state"], "on_loan")
        self.assertEqual(v["confirmed"]["loan_id"], "L-C01-0001")
        self.assertIn("missing_return:L-C01-0001", gaps)
        self.assertIn("unplaced_loan:L-C02-0001", gaps)
        recon = svc.center.reconciliation_view()
        self.assertEqual(recon["counts"]["gap_records"], 2)

        svc.ingest([seq[2]])   # L2's own return arrives (matches L2)
        v, gaps = codes()
        # the chain is still blocked at L1's missing return
        self.assertEqual(v["confirmed"]["loan_id"], "L-C01-0001")
        self.assertIn("unplaced_loan:L-C02-0001", gaps)
        fin = {r["loan_id"]: r
               for r in svc.center.finance_loans_view()["loans"]}
        self.assertEqual(fin["L-C02-0001"]["cleaning_fee_cents"], 500)
        self.assertEqual(fin["L-C02-0001"]["refundable_cents"], 4500)
        # ...but the handoff into L2 is not confirmed, so no refund yet
        self.assertEqual(fin["L-C02-0001"]["refund_status"],
                         REFUND_UNRECONCILED)
        self.assertIsNone(fin["L-C02-0001"]["refund_id"])

        svc.ingest([seq[3]])   # the previous return R1 arrives late
        v, gaps = codes()
        self.assertEqual(gaps, [])
        self.assertEqual(v["confirmed"],
                         {"state": "available", "counter": "C01",
                          "loan_id": None, "payer": None,
                          "expected_return_counter": None})
        self.assertEqual([s["loan_id"] for s in v["chain"]],
                         ["L-C01-0001", "L-C02-0001"])
        fin = {r["loan_id"]: r
               for r in svc.center.finance_loans_view()["loans"]}
        self.assertEqual(fin["L-C01-0001"]["refund_status"], REFUND_PENDING)
        self.assertEqual(fin["L-C02-0001"]["refund_status"], REFUND_PENDING)
        recon = svc.center.reconciliation_view()
        self.assertEqual(recon["counts"]["gap_records"], 0)
        self.assertEqual(recon["counts"]["confirmed_closed_loans"], 2)
        self.assertEqual(recon["counts"]["pending_refunds"], 2)

    def test_duplicates_do_not_double_records_and_conflicts_never_overwrite(self):
        svc = fresh_service()
        story = build_story(svc)
        rep = svc.ingest(story["scrambled"] * 2)
        self.assertEqual(rep["received"], 8)
        self.assertEqual(rep["stored"], 4)
        self.assertEqual(rep["duplicate"], 4)
        self.assertEqual(len(svc.center.facts_view()["loans"]), 2)
        self.assertEqual(len(svc.center.facts_view()["returns"]), 2)

        # a late, different record for the same loan key must not overwrite
        clash = dict(story["scrambled"][1])
        clash["deposit_cents"] = 1
        rep = svc.ingest([clash])
        self.assertEqual(rep["conflict"], 1)
        row = svc.center.finance_loans_view()["loans"]
        l1 = next(r for r in row if r["loan_id"] == "L-C01-0001")
        self.assertEqual(l1["deposit_cents"], 10000)
        rejected = svc.center.facts_view()["rejected"]
        self.assertTrue(any(r["code"] == "fact_conflict" for r in rejected))

        # malformed facts are reported per item, never fatal
        rep = svc.ingest([{"kind": "loan"}, "not-a-fact",
                          {"kind": "bogus"}])
        self.assertEqual(rep["invalid"], 3)
        self.assertEqual(rep["stored"], 0)

    def test_orphan_mismatch_and_fee_gaps_block_refunds(self):
        center = CenterLedger()
        center.register_device("D1", "C01")
        # return for a loan the center has never received
        center.ingest([{"kind": "return", "loan_id": "L-C01-9999",
                        "device_id": "D1", "return_counter": "C02",
                        "cleaning_fee_cents": 0, "seq": 1}])
        v = center.device_view("D1")
        self.assertIn("orphan_return:L-C01-9999",
                      [g["code"] + ":" + g["loan_id"] for g in v["gaps"]])

        # a return at a counter different from the agreed one
        center.ingest([
            {"kind": "loan", "loan_id": "L-C01-0001", "device_id": "D1",
             "lend_counter": "C01", "return_counter": "C02",
             "payer": "alice", "deposit_cents": 100, "seq": 1},
            {"kind": "return", "loan_id": "L-C01-0001", "device_id": "D1",
             "return_counter": "C03", "cleaning_fee_cents": 10, "seq": 2},
        ])
        v = center.device_view("D1")
        self.assertIn("return_counter_mismatch:L-C01-0001",
                      [g["code"] + ":" + g["loan_id"] for g in v["gaps"]])
        expect_error(self, "refund_not_ready",
                     center.confirm_refund, "cf-x", "L-C01-0001")

        # cleaning fee above the deposit is also a gap
        center.register_device("D2", "C01")
        center.ingest([
            {"kind": "loan", "loan_id": "L-C01-0002", "device_id": "D2",
             "lend_counter": "C01", "return_counter": "C02",
             "payer": "bob", "deposit_cents": 100, "seq": 1},
            {"kind": "return", "loan_id": "L-C01-0002", "device_id": "D2",
             "return_counter": "C02", "cleaning_fee_cents": 101, "seq": 2},
        ])
        v2 = center.device_view("D2")
        self.assertIn("fee_exceeds_deposit:L-C01-0002",
                      [g["code"] + ":" + g["loan_id"] for g in v2["gaps"]])
        expect_error(self, "refund_not_ready",
                     center.confirm_refund, "cf-y", "L-C01-0002")

    def test_refund_goes_to_original_payer_and_confirms_once(self):
        svc = fresh_service()
        story = build_story(svc)
        svc.ingest(story["scrambled"])
        rf1, created = svc.center.confirm_refund("cf-alice", "L-C01-0001")
        self.assertTrue(created)
        self.assertEqual(rf1["payer"], "alice")
        self.assertEqual(rf1["amount_cents"], 9800)
        self.assertEqual(rf1["status"], REFUND_DONE)
        # same request id replays the exact confirmation
        replay, created2 = svc.center.confirm_refund("cf-alice", "L-C01-0001")
        self.assertFalse(created2)
        self.assertEqual(replay, rf1)
        # a different request id for the same loan still yields one refund
        again, created3 = svc.center.confirm_refund("cf-alice-2",
                                                      "L-C01-0001")
        self.assertFalse(created3)
        self.assertEqual(again["status"], REFUND_DONE)
        self.assertEqual(len(svc.center.refunds_view()["refunds"]), 2)
        # request id reused for another loan is a conflict
        expect_error(self, "duplicate_request",
                     svc.center.confirm_refund, "cf-alice", "L-C02-0001")
        rf2, _ = svc.center.confirm_refund("cf-bob", "L-C02-0001")
        self.assertEqual(rf2["payer"], "bob")
        self.assertEqual(rf2["amount_cents"], 4500)
        done = svc.center.refunds_view(status=REFUND_DONE)["refunds"]
        self.assertEqual({r["loan_id"] for r in done},
                         {"L-C01-0001", "L-C02-0001"})
        self.assertEqual(sum(r["amount_cents"] for r in done), 14300)

    def test_concurrent_refund_confirms_have_exactly_one_winner(self):
        svc = fresh_service()
        story = build_story(svc)
        svc.ingest(story["scrambled"])
        results = []
        lock = threading.Lock()

        def confirm(rid, lid):
            payload, created = svc.center.confirm_refund(rid, lid)
            with lock:
                results.append((rid, created, payload["status"],
                                payload["amount_cents"]))

        # distinct request ids racing on loan 1
        threads = [threading.Thread(
            target=confirm, args=(f"race-{i}", "L-C01-0001"))
            for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for _, created, _, _ in results if created), 1)
        self.assertTrue(all(st == REFUND_DONE for _, _, st, _ in results))
        self.assertTrue(all(amt == 9800 for _, _, _, amt in results))

        # the same request id raced concurrently replays one response
        results2 = []

        def confirm_same():
            payload, created = svc.center.confirm_refund(
                "same-cf", "L-C02-0001")
            with lock:
                results2.append((created, payload))

        threads = [threading.Thread(target=confirm_same) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for created, _ in results2 if created), 1)
        self.assertEqual(len({p["refund_id"] for _, p in results2}), 1)
        self.assertEqual(len(svc.center.refunds_view()["refunds"]), 2)

    def test_center_restart_and_redelivery_keep_confirmed_refunds(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc1 = fresh_service(tmp)
            story = build_story(svc1)
            svc1.ingest(story["scrambled"])
            rf1, _ = svc1.center.confirm_refund("cf-1", "L-C01-0001")
            rf2, _ = svc1.center.confirm_refund("cf-2", "L-C02-0001")

            svc2 = fresh_service(tmp)
            refunds = {r["loan_id"]: r
                       for r in svc2.center.refunds_view()["refunds"]}
            self.assertEqual(refunds["L-C01-0001"]["status"], REFUND_DONE)
            self.assertEqual(refunds["L-C02-0001"]["status"], REFUND_DONE)
            # re-receiving the old scrambled upload changes nothing
            rep = svc2.ingest(story["scrambled"])
            self.assertEqual(rep["duplicate"], 4)
            fin = {r["loan_id"]: r
                   for r in svc2.center.finance_loans_view()["loans"]}
            self.assertEqual(fin["L-C01-0001"]["refund_status"], REFUND_DONE)
            self.assertEqual(fin["L-C02-0001"]["refund_status"], REFUND_DONE)
            # the finance request replay survives too
            replay, created = svc2.center.confirm_refund(
                "cf-1", "L-C01-0001")
            self.assertFalse(created)
            self.assertEqual(replay, rf1)
            # a brand new confirmation request cannot reopen a refund
            again, created2 = svc2.center.confirm_refund(
                "cf-new", "L-C02-0001")
            self.assertFalse(created2)
            self.assertEqual(again["status"], REFUND_DONE)
            self.assertEqual(
                svc2.center.refunds_view(status=REFUND_PENDING)["refunds"],
                [])
            self.assertEqual(rf2["amount_cents"], 4500)

    def test_concurrent_ingest_and_queries_keep_invariants(self):
        svc = fresh_service()
        story = build_story(svc)
        errors = []

        def uploader():
            try:
                for _ in range(5):
                    svc.ingest(story["scrambled"])
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        def querier():
            try:
                for _ in range(20):
                    svc.center.devices_view()
                    svc.center.reconciliation_view()
                    svc.center.finance_loans_view()
                    svc.center.refunds_view()
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=uploader) for _ in range(4)] + \
                  [threading.Thread(target=querier) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        facts = svc.center.facts_view()
        self.assertEqual(len(facts["loans"]), 2)
        self.assertEqual(len(facts["returns"]), 2)
        svc.ingest(story["scrambled"])
        svc.center.confirm_refund("a", "L-C01-0001")
        svc.center.confirm_refund("b", "L-C02-0001")
        done = svc.center.refunds_view(status=REFUND_DONE)["refunds"]
        self.assertEqual(len(done), 2)


if __name__ == "__main__":
    unittest.main()
