"""Demo: offline cross-counter receiver loans + out-of-order reconciliation.

Run (from the repository root):

    python3 -I aquarium/tools/demo_receiver.py

The script starts the real stdlib HTTP backend on an ephemeral port with
durable state in a temporary directory and drives every step through the
JSON API (no in-process shortcuts).  It tells the required story with the
same device ``RCV-01``:

1. staff registers counters C01 (entrance) and C02 (exit) and the device
   with its starting counter C01;
2. while the counters are offline, C01 lends RCV-01 to **alice** for
   10000 cents with agreed return C02; the request id is retried and a
   changed-content reuse is refused;
3. C02 accepts the portable receipt, deducts a 200-cent cleaning fee and
   returns a slip (refundable 9800); other counters cannot accept it and the
   old receipt cannot be settled twice;
4. C02 immediately re-lends the same device to **bob** for 5000 cents with
   agreed return C01; C01's independent books still show Alice's loan open;
5. C01 accepts Bob's receipt with a 500-cent fee (refundable 4500);
6. after networking returns, the four facts are uploaded in scrambled
   order -- re-borrow L2 first, Alice's previous return R1 last -- and the
   center is queried after each arrival to show the gap records closing;
7. duplicate redelivery changes nothing; finance confirms the two simulated
   refunds to the original payers (9800 to alice, 4500 to bob), each once;
8. the server is restarted from the same durable files: refunds stay
   confirmed, counter request replays return the original results and the
   old scrambled upload is all duplicates.

Every step is asserted; the script exits non-zero on any broken invariant.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(HERE))

from aquarium.server import build_server          # noqa: E402

CURATOR = {"X-Role": "curator"}
FINANCE = {"X-Role": "finance"}


def show(label, value):
    print(f"\n=== {label}")
    print(json.dumps(value, sort_keys=True, indent=1, ensure_ascii=False))


class Client:
    def __init__(self, port):
        self.port = port

    def call(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data,
            method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as fh:
                return fh.status, json.loads(fh.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body, headers=None):
        return self.call("POST", path, body, headers)

    def expect_refusal(self, label, method, path, body=None, headers=None,
                       status=None, error=None):
        code, payload = self.call(method, path, body, headers)
        print(f"  refusal [{label}] -> HTTP {code} "
              f"{payload.get('error')}")
        if status is not None:
            assert code == status, (label, status, payload)
        if error is not None:
            assert payload.get("error") == error, (label, error, payload)
        return code, payload


def start_server(tmp):
    cdir = os.path.join(tmp, "receiver_counters")
    cpath = os.path.join(tmp, "receiver_center.json")
    server, _ = build_server(port=0, artifacts_dir="",
                             receiver_counter_dir=cdir,
                             receiver_center_path=cpath)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, cdir, cpath


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    tmp = tempfile.mkdtemp(prefix="aquarium-receiver-demo-")
    print(f"state directory: {tmp}")
    server, cdir, cpath = start_server(tmp)
    port = server.server_address[1]
    cli = Client(port)
    scrambled = None
    rf1 = rf2 = l1_replay = r1_replay = None
    try:
        code, health = cli.get("/api/health")
        assert code == 200 and health["receiver_loans"], health
        print(f"backend healthy on http://127.0.0.1:{port}")

        # 1. staff registers counters and the device + its starting counter
        assert cli.post("/api/receiver/counters",
                        {"counter_id": "C01", "name": "入口- entrance"},
                        CURATOR)[0] == 201
        assert cli.post("/api/receiver/counters",
                        {"counter_id": "C02", "name": "出口- exit"},
                        CURATOR)[0] == 201
        code, reg = cli.post("/api/receiver/devices", {
            "device_id": "RCV-01", "starting_counter": "C01",
            "name": "aquarium guide receiver"}, CURATOR)
        assert code == 201, reg
        show("registered RCV-01 at C01", reg)

        # 2. offline lend at C01 to alice
        lend1 = {"request_id": "lend-alice-1", "device_id": "RCV-01",
                 "payer": "alice", "deposit_cents": 10000,
                 "return_counter": "C02"}
        code, l1 = cli.post("/api/receiver/counters/C01/lend", lend1)
        assert code == 201, l1
        show("C01 lends RCV-01 to alice (deposit 10000c, return C02)", l1)
        assert l1["loan_id"] == "L-C01-0001"
        receipt1 = l1["receipt"]

        code, l1_replay = cli.post(
            "/api/receiver/counters/C01/lend", lend1)
        assert code == 200 and l1_replay == l1
        print("  retry of lend-alice-1 returns the identical receipt (200)")
        cli.expect_refusal(
            "same request id, changed deposit", "POST",
            "/api/receiver/counters/C01/lend",
            dict(lend1, deposit_cents=1),
            status=409, error="duplicate_request")

        # 3. offline return at the agreed counter C02
        ret1 = {"request_id": "ret-alice-1", "receipt": receipt1,
                "cleaning_fee_cents": 200}
        code, r1 = cli.post("/api/receiver/counters/C02/return", ret1)
        assert code == 201, r1
        show("C02 accepts alice's receipt, cleaning fee 200c", r1)
        assert r1["refundable_cents"] == 9800

        cli.expect_refusal(
            "C01 is not the agreed return counter", "POST",
            "/api/receiver/counters/C01/return",
            {"request_id": "ret-wrong-counter", "receipt": receipt1,
             "cleaning_fee_cents": 0},
            status=409, error="wrong_return_counter")
        cli.expect_refusal(
            "old receipt settled again at C02", "POST",
            "/api/receiver/counters/C02/return",
            {"request_id": "ret-alice-repeat", "receipt": receipt1,
             "cleaning_fee_cents": 200},
            status=409, error="loan_already_returned")
        code, r1_replay = cli.post(
            "/api/receiver/counters/C02/return", ret1)
        assert code == 200 and r1_replay == r1
        print("  retry of ret-alice-1 returns the identical return slip (200)")

        # 4. immediate re-borrow at C02 to bob
        lend2 = {"request_id": "lend-bob-1", "device_id": "RCV-01",
                 "payer": "bob", "deposit_cents": 5000,
                 "return_counter": "C01"}
        code, l2 = cli.post("/api/receiver/counters/C02/lend", lend2)
        assert code == 201, l2
        show("C02 immediately re-lends RCV-01 to bob (5000c, return C01)",
             l2)
        assert l2["loan_id"] == "L-C02-0001"
        receipt2 = l2["receipt"]

        code, c01 = cli.get("/api/receiver/counters/C01")
        code, c02 = cli.get("/api/receiver/counters/C02")
        show("independent counter views while offline",
             {"C01": c01["devices"], "C02": c02["devices"]})
        d01 = next(d for d in c01["devices"] if d["device_id"] == "RCV-01")
        d02 = next(d for d in c02["devices"] if d["device_id"] == "RCV-01")
        assert d01 == {"device_id": "RCV-01",
                       "name": "aquarium guide receiver",
                       "status": "on_loan", "current_loan": "L-C01-0001"}
        assert d02["status"] == "on_loan" and \
            d02["current_loan"] == "L-C02-0001"
        cli.expect_refusal(
            "C01 cannot lend a device its books still show out", "POST",
            "/api/receiver/counters/C01/lend",
            {"request_id": "lend-stuck", "device_id": "RCV-01",
             "payer": "carol", "deposit_cents": 100,
             "return_counter": "C01"},
            status=409, error="device_not_lendable")

        # 5. bob returns at the agreed counter C01
        ret2 = {"request_id": "ret-bob-1", "receipt": receipt2,
                "cleaning_fee_cents": 500}
        code, r2 = cli.post("/api/receiver/counters/C01/return", ret2)
        assert code == 201, r2
        show("C01 accepts bob's receipt, cleaning fee 500c", r2)
        assert r2["refundable_cents"] == 4500

        # 6. networking: collect the real counter fact logs and scramble
        code, c1box = cli.get("/api/receiver/counters/C01/outbox")
        code, c2box = cli.get("/api/receiver/counters/C02/outbox")
        c1f, c2f = c1box["facts"], c2box["facts"]
        scrambled = [c2f[1], c1f[0], c1f[1], c2f[0]]
        show("scrambled uplink order (L2 loan, L1 loan, L2 return, L1 return)",
             [f"{f['kind']}:{f['loan_id']}" for f in scrambled])

        for i, fact in enumerate(scrambled):
            code, rep = cli.post("/api/receiver/center/ingest",
                                 {"facts": [fact]})
            assert code == 200, rep
            code, view = cli.get(
                "/api/receiver/center/devices/RCV-01")
            gap_summary = [f"{g['code']}:{g['loan_id']}"
                            for g in view["gaps"]]
            print(f"\n  ingest #{i + 1} {fact['kind']} {fact['loan_id']} "
                  f"-> confirmed={view['confirmed']['state']}"
                  f"/{view['confirmed'].get('loan_id')} "
                  f"gaps={gap_summary}")

        code, recon = cli.get("/api/receiver/center/reconciliation")
        show("center reconciliation after the full scrambled delivery", recon)
        assert recon["counts"]["gap_records"] == 0
        assert recon["counts"]["confirmed_closed_loans"] == 2

        code, fin = cli.get("/api/receiver/finance/loans")
        show("finance: every deposit, deduction and refund state", fin)
        rows = {r["loan_id"]: r for r in fin["loans"]}
        assert rows["L-C01-0001"]["payer"] == "alice"
        assert rows["L-C01-0001"]["deposit_cents"] == 10000
        assert rows["L-C01-0001"]["cleaning_fee_cents"] == 200
        assert rows["L-C01-0001"]["refund_status"] == "pending_refund"
        assert rows["L-C01-0001"]["refund_amount_cents"] == 9800
        assert rows["L-C02-0001"]["payer"] == "bob"
        assert rows["L-C02-0001"]["deposit_cents"] == 5000
        assert rows["L-C02-0001"]["cleaning_fee_cents"] == 500
        assert rows["L-C02-0001"]["refund_status"] == "pending_refund"
        assert rows["L-C02-0001"]["refund_amount_cents"] == 4500

        code, dup = cli.post("/api/receiver/center/ingest",
                             {"facts": scrambled * 2})
        assert code == 200 and dup["stored"] == 0 and dup["duplicate"] == 8
        print("\n  re-sending the whole scrambled batch twice: "
              f"duplicates={dup['duplicate']}, stored={dup['stored']}")

        # 7. finance confirms the simulated refunds
        code, rf1 = cli.post(
            "/api/receiver/finance/refunds/L-C01-0001/confirm",
            {"request_id": "cf-alice"}, FINANCE)
        assert code == 201, rf1
        code, rf1_rep = cli.post(
            "/api/receiver/finance/refunds/L-C01-0001/confirm",
            {"request_id": "cf-alice"}, FINANCE)
        assert code == 200 and rf1_rep == rf1
        code, rf2 = cli.post(
            "/api/receiver/finance/refunds/L-C02-0001/confirm",
            {"request_id": "cf-bob"}, FINANCE)
        assert code == 201, rf2
        show("confirmed simulated refunds", [rf1, rf2])
        assert rf1["payer"] == "alice" and rf1["amount_cents"] == 9800
        assert rf2["payer"] == "bob" and rf2["amount_cents"] == 4500
        cli.expect_refusal(
            "refund confirmation needs the finance role", "POST",
            "/api/receiver/finance/refunds/L-C01-0001/confirm",
            {"request_id": "cf-no-role"},
            status=403, error="forbidden_role")

        # 8. restart the backend from the same durable state
        print("\n=== restarting the backend with the same state files")
        server.shutdown()
        server.server_close()
        server, _, _ = start_server(tmp)
        port = server.server_address[1]
        cli = Client(port)

        code, refunds = cli.get("/api/receiver/finance/refunds")
        by_loan = {r["loan_id"]: r for r in refunds["refunds"]}
        show("refunds after restart", refunds)
        assert by_loan["L-C01-0001"]["status"] == "refunded"
        assert by_loan["L-C02-0001"]["status"] == "refunded"
        assert by_loan["L-C01-0001"]["amount_cents"] == 9800
        assert by_loan["L-C02-0001"]["amount_cents"] == 4500

        code, replay_lend = cli.post(
            "/api/receiver/counters/C01/lend", lend1)
        assert code == 200 and replay_lend == l1
        code, replay_ret = cli.post(
            "/api/receiver/counters/C02/return", ret1)
        assert code == 200 and replay_ret == r1
        print("  counter request replays after restart return the original "
              "receipt and slip")

        code, redeliver = cli.post("/api/receiver/center/ingest",
                                    {"facts": scrambled})
        assert code == 200 and redeliver["duplicate"] == 4
        code, rf_after = cli.post(
            "/api/receiver/finance/refunds/L-C01-0001/confirm",
            {"request_id": "cf-alice"}, FINANCE)
        assert code == 200 and rf_after == rf1
        code, pending = cli.get(
            "/api/receiver/finance/refunds?status=pending_refund")
        assert pending["refunds"] == []
        code, view = cli.get("/api/receiver/center/devices/RCV-01")
        assert view["gaps"] == []
        print("  old scrambled upload re-received after restart: all "
              "duplicates; confirmed refunds stay refunded; chain complete")

        show("final device state", cli.get(
            "/api/receiver/center/devices/RCV-01")[1])
        print("\ndemo_receiver: all assertions passed "
              "(cross-counter offline return + immediate re-borrow, "
              "scrambled reconciliation, two payers settled, restart durable)")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
