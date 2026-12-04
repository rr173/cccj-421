"""HTTP routes for the group-visit layer (reservations + check-in).

Plain data in / JSON out, mirroring the guide-board routes.  Staff
operations (registering sessions and walks, closing or restoring a
session, ending a reservation, settling a check-in minute) need the
curator role -- ``"role": "curator"`` in the JSON body or the
``X-Role`` header.  Group applications and all queries are open: a
teacher only needs the original reservation number.
"""

from __future__ import annotations

from urllib.parse import parse_qs

from ..engine.program import CatalogError

STAFF_POST_PREFIXES = (
    "/api/visit/sessions",
    "/api/visit/walks",
    "/api/visit/checkins",
)


def _identity(body, headers):
    role = body.get("role") or headers.get("X-Role")
    return role


def _curator(role):
    if (role or "").strip().lower() != "curator":
        raise CatalogError("forbidden_role",
                           {"role": role, "allowed": ["curator"]},
                           status=403)


def _session_action(path):
    """'/api/visit/sessions/3/close' -> (3, 'close'), else None."""
    parts = path.split("/")
    if len(parts) == 6 and parts[3] == "sessions" \
            and parts[5] in ("close", "restore"):
        try:
            return int(parts[4]), parts[5]
        except ValueError:
            raise CatalogError("unknown_session", {"session": parts[4]},
                               status=404)
    return None


def _group_action(path):
    """'/api/visit/groups/G0001/end' -> ('G0001', 'end'), else None."""
    parts = path.split("/")
    if len(parts) == 6 and parts[3] == "groups" and parts[5] == "end":
        return parts[4], parts[5]
    return None


def dispatch(ledger, method, path, query, body, headers=None):
    """Return (status, payload).  Raises CatalogError for refusals."""
    headers = headers or {}
    role = _identity(body, headers)

    if method == "GET":
        if path == "/api/visit/day":
            return 200, ledger.day_view()
        if path == "/api/visit/sessions":
            return 200, ledger.sessions_view()
        if path == "/api/visit/walks":
            return 200, ledger.walks_view()
        if path == "/api/visit/groups":
            status = (parse_qs(query).get("status") or [None])[0]
            return 200, ledger.groups_view(status)
        if path.startswith("/api/visit/groups/"):
            gid = path.rsplit("/", 1)[-1]
            return 200, ledger.group_view(gid)
        if path == "/api/visit/checkins":
            return 200, ledger.checkins_view()
        raise CatalogError("unknown_path", {"path": path}, status=404)

    if method == "POST":
        if path == "/api/visit/groups":
            return 201, ledger.apply_group(
                body.get("size"), body.get("route"),
                body.get("earliest_open"), body.get("latest_end"))
        # everything below is staff-only
        _curator(role)
        if path == "/api/visit/sessions":
            items = body.get("sessions")
            if items is None:
                items = [{k: body.get(k)
                          for k in ("exhibit", "open", "close", "capacity")}]
            return 201, ledger.register_sessions(items)
        if path == "/api/visit/walks":
            items = body.get("walks")
            if items is None:
                items = [{k: body.get(k)
                          for k in ("from", "to", "minutes")}]
            return 201, ledger.register_walks(items)
        action = _session_action(path)
        if action is not None:
            sid, verb = action
            return 200, ledger.set_session_closed(sid, verb == "close")
        action = _group_action(path)
        if action is not None:
            gid, _ = action
            return 200, ledger.end_group(gid)
        if path == "/api/visit/checkins":
            receipt, created = ledger.settle(
                body.get("request_id"), body.get("minute"),
                body.get("arrivals"))
            return (201 if created else 200), receipt
        raise CatalogError("unknown_path", {"path": path}, status=404)

    raise CatalogError("method_not_allowed", {"method": method}, status=405)
