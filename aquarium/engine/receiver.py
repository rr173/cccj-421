"""Guide-receiver loans, offline counter books and center reconciliation.

This module adds the visitor guide-receiver service to the aquarium back
office.  It is deliberately built as **two independent state machines**
that only meet through an explicit uplink:

* :class:`CounterDesk` is the durable book of **one** counter (entrance or
  exit).  It only knows the devices physically held at that counter and the
  borrow/return facts it has itself observed -- including a return accepted
  against the visitor's portable, checksummed receipt.  A lend/return call
  never reads the center or another counter.  Every lend/return request is
  idempotent by ``request_id``: the identical content replays the original
  result, reused with changed content is refused.
* :class:`CenterLedger` is the online reconciliation center.  It receives
  immutable facts (loan and return records) that may be duplicated, repeated
  or delivered out of order -- a re-borrow can arrive before the previous
  return.  It rebuilds, per device, the longest confirmed handoff continuation
  starting from the staff-registered starting counter and reports the gaps.
  A refund is created only for a return that matches its original loan **and**
  sits inside that confirmed continuation.  Refunds are paid to the original
  payer for ``deposit - cleaning_fee`` and each loan is confirmed at most once.
* :class:`ReceiverService` registers counters/devices and provides the only
  bridge (``sync_counter`` / ``ingest``) between the two worlds.

Everything is deterministic (no wall clock, no randomness) and every store is
an atomically replaced JSON snapshot, so a restart keeps successful
borrows/returns, receipts, request replays, reconciled history and confirmed
refunds.
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading

from .hashing import token16
from .program import CatalogError

STATE_FORMAT = 1

COUNTER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
LOAN_ID_RE = re.compile(r"^L-[A-Za-z0-9_-]{1,32}-\d{4,}$")
REQUEST_ID_MAX = 128
PAYER_MAX = 128

OP_LEND = "lend"
OP_RETURN = "return"

DEVICE_AVAILABLE = "available"
DEVICE_ON_LOAN = "on_loan"

FACT_LOAN = "loan"
FACT_RETURN = "return"

REFUND_PENDING = "pending_refund"
REFUND_DONE = "refunded"
REFUND_UNRECONCILED = "awaiting_reconciliation"

# reconciliation gap codes
GAP_MISSING_RETURN = "missing_return"
GAP_MISMATCH = "return_counter_mismatch"
GAP_FEE_TOO_HIGH = "fee_exceeds_deposit"
GAP_UNPLACED = "unplaced_loan"
GAP_ORPHAN_RETURN = "orphan_return"
GAP_AMBIGUOUS = "ambiguous_handoff"

RECEIPT_DOMAIN = "aq-receiver-receipt-v1"
SLIP_DOMAIN = "aq-receiver-return-slip-v1"


def _is_int(value):
    # ``bool`` is a subclass of int; money must be a real JSON integer.
    return type(value) is int


def clean_request_id(request_id):
    if not isinstance(request_id, str) or not request_id.strip():
        raise CatalogError("bad_request", {"field": "request_id"}, status=400)
    rid = request_id.strip()
    if len(rid) > REQUEST_ID_MAX:
        raise CatalogError("bad_request",
                           {"field": "request_id", "why": "too long"},
                           status=400)
    return rid


def clean_payer(payer):
    if not isinstance(payer, str) or not payer.strip():
        raise CatalogError("bad_payer",
                           {"field": "payer",
                            "why": "non-empty payer identity required"},
                           status=400)
    payer = payer.strip()
    if len(payer) > PAYER_MAX:
        raise CatalogError("bad_payer", {"field": "payer", "why": "too long"},
                           status=400)
    return payer


def clean_money(value, field):
    if not _is_int(value) or value < 0:
        raise CatalogError("bad_money",
                           {"field": field,
                            "why": "non-negative integer cents required",
                            "value": value}, status=400)
    return value


def clean_counter_id(cid):
    if not isinstance(cid, str) or not COUNTER_ID_RE.match(cid):
        raise CatalogError("bad_counter", {"counter_id": cid}, status=400)
    return cid


def clean_device_id(did):
    if not isinstance(did, str) or not DEVICE_ID_RE.match(did):
        raise CatalogError("bad_device", {"device_id": did}, status=400)
    return did


def receipt_checksum(loan_id, device_id, lend_counter, return_counter,
                    payer, deposit_cents, seq):
    return token16(RECEIPT_DOMAIN, loan_id, device_id, lend_counter,
                   return_counter, payer, deposit_cents, seq)


def slip_checksum(loan_id, device_id, return_counter, fee, deposit,
                  refundable, seq):
    return token16(SLIP_DOMAIN, loan_id, device_id, return_counter, fee,
                   deposit, refundable, seq)


def make_receipt(loan_id, device_id, lend_counter, return_counter, payer,
                 deposit_cents, seq):
    receipt = {
        "loan_id": loan_id,
        "device_id": device_id,
        "lend_counter": lend_counter,
        "return_counter": return_counter,
        "payer": payer,
        "deposit_cents": deposit_cents,
        "seq": seq,
    }
    receipt["checksum"] = receipt_checksum(
        loan_id, device_id, lend_counter, return_counter, payer,
        deposit_cents, seq)
    return receipt


def verify_receipt(receipt):
    """Validate a carried receipt and return its canonical core fields.

    Counter staff and receipts are trusted in the simulation, but the
    checksum still makes receipt acceptance concrete and rejects tampered
    or malformed slips instead of trusting arbitrary JSON.
    """
    if not isinstance(receipt, dict):
        raise CatalogError("bad_receipt",
                           {"why": "receipt object required"}, status=400)
    required = ("loan_id", "device_id", "lend_counter", "return_counter",
                "payer", "deposit_cents", "seq", "checksum")
    missing = [k for k in required if k not in receipt]
    if missing:
        raise CatalogError("bad_receipt", {"missing": missing}, status=400)
    loan_id = receipt["loan_id"]
    device_id = receipt["device_id"]
    lend_counter = receipt["lend_counter"]
    return_counter = receipt["return_counter"]
    payer = receipt["payer"]
    deposit = receipt["deposit_cents"]
    seq = receipt["seq"]
    checksum = receipt["checksum"]
    if not isinstance(loan_id, str) or not loan_id or \
            not isinstance(device_id, str) or not device_id or \
            not isinstance(lend_counter, str) or not lend_counter or \
            not isinstance(return_counter, str) or not return_counter or \
            not isinstance(payer, str) or not payer.strip() or \
            not _is_int(deposit) or deposit < 0 or \
            not _is_int(seq) or seq < 1 or \
            not isinstance(checksum, str):
        raise CatalogError("bad_receipt",
                           {"why": "receipt fields have bad types/ranges"},
                           status=400)
    expected = receipt_checksum(loan_id, device_id, lend_counter,
                                return_counter, payer.strip(), deposit, seq)
    if checksum != expected:
        raise CatalogError("bad_receipt_checksum",
                           {"loan_id": loan_id}, status=400)
    return {
        "loan_id": loan_id,
        "device_id": device_id,
        "lend_counter": lend_counter,
        "return_counter": return_counter,
        "payer": payer.strip(),
        "deposit_cents": deposit,
        "seq": seq,
    }


def empty_counter_state(counter_id, name):
    return {
        "format": STATE_FORMAT,
        "counter_id": counter_id,
        "name": name,
        "seq": 0,            # committed-operation sequence (fact ordering)
        "loan_seq": 0,       # per-counter loan numbering
        "devices": {},       # device_id -> local holding record
        "loans": {},         # loan_id -> loan record originated here
        "returns": {},       # loan_id -> return record accepted here
        "requests": {},      # request_id -> {op, canonical, response}
        "outbox": [],        # append-only facts to upload to the center
    }


def empty_center_state():
    return {
        "format": STATE_FORMAT,
        "device_seq": 0,
        "counters": {},       # counter_id -> {counter_id, name}
        "devices": {},        # device_id -> {device_id, starting_counter, name}
        "loans": {},           # loan_id -> canonical loan fact (first write wins)
        "returns": {},         # loan_id -> canonical return fact
        "refunds": {},         # loan_id -> refund record
        "refund_requests": {},  # finance confirm request_id -> replay record
        "refund_seq": 0,
        "ingest_log": [],      # one entry per processed uploaded fact
        "rejected": [],        # facts refused on conflict / malformed content
    }


class CounterDesk:
    """The offline books of exactly one counter.

    The desk has no reference to the center or to any other counter.  A
    device enters its holdings either by staff registration (starting
    counter) or by a return accepted against a carried receipt; it leaves
    the available set while one of its loans is open on this desk.
    """

    def __init__(self, counter_id, name=None, path=None):
        self.counter_id = clean_counter_id(counter_id)
        self.path = path
        self._lock = threading.RLock()
        self.data = empty_counter_state(self.counter_id, name or self.counter_id)
        if path and os.path.exists(path):
            self._load()

    # -- persistence ------------------------------------------------------
    def _load(self):
        with open(self.path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("format") != STATE_FORMAT \
                or data.get("counter_id") != self.counter_id:
            raise CatalogError("bad_state_file", {"path": self.path})
        self.data = data

    def save(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, self.path)

    # -- local holdings ---------------------------------------------------
    def add_device(self, device_id, name=None):
        """Staff registration places a device at this (starting) counter."""
        with self._lock:
            did = clean_device_id(device_id)
            dev = self.data["devices"].get(did)
            if dev is None:
                dev = {"device_id": did, "name": name,
                       "status": DEVICE_AVAILABLE, "loan_id": None,
                       "updated_seq": 0}
                self.data["devices"][did] = dev
            elif name:
                dev["name"] = name
            self.save()
            return copy.deepcopy(dev)

    # -- request replay ---------------------------------------------------
    def _replay(self, prev, canonical, request_id):
        if prev.get("canonical") == canonical:
            return copy.deepcopy(prev["response"]), False
        raise CatalogError(
            "duplicate_request",
            {"request_id": request_id,
             "why": "same request id reused with different content",
             "previous_op": prev.get("op")}, status=409)

    # -- borrow (offline) -------------------------------------------------
    def lend(self, request_id, device_id, payer, deposit_cents,
             return_counter):
        """Lend one held, available device; return (receipt_payload, created)."""
        with self._lock:
            rid = clean_request_id(request_id)
            payer = clean_payer(payer)
            deposit = clean_money(deposit_cents, "deposit_cents")
            did = clean_device_id(device_id)
            agreed = clean_counter_id(return_counter)

            canonical = {"op": OP_LEND, "device_id": did, "payer": payer,
                         "deposit_cents": deposit, "return_counter": agreed}
            prev = self.data["requests"].get(rid)
            if prev is not None:
                return self._replay(prev, canonical, rid)

            dev = self.data["devices"].get(did)
            if dev is None:
                raise CatalogError(
                    "unknown_device",
                    {"device_id": did, "counter": self.counter_id,
                     "why": "this counter never holds the device"},
                    status=404)
            if dev["status"] != DEVICE_AVAILABLE:
                raise CatalogError(
                    "device_not_lendable",
                    {"device_id": did, "counter": self.counter_id,
                     "status": dev["status"], "loan_id": dev.get("loan_id"),
                     "why": "the device is already out on a loan here"},
                    status=409)

            self.data["loan_seq"] += 1
            self.data["seq"] += 1
            seq = self.data["seq"]
            loan_id = f"L-{self.counter_id}-{self.data['loan_seq']:04d}"
            receipt = make_receipt(loan_id, did, self.counter_id, agreed,
                                   payer, deposit, seq)
            loan = {
                "loan_id": loan_id,
                "device_id": did,
                "lend_counter": self.counter_id,
                "return_counter": agreed,
                "payer": payer,
                "deposit_cents": deposit,
                "request_id": rid,
                "seq": seq,
                "receipt": copy.deepcopy(receipt),
            }
            self.data["loans"][loan_id] = loan
            dev["status"] = DEVICE_ON_LOAN
            dev["loan_id"] = loan_id
            dev["updated_seq"] = seq

            fact = {
                "kind": FACT_LOAN,
                "loan_id": loan_id,
                "device_id": did,
                "lend_counter": self.counter_id,
                "return_counter": agreed,
                "payer": payer,
                "deposit_cents": deposit,
                "request_id": rid,
                "seq": seq,
            }
            self.data["outbox"].append(fact)

            payload = {
                "loan_id": loan_id,
                "device_id": did,
                "receipt": receipt,
                "payer": payer,
                "deposit_cents": deposit,
                "lend_counter": self.counter_id,
                "return_counter": agreed,
                "currency": "CNY",
                "deposit_unit": "cents",
            }
            self.data["requests"][rid] = {
                "op": OP_LEND, "canonical": canonical,
                "response": copy.deepcopy(payload)}
            self.save()
            return copy.deepcopy(payload), True

    # -- return against the carried receipt (offline) ---------------------
    def accept_return(self, request_id, receipt, cleaning_fee_cents):
        """Accept a receipt at its agreed counter; return (slip_payload, created)."""
        with self._lock:
            rid = clean_request_id(request_id)
            fee = clean_money(cleaning_fee_cents, "cleaning_fee_cents")
            core = verify_receipt(receipt)
            if fee > core["deposit_cents"]:
                raise CatalogError(
                    "bad_cleaning_fee",
                    {"cleaning_fee_cents": fee,
                     "deposit_cents": core["deposit_cents"],
                     "why": "cleaning fee must be between 0 and the deposit"},
                    status=400)

            canonical = {"op": OP_RETURN,
                         "cleaning_fee_cents": fee,
                         "receipt": copy.deepcopy(receipt)}
            prev = self.data["requests"].get(rid)
            if prev is not None:
                return self._replay(prev, canonical, rid)

            # Only the counter named on the receipt may accept this return.
            if core["return_counter"] != self.counter_id:
                raise CatalogError(
                    "wrong_return_counter",
                    {"loan_id": core["loan_id"],
                     "expected_counter": core["return_counter"],
                     "accepted_counter": self.counter_id,
                     "why": "the receipt names another agreed return counter"},
                    status=409)

            loan_id = core["loan_id"]
            prior = self.data["returns"].get(loan_id)
            if prior is not None:
                # Old receipt / repeated operation after the device was
                # already returned (and possibly re-lent): never again.
                raise CatalogError(
                    "loan_already_returned",
                    {"loan_id": loan_id,
                     "return_request_id": prior.get("request_id"),
                     "accepted_counter": self.counter_id}, status=409)

            self.data["seq"] += 1
            seq = self.data["seq"]
            refundable = core["deposit_cents"] - fee
            slip = {
                "loan_id": loan_id,
                "device_id": core["device_id"],
                "lend_counter": core["lend_counter"],
                "return_counter": self.counter_id,
                "payer": core["payer"],
                "deposit_cents": core["deposit_cents"],
                "cleaning_fee_cents": fee,
                "refundable_cents": refundable,
                "seq": seq,
            }
            slip["checksum"] = slip_checksum(
                loan_id, core["device_id"], self.counter_id, fee,
                core["deposit_cents"], refundable, seq)

            record = dict(slip)
            record["request_id"] = rid
            record["receipt"] = copy.deepcopy(receipt)
            self.data["returns"][loan_id] = record

            did = core["device_id"]
            dev = self.data["devices"].get(did)
            if dev is None:
                dev = {"device_id": did, "name": None}
                self.data["devices"][did] = dev
            dev["status"] = DEVICE_AVAILABLE
            dev["loan_id"] = None
            dev["updated_seq"] = seq

            fact = {
                "kind": FACT_RETURN,
                "loan_id": loan_id,
                "device_id": did,
                "return_counter": self.counter_id,
                "cleaning_fee_cents": fee,
                "request_id": rid,
                "seq": seq,
            }
            self.data["outbox"].append(fact)

            payload = {
                "loan_id": loan_id,
                "device_id": did,
                "return_slip": slip,
                "payer": core["payer"],
                "deposit_cents": core["deposit_cents"],
                "cleaning_fee_cents": fee,
                "refundable_cents": refundable,
                "return_counter": self.counter_id,
                "currency": "CNY",
                "money_unit": "cents",
            }
            self.data["requests"][rid] = {
                "op": OP_RETURN, "canonical": canonical,
                "response": copy.deepcopy(payload)}
            self.save()
            return copy.deepcopy(payload), True

    # -- views ------------------------------------------------------------
    def _device_view(self, dev):
        return {"device_id": dev["device_id"], "name": dev.get("name"),
                "status": dev["status"], "current_loan": dev.get("loan_id")}

    def view(self):
        with self._lock:
            return {
                "counter_id": self.counter_id,
                "name": self.data["name"],
                "devices": [self._device_view(d)
                            for d in sorted(self.data["devices"].values(),
                                            key=lambda d: d["device_id"])],
                "loans_originated": len(self.data["loans"]),
                "returns_accepted": len(self.data["returns"]),
                "outbox_facts": len(self.data["outbox"]),
                "request_records": len(self.data["requests"]),
            }

    def devices_view(self):
        with self._lock:
            return {"counter_id": self.counter_id,
                    "devices": [self._device_view(d)
                                for d in sorted(self.data["devices"].values(),
                                                key=lambda d: d["device_id"])]}

    def loans_view(self):
        with self._lock:
            return {"counter_id": self.counter_id,
                    "loans": [copy.deepcopy(self.data["loans"][lid])
                              for lid in sorted(self.data["loans"],
                                                key=lambda x:
                                                self.data["loans"][x]["seq"])]}

    def loan_view(self, loan_id):
        with self._lock:
            loan = self.data["loans"].get(loan_id)
            if loan is None:
                raise CatalogError("unknown_loan",
                                   {"loan_id": loan_id,
                                    "counter": self.counter_id}, status=404)
            return copy.deepcopy(loan)

    def returns_view(self):
        with self._lock:
            return {"counter_id": self.counter_id,
                    "returns": [copy.deepcopy(self.data["returns"][lid])
                                for lid in sorted(self.data["returns"],
                                                  key=lambda x:
                                                  self.data["returns"][x]["seq"])]}

    def return_view(self, loan_id):
        with self._lock:
            ret = self.data["returns"].get(loan_id)
            if ret is None:
                raise CatalogError("unknown_return",
                                   {"loan_id": loan_id,
                                    "counter": self.counter_id}, status=404)
            return copy.deepcopy(ret)

    def outbox_view(self):
        with self._lock:
            return {"counter_id": self.counter_id,
                    "facts": copy.deepcopy(self.data["outbox"])}


class CenterLedger:
    """The online reconciliation center: facts, chains and refunds."""

    def __init__(self, path=None):
        self.path = path
        self._lock = threading.RLock()
        self.data = empty_center_state()
        if path and os.path.exists(path):
            self._load()

    # -- persistence ------------------------------------------------------
    def _load(self):
        with open(self.path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("format") != STATE_FORMAT:
            raise CatalogError("bad_state_file", {"path": self.path})
        self.data = data

    def save(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, self.path)

    # -- staff registration mirrored at the center -----------------------
    def register_counter(self, counter_id, name=None):
        cid = clean_counter_id(counter_id)
        with self._lock:
            old = self.data["counters"].get(cid)
            if old is None:
                self.data["counters"][cid] = {"counter_id": cid,
                                              "name": name or cid}
            elif name:
                old["name"] = name
            self.save()
            return copy.deepcopy(self.data["counters"][cid])

    def register_device(self, device_id=None, starting_counter=None,
                         name=None):
        if starting_counter is not None:
            clean_counter_id(starting_counter)
        with self._lock:
            if device_id is None:
                self.data["device_seq"] += 1
                did = f"RCV-{self.data['device_seq']:03d}"
            else:
                did = clean_device_id(device_id)
            old = self.data["devices"].get(did)
            if old is not None:
                if starting_counter is not None \
                        and old["starting_counter"] != starting_counter:
                    raise CatalogError(
                        "device_registered_elsewhere",
                        {"device_id": did,
                         "starting_counter": old["starting_counter"],
                         "requested": starting_counter}, status=409)
                if name:
                    old["name"] = name
            else:
                if starting_counter is None:
                    raise CatalogError("bad_device",
                                      {"field": "starting_counter"},
                                      status=400)
                self.data["devices"][did] = {
                    "device_id": did,
                    "starting_counter": starting_counter, "name": name}
            self.save()
            return copy.deepcopy(self.data["devices"][did])

    def counters_view(self):
        with self._lock:
            return {"counters": [copy.deepcopy(self.data["counters"][cid])
                                  for cid in sorted(self.data["counters"])]}

    # -- ingestion (duplicate / reordered / redelivered facts) -----------
    @staticmethod
    def _validate_fact(fact):
        if not isinstance(fact, dict):
            raise CatalogError("invalid_fact", {"why": "fact object required"})
        kind = fact.get("kind")
        if kind not in (FACT_LOAN, FACT_RETURN):
            raise CatalogError("invalid_fact",
                               {"kind": kind,
                                "why": "kind must be 'loan' or 'return'"})
        loan_id = fact.get("loan_id")
        device_id = fact.get("device_id")
        if not isinstance(loan_id, str) or not loan_id.strip() \
                or len(loan_id) > 64:
            raise CatalogError("invalid_fact", {"field": "loan_id"})
        if not isinstance(device_id, str) or not device_id.strip() \
                or len(device_id) > 64:
            raise CatalogError("invalid_fact", {"field": "device_id"})
        rid = fact.get("request_id")
        if rid is not None and (not isinstance(rid, str) or not rid.strip()
                                or len(rid) > REQUEST_ID_MAX):
            raise CatalogError("invalid_fact", {"field": "request_id"})
        seq = fact.get("seq", 0)
        if seq is None:
            seq = 0
        if not _is_int(seq) or seq < 0:
            raise CatalogError("invalid_fact", {"field": "seq"})

        if kind == FACT_LOAN:
            lend = fact.get("lend_counter")
            agreed = fact.get("return_counter")
            payer = fact.get("payer")
            deposit = fact.get("deposit_cents")
            if not isinstance(lend, str) or not lend or \
                    not isinstance(agreed, str) or not agreed:
                raise CatalogError("invalid_fact",
                                   {"field": "lend_counter/return_counter"})
            if not isinstance(payer, str) or not payer.strip():
                raise CatalogError("invalid_fact", {"field": "payer"})
            deposit = clean_money(deposit, "deposit_cents")
            return {"kind": FACT_LOAN, "loan_id": loan_id.strip(),
                    "device_id": device_id.strip(),
                    "lend_counter": lend.strip(),
                    "return_counter": agreed.strip(),
                    "payer": payer.strip(),
                    "deposit_cents": deposit,
                    "request_id": rid.strip() if isinstance(rid, str) else None,
                    "seq": seq}
        fee = fact.get("cleaning_fee_cents")
        fee = clean_money(fee, "cleaning_fee_cents")
        rc = fact.get("return_counter")
        if not isinstance(rc, str) or not rc:
            raise CatalogError("invalid_fact", {"field": "return_counter"})
        return {"kind": FACT_RETURN, "loan_id": loan_id.strip(),
                "device_id": device_id.strip(),
                "return_counter": rc.strip(),
                "cleaning_fee_cents": fee,
                "request_id": rid.strip() if isinstance(rid, str) else None,
                "seq": seq}

    def ingest(self, facts):
        """Store facts first-write-wins; never overwrite with late records.

        Returns a per-fact report.  A repeated identical fact is a
        ``duplicate``; the same key with different content is a
        ``conflict`` and the original record is kept; malformed facts are
        ``invalid`` and recorded.  The call never partially applies a batch
        in the sense that every well-formed new fact is stored atomically
        under one lock, and reconciliation runs once afterwards.
        """
        if not isinstance(facts, list):
            raise CatalogError("bad_request",
                               {"field": "facts",
                                "why": "a list of facts is required"},
                               status=400)
        with self._lock:
            report = {"received": len(facts), "stored": 0,
                      "duplicate": 0, "conflict": 0, "invalid": 0,
                      "results": []}
            for index, raw in enumerate(facts):
                try:
                    fact = self._validate_fact(raw)
                except CatalogError as exc:
                    self.data["rejected"].append(
                        {"index": index, "fact": raw,
                         "code": exc.code, "detail": exc.detail})
                    report["invalid"] += 1
                    report["results"].append(
                        {"index": index, "status": "invalid",
                         "error": exc.code})
                    continue
                table = self.data["loans"] if fact["kind"] == FACT_LOAN \
                    else self.data["returns"]
                key_id = fact["loan_id"]
                existing = table.get(key_id)
                if existing is not None:
                    if existing == fact:
                        outcome = "duplicate"
                        report["duplicate"] += 1
                    else:
                        outcome = "conflict"
                        report["conflict"] += 1
                        self.data["rejected"].append(
                            {"index": index, "fact": fact,
                             "code": "fact_conflict",
                             "kept": copy.deepcopy(existing)})
                    self.data["ingest_log"].append(
                        {"index": index, "kind": fact["kind"],
                         "loan_id": key_id, "outcome": outcome})
                    report["results"].append(
                        {"index": index, "status": outcome,
                         "kind": fact["kind"], "loan_id": key_id})
                    continue

                table[key_id] = fact
                report["stored"] += 1
                self.data["ingest_log"].append(
                    {"index": index, "kind": fact["kind"],
                     "loan_id": key_id, "outcome": "stored"})
                report["results"].append(
                    {"index": index, "status": "stored",
                     "kind": fact["kind"], "loan_id": key_id})

            self._reconcile_and_refunds_locked()
            self.save()
            return report

    # -- chain reconstruction --------------------------------------------
    @staticmethod
    def _gap(code, device_id, loan_id, detail):
        return {"code": code, "device_id": device_id,
                "loan_id": loan_id, "detail": detail}

    def _device_chain(self, did, loan_states):
        reg = self.data["devices"].get(did)
        start = reg["starting_counter"] if reg else None
        loans = sorted(
            (l for l in self.data["loans"].values()
             if l["device_id"] == did),
            key=lambda l: (l.get("seq", 0), l["loan_id"]))

        segments = []
        gaps = []
        chained = set()
        location = start

        # Walk the confirmed prefix from the registered starting counter.
        while location is not None:
            candidates = [l for l in loans
                          if l["loan_id"] not in chained
                          and l["lend_counter"] == location]
            if not candidates:
                break
            if len(candidates) > 1:
                ids = [l["loan_id"] for l in candidates]
                gaps.append(self._gap(
                    GAP_AMBIGUOUS, did, None,
                    {"location": location, "loan_ids": ids}))
                for l in candidates:
                    loan_states[l["loan_id"]] = {
                        "state": GAP_AMBIGUOUS, "eligible": False}
                break

            loan = candidates[0]
            lid = loan["loan_id"]
            chained.add(lid)
            ret = self.data["returns"].get(lid)
            seg = {
                "loan_id": lid, "device_id": did,
                "lend_counter": loan["lend_counter"],
                "agreed_return_counter": loan["return_counter"],
                "payer": loan["payer"],
                "deposit_cents": loan["deposit_cents"],
                "request_id": loan.get("request_id"), "seq": loan.get("seq"),
            }

            if ret is None:
                seg["status"] = "open"
                seg["return"] = None
                segments.append(seg)
                gaps.append(self._gap(
                    GAP_MISSING_RETURN, did, lid,
                    {"lend_counter": loan["lend_counter"],
                     "agreed_return_counter": loan["return_counter"]}))
                loan_states[lid] = {"state": "active_on_loan",
                                    "eligible": False}
                break

            mismatch = ret["return_counter"] != loan["return_counter"] \
                or ret.get("device_id") != did
            fee_too_high = ret["cleaning_fee_cents"] > loan["deposit_cents"]
            seg["return"] = copy.deepcopy(ret)
            seg["cleaning_fee_cents"] = ret["cleaning_fee_cents"]

            if mismatch:
                seg["status"] = GAP_MISMATCH
                segments.append(seg)
                gaps.append(self._gap(
                    GAP_MISMATCH, did, lid,
                    {"expected_counter": loan["return_counter"],
                     "actual_counter": ret["return_counter"]}))
                loan_states[lid] = {"state": GAP_MISMATCH,
                                    "eligible": False}
                break
            if fee_too_high:
                seg["status"] = GAP_FEE_TOO_HIGH
                segments.append(seg)
                gaps.append(self._gap(
                    GAP_FEE_TOO_HIGH, did, lid,
                    {"cleaning_fee_cents": ret["cleaning_fee_cents"],
                     "deposit_cents": loan["deposit_cents"]}))
                loan_states[lid] = {"state": GAP_FEE_TOO_HIGH,
                                    "eligible": False}
                break

            seg["status"] = "closed"
            seg["refundable_cents"] = loan["deposit_cents"] \
                - ret["cleaning_fee_cents"]
            segments.append(seg)
            loan_states[lid] = {"state": "confirmed_closed",
                                "eligible": True}
            location = ret["return_counter"]

        # Loans the confirmed prefix never reaches (re-borrow arrived before
        # the predecessor return, etc.).
        for loan in loans:
            lid = loan["loan_id"]
            if lid in chained:
                continue
            ret = self.data["returns"].get(lid)
            gaps.append(self._gap(
                GAP_UNPLACED, did, lid,
                {"lend_counter": loan["lend_counter"],
                 "agreed_return_counter": loan["return_counter"],
                 "return_received": ret is not None,
                 "why": "no complete confirmed handoff chain from the "
                        "registered starting counter reaches this loan"}))
            loan_states[lid] = {"state": GAP_UNPLACED, "eligible": False,
                                 "return_received": ret is not None}

        # Return facts whose original loan has not arrived.
        for lid, ret in self.data["returns"].items():
            if ret.get("device_id") == did and lid not in self.data["loans"]:
                gaps.append(self._gap(
                    GAP_ORPHAN_RETURN, did, lid,
                    {"return_counter": ret["return_counter"],
                     "cleaning_fee_cents": ret["cleaning_fee_cents"]}))
                loan_states[lid] = {"state": GAP_ORPHAN_RETURN,
                                     "eligible": False}

        last = segments[-1] if segments else None
        if last is not None and last["status"] == "open":
            confirmed = {"state": DEVICE_ON_LOAN, "counter": None,
                         "loan_id": last["loan_id"], "payer": last["payer"],
                         "expected_return_counter":
                             last["agreed_return_counter"]}
        elif last is not None and last["status"] == "closed":
            confirmed = {"state": DEVICE_AVAILABLE, "counter": location,
                         "loan_id": None, "payer": None,
                         "expected_return_counter": None}
        elif start is not None:
            confirmed = {"state": DEVICE_AVAILABLE, "counter": start,
                         "loan_id": None, "payer": None,
                         "expected_return_counter": None}
        else:
            confirmed = {"state": "unknown", "counter": None,
                         "loan_id": None, "payer": None,
                         "expected_return_counter": None}

        return {
            "device_id": did,
            "name": reg.get("name") if reg else None,
            "starting_counter": start,
            "confirmed": confirmed,
            "chain": segments,
            "gaps": gaps,
            "known_loan_ids": [l["loan_id"] for l in loans],
            "closed_loan_ids": [s["loan_id"] for s in segments
                                if s["status"] == "closed"],
        }

    def _compute(self):
        """Build every device chain and per-loan state (lock held)."""
        device_ids = set(self.data["devices"])
        device_ids.update(l["device_id"] for l in self.data["loans"].values())
        device_ids.update(r["device_id"] for r in self.data["returns"].values())
        loan_states = {}
        views = [self._device_chain(did, loan_states)
                 for did in sorted(device_ids)]
        return views, loan_states

    def _upsert_pending_refunds(self, views, loan_states):
        """Materialise one pending refund per fully confirmed closed loan.

        Existing refund rows -- especially ``refunded`` ones -- are never
        touched or downgraded.
        """
        changed = False
        for view in views:
            for seg in view["chain"]:
                if seg["status"] != "closed":
                    continue
                lid = seg["loan_id"]
                if lid in self.data["refunds"]:
                    continue
                self.data["refund_seq"] += 1
                seq = self.data["refund_seq"]
                self.data["refunds"][lid] = {
                    "refund_seq": seq,
                    "refund_id": f"RF{seq:05d}",
                    "loan_id": lid,
                    "device_id": view["device_id"],
                    "payer": seg["payer"],
                    "deposit_cents": seg["deposit_cents"],
                    "cleaning_fee_cents": seg["cleaning_fee_cents"],
                    "amount_cents": seg["refundable_cents"],
                    "status": REFUND_PENDING,
                    "confirm_request_id": None,
                    "confirmed_seq": None,
                }
                changed = True
        return changed

    def _reconcile_and_refunds_locked(self):
        views, loan_states = self._compute()
        self._upsert_pending_refunds(views, loan_states)
        return views, loan_states

    # -- queries ----------------------------------------------------------
    def devices_view(self):
        with self._lock:
            views, _ = self._compute()
            return {"devices": views}

    def device_view(self, device_id):
        did = clean_device_id(device_id)
        with self._lock:
            views, _ = self._compute()
            for view in views:
                if view["device_id"] == did:
                    return view
            raise CatalogError("unknown_device", {"device_id": did},
                               status=404)

    def reconciliation_view(self):
        with self._lock:
            views, states = self._compute()
            gaps = [g for v in views for g in v["gaps"]]
            return {
                "gaps": gaps,
                "counts": {
                    "devices": len(views),
                    "gap_records": len(gaps),
                    "confirmed_closed_loans": sum(
                        1 for s in states.values()
                        if s.get("eligible")),
                    "pending_refunds": sum(
                        1 for r in self.data["refunds"].values()
                        if r["status"] == REFUND_PENDING),
                    "refunded": sum(
                        1 for r in self.data["refunds"].values()
                        if r["status"] == REFUND_DONE),
                },
                "devices": [{"device_id": v["device_id"],
                              "confirmed": v["confirmed"],
                              "gap_count": len(v["gaps"]),
                              "closed_loan_ids": v["closed_loan_ids"]}
                             for v in views],
            }

    @staticmethod
    def _refund_view(rf):
        return {
            "refund_id": rf["refund_id"],
            "loan_id": rf["loan_id"],
            "device_id": rf["device_id"],
            "payer": rf["payer"],
            "deposit_cents": rf["deposit_cents"],
            "cleaning_fee_cents": rf["cleaning_fee_cents"],
            "amount_cents": rf["amount_cents"],
            "status": rf["status"],
            "confirm_request_id": rf.get("confirm_request_id"),
            "confirmed_seq": rf.get("confirmed_seq"),
            "currency": "CNY",
            "money_unit": "cents",
        }

    def finance_loans_view(self, status=None):
        with self._lock:
            _, states = self._compute()
            rows = []
            for lid in sorted(self.data["loans"]):
                loan = self.data["loans"][lid]
                ret = self.data["returns"].get(lid)
                rf = self.data["refunds"].get(lid)
                state = states.get(lid, {})
                if rf is not None and rf["status"] == REFUND_DONE:
                    refund_status = REFUND_DONE
                elif state.get("eligible"):
                    refund_status = REFUND_PENDING
                else:
                    refund_status = REFUND_UNRECONCILED
                row = {
                    "loan_id": lid,
                    "device_id": loan["device_id"],
                    "lend_counter": loan["lend_counter"],
                    "agreed_return_counter": loan["return_counter"],
                    "payer": loan["payer"],
                    "deposit_cents": loan["deposit_cents"],
                    "cleaning_fee_cents": ret["cleaning_fee_cents"]
                    if ret is not None else None,
                    "refundable_cents":
                        loan["deposit_cents"] - ret["cleaning_fee_cents"]
                        if ret is not None else None,
                    "reconciliation_state": state.get("state", "unknown"),
                    "refund_status": refund_status,
                    "refund_id": rf["refund_id"] if rf else None,
                    "refund_amount_cents": rf["amount_cents"] if rf else None,
                }
                if status is None or row["refund_status"] == status:
                    rows.append(row)
            return {"loans": rows}

    def refunds_view(self, status=None):
        with self._lock:
            rows = [self._refund_view(rf)
                    for rf in sorted(self.data["refunds"].values(),
                                     key=lambda r: r["refund_seq"])]
            if status is not None:
                rows = [r for r in rows if r["status"] == status]
            return {"refunds": rows}

    def facts_view(self):
        with self._lock:
            return {
                "loans": [copy.deepcopy(self.data["loans"][lid])
                          for lid in sorted(self.data["loans"])],
                "returns": [copy.deepcopy(self.data["returns"][lid])
                            for lid in sorted(self.data["returns"])],
                "ingest_log": copy.deepcopy(self.data["ingest_log"]),
                "rejected": copy.deepcopy(self.data["rejected"]),
            }

    # -- finance confirmation of a simulated refund ----------------------
    def confirm_refund(self, request_id, loan_id):
        """Confirm the simulated refund for one loan; returns (view, created)."""
        with self._lock:
            rid = clean_request_id(request_id) \
                if request_id is not None else None
            if rid is not None:
                prev = self.data["refund_requests"].get(rid)
                if prev is not None:
                    if prev["loan_id"] == loan_id:
                        return copy.deepcopy(prev["response"]), False
                    raise CatalogError(
                        "duplicate_request",
                        {"request_id": rid,
                         "previous_loan": prev["loan_id"],
                         "requested_loan": loan_id}, status=409)

            self._reconcile_and_refunds_locked()
            rf = self.data["refunds"].get(loan_id)
            if rf is None:
                _, states = self._compute()
                raise CatalogError(
                    "refund_not_ready",
                    {"loan_id": loan_id,
                     "reconciliation_state":
                         states.get(loan_id, {}).get("state", "unknown"),
                     "why": "the return has not matched the original loan "
                            "and a confirmed device handoff"}, status=409)

            if rf["status"] == REFUND_DONE:
                response = self._refund_view(rf)
                if rid is not None:
                    self.data["refund_requests"][rid] = {
                        "loan_id": loan_id,
                        "canonical": {"loan_id": loan_id},
                        "response": copy.deepcopy(response)}
                    self.save()
                return copy.deepcopy(response), False

            rf["status"] = REFUND_DONE
            rf["confirm_request_id"] = rid
            rf["confirmed_seq"] = len(self.data["ingest_log"])
            response = self._refund_view(rf)
            if rid is not None:
                self.data["refund_requests"][rid] = {
                    "loan_id": loan_id,
                    "canonical": {"loan_id": loan_id},
                    "response": copy.deepcopy(response)}
            self.save()
            return copy.deepcopy(response), True


class ReceiverService:
    """Hosts the independent counter desks and the one center ledger.

    Counter operations go straight to a :class:`CounterDesk`; the center is
    touched only by explicit registration, ``sync_counter`` or ``ingest``.
    """

    def __init__(self, counter_dir=None, center_path=None):
        self.counter_dir = counter_dir
        self.center = CenterLedger(path=center_path)
        self._desks = {}
        self._cache_lock = threading.Lock()

    def _counter_path(self, counter_id):
        if not self.counter_dir:
            return None
        return os.path.join(self.counter_dir,
                            f"counter_{counter_id}.json")

    def register_counter(self, counter_id, name=None):
        cid = clean_counter_id(counter_id)
        self.center.register_counter(cid, name)
        with self._cache_lock:
            desk = self._desks.get(cid)
            if desk is None:
                path = self._counter_path(cid)
                if path and os.path.exists(path):
                    desk = CounterDesk(cid, name, path=path)
                else:
                    desk = CounterDesk(cid, name or cid, path=path)
                self._desks[cid] = desk
            if name:
                desk.data["name"] = name
            desk.save()
        return desk.view()

    def desk(self, counter_id):
        cid = clean_counter_id(counter_id)
        with self._cache_lock:
            desk = self._desks.get(cid)
            if desk is not None:
                return desk
        path = self._counter_path(cid)
        if path and os.path.exists(path):
            desk = CounterDesk(cid, path=path)
            with self._cache_lock:
                self._desks.setdefault(cid, desk)
                return self._desks[cid]
        raise CatalogError("unknown_counter", {"counter_id": cid},
                           status=404)

    def register_device(self, device_id=None, starting_counter=None,
                        name=None):
        if starting_counter is None:
            raise CatalogError("bad_device",
                               {"field": "starting_counter"}, status=400)
        desk = self.desk(starting_counter)
        record = self.center.register_device(
            device_id=device_id, starting_counter=starting_counter,
            name=name)
        desk.add_device(record["device_id"], name)
        return {"device": record,
                "holding_counter": starting_counter,
                "status": DEVICE_AVAILABLE,
                "counter": desk.view()}

    def counters_view(self):
        out = []
        for cid in sorted(self.center.data["counters"]):
            try:
                desk = self.desk(cid)
                out.append(desk.view())
            except CatalogError:
                meta = self.center.data["counters"][cid]
                out.append({"counter_id": cid, "name": meta.get("name"),
                            "devices": [], "loans_originated": 0,
                            "returns_accepted": 0, "outbox_facts": 0,
                            "request_records": 0})
        return {"counters": out}

    def sync_counter(self, counter_id):
        """Uplink one counter's append-only fact log to the center."""
        desk = self.desk(counter_id)
        facts = copy.deepcopy(desk.data["outbox"])
        report = self.center.ingest(facts)
        return {"counter_id": desk.counter_id,
                "facts_sent": len(facts), "ingest": report}

    def ingest(self, facts):
        return self.center.ingest(facts)
