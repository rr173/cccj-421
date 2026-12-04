"""HTTP routes for the guide-receiver loan/deposit layer.

The service keeps the two simulated worlds separate behind one JSON API:

* ``/api/receiver/counters/...`` routes hit one offline :class:`CounterDesk`
  (lend / return / that counter's own books and outbox); these calls never
  touch the center.
* ``/api/receiver/center/...`` queries the reconciliation center and accepts
  uploaded facts (duplicates and out-of-order delivery are handled there).
* ``/api/receiver/finance/...`` exposes per-loan deposits, deductions and
  refund states and lets finance confirm a simulated refund.

馆务 registration needs ``"role": "curator"`` (body or ``X-Role`` header);
refund confirmation needs ``"role": "finance"``.  Queries, counter
borrow/return and fact uploads are open, exactly as a counter terminal or
the network uplink would be.
"""

from __future__ import annotations

from urllib.parse import parse_qs

from ..engine.program import CatalogError

CURATOR = "curator"
FINANCE = "finance"


def _role(body, headers):
    return body.get("role") or headers.get("X-Role")


def _require_role(role, allowed):
    if (role or "").strip().lower() not in allowed:
        raise CatalogError("forbidden_role",
                           {"role": role, "allowed": list(allowed)},
                           status=403)


def _parts(path):
    return [p for p in path.split("/") if p != ""]


def dispatch(service, method, path, query, body, headers=None):
    """Return ``(status, payload)``; raise CatalogError for refusals."""
    headers = headers or {}
    body = body if isinstance(body, dict) else {}
    role = _role(body, headers)
    q = parse_qs(query or "")
    parts = _parts(path)

    # ------------------------------------------------------------------ GET
    if method == "GET":
        if path == "/api/receiver/counters":
            return 200, service.counters_view()
        if path == "/api/receiver/center/devices":
            return 200, service.center.devices_view()
        if path == "/api/receiver/center/reconciliation":
            return 200, service.center.reconciliation_view()
        if path == "/api/receiver/center/facts":
            return 200, service.center.facts_view()
        if path == "/api/receiver/finance/loans":
            status = (q.get("status") or [None])[0]
            return 200, service.center.finance_loans_view(status)
        if path == "/api/receiver/finance/refunds":
            status = (q.get("status") or [None])[0]
            return 200, service.center.refunds_view(status)

        # /api/receiver/counters/<cid>[/<resource>[/<id>]]
        if len(parts) >= 3 and parts[0] == "api" \
                and parts[1] == "receiver" and parts[2] == "counters":
            cid = parts[3] if len(parts) > 3 else None
            if len(parts) == 4:
                return 200, service.desk(cid).view()
            if len(parts) == 5:
                resource = parts[4]
                desk = service.desk(cid)
                if resource == "devices":
                    return 200, desk.devices_view()
                if resource == "loans":
                    return 200, desk.loans_view()
                if resource == "returns":
                    return 200, desk.returns_view()
                if resource == "outbox":
                    return 200, desk.outbox_view()
                raise CatalogError("unknown_path", {"path": path}, status=404)
            if len(parts) == 6:
                resource, rid = parts[4], parts[5]
                desk = service.desk(cid)
                if resource == "loans":
                    return 200, desk.loan_view(rid)
                if resource == "returns":
                    return 200, desk.return_view(rid)
                raise CatalogError("unknown_path", {"path": path}, status=404)

        # /api/receiver/center/devices/<did>
        if len(parts) == 5 and parts[0] == "api" \
                and parts[1] == "receiver" and parts[2] == "center" \
                and parts[3] == "devices":
            return 200, service.center.device_view(parts[4])

        raise CatalogError("unknown_path", {"path": path}, status=404)

    # ----------------------------------------------------------------- POST
    if method == "POST":
        if path == "/api/receiver/counters":
            _require_role(role, (CURATOR,))
            return 201, service.register_counter(
                body.get("counter_id"), body.get("name"))
        if path == "/api/receiver/devices":
            _require_role(role, (CURATOR,))
            return 201, service.register_device(
                device_id=body.get("device_id"),
                starting_counter=body.get("starting_counter"),
                name=body.get("name"))
        if path == "/api/receiver/center/ingest":
            facts = body.get("facts")
            if not isinstance(facts, list):
                raise CatalogError("bad_request",
                                   {"field": "facts",
                                    "why": "non-empty facts list required"})
            return 200, service.ingest(facts)

        # /api/receiver/finance/refunds/<loan_id>/confirm
        if len(parts) == 6 and parts[0] == "api" \
                and parts[1] == "receiver" and parts[2] == "finance" \
                and parts[3] == "refunds" and parts[5] == "confirm":
            _require_role(role, (FINANCE,))
            loan_id = parts[4]
            payload, created = service.center.confirm_refund(
                body.get("request_id"), loan_id)
            return (201 if created else 200), payload

        # /api/receiver/counters/<cid>/<action>
        if len(parts) == 5 and parts[0] == "api" \
                and parts[1] == "receiver" and parts[2] == "counters":
            cid, action = parts[3], parts[4]
            desk = service.desk(cid)
            if action == "lend":
                payload, created = desk.lend(
                    body.get("request_id"), body.get("device_id"),
                    body.get("payer"), body.get("deposit_cents"),
                    body.get("return_counter"))
                return (201 if created else 200), payload
            if action == "return":
                payload, created = desk.accept_return(
                    body.get("request_id"), body.get("receipt"),
                    body.get("cleaning_fee_cents"))
                return (201 if created else 200), payload
            if action == "sync":
                return 200, service.sync_counter(cid)
            raise CatalogError("unknown_path", {"path": path}, status=404)

        raise CatalogError("unknown_path", {"path": path}, status=404)

    raise CatalogError("method_not_allowed", {"method": method}, status=405)
