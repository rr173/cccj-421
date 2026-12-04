"""Group reservations and on-site check-in for the exhibit sessions.

This module adds the group-visit back office on top of the rehearsal
backend.  Simulated time is integer minutes of one operating day.

* **session** -- one numbered run of an exhibit: fixed id, open minute,
  close minute and visitor capacity.  Sessions and the walking minutes
  between exhibits are registered by the staff *before* the first group
  application is accepted.
* **group** -- one school group: party size, the exhibits to visit in
  order (each exhibit at most once), the earliest open minute and the
  latest close minute it can accept.  The whole group enters and leaves
  every stop together.  Stop n+1 never opens before stop n closes plus
  the walking minutes, and the summed party sizes of all groups reserved
  for one session never exceed its capacity.  A group that cannot get a
  complete itinerary is waitlisted.
* **check-in settlement** -- the staff settles the day's open sessions in
  strictly increasing open-minute order: for the earliest unsettled open
  minute they submit the actually arrived groups per session (empty lists
  allowed).  Only a group that reserved that session and whose turn it is
  may check in; one invalid entry refuses the whole batch.  A group that
  reserved a session settled at that minute but did not arrive is marked
  absent: its day ends and its later slots are released.  Checked-in
  stops become fact: later re-planning keeps them and continues from the
  last attended session's close minute and exhibit.
* **re-plan** -- after every application, session change, reservation end
  or settlement, every group still needing visits is re-planned from
  scratch: first as many already checked-in groups as possible get a
  complete continuation, then as many not-yet-started groups; ties go to
  the earlier application, and each group receives the itinerary that
  compares stop by stop with the earlier open minute and then the lower
  session id.  Sessions at or before the last settled minute never take
  part in scheduling again.

The ledger is durable (atomic JSON snapshots) and every operation runs
under one lock, so concurrent requests and restarts only ever observe
completely applied check-ins, itineraries and quotas, and one seat is
never promised to two groups at once.
"""

from __future__ import annotations

import copy
import json
import os
import threading

from .program import CatalogError

STATE_FORMAT = 1

# group statuses
SCHEDULED = "scheduled"      # has a complete plan for every remaining stop
WAITLISTED = "waitlisted"    # no complete itinerary available right now
ENDED = "ended"              # the group's day is over (see end_reason)
STATUSES = (SCHEDULED, WAITLISTED, ENDED)

# end reasons
END_COMPLETED = "completed"  # checked in to every exhibit of the route
END_ABSENT = "absent"        # reserved a settled session but never arrived
END_CANCELLED = "cancelled"  # the staff ended the reservation
END_REASONS = (END_COMPLETED, END_ABSENT, END_CANCELLED)

NEVER_SETTLED = -1           # last_settled_minute before the first settlement


def empty_state():
    return {
        "format": STATE_FORMAT,
        "session_seq": 0,
        "group_seq": 0,
        "sessions": {},              # str(id) -> session record
        "walks": {},                 # exhibit -> {exhibit: minutes}
        "groups": {},                # id -> group record
        "checkins": {},              # request id -> {minute, arrivals, receipt}
        "settled": [],               # request ids in settlement order
        "last_settled_minute": NEVER_SETTLED,
    }


def _is_int(value):
    return type(value) is int


def _stop(session):
    return {"exhibit": session["exhibit"], "session": session["id"],
            "open": session["open"], "close": session["close"]}


def _best_itinerary(route, earliest, latest_end, size, pool, by_exhibit,
                    walks):
    """Lexicographically smallest feasible itinerary for one group.

    ``route`` is the remaining exhibit list, ``earliest`` the first stop's
    minimum open minute, ``pool`` the remaining seats per session id and
    ``by_exhibit`` the schedulable sessions per exhibit, each sorted by
    (open, id).  Itineraries compare stop by stop on (open, session id);
    the first stop where two itineraries differ decides, so taking the
    smallest feasible candidate stop by stop is optimal.  Returns a list
    of stop dicts, or None when no complete itinerary exists.
    """
    memo = {}

    def search(i, earliest_open):
        if i == len(route):
            return []
        key = (i, earliest_open)
        if key in memo:
            return memo[key]
        exhibit = route[i]
        best = None
        for s in by_exhibit.get(exhibit, ()):
            if s["open"] < earliest_open or pool[s["id"]] < size:
                continue
            if i == len(route) - 1:
                if s["close"] <= latest_end:
                    best = [_stop(s)]
                break
            walk = walks.get(exhibit, {}).get(route[i + 1])
            if walk is None:
                break                       # no registered walk: dead end
            rest = search(i + 1, s["close"] + walk)
            if rest is not None:
                best = [_stop(s)] + rest
                break
        memo[key] = best
        return best

    return search(0, earliest)


class VisitLedger:
    """Durable group-visit ledger: sessions, walks, groups, check-ins."""

    def __init__(self, path=None):
        self.path = path
        self._lock = threading.RLock()
        self.data = empty_state()
        if path and os.path.exists(path):
            self._load()

    # -- persistence -----------------------------------------------------
    def _load(self):
        with open(self.path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("format") != STATE_FORMAT:
            raise CatalogError("bad_state_file", {"path": self.path})
        self.data = data

    def _save(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, self.path)

    # -- lookups ---------------------------------------------------------
    def _sessions(self):
        return [self.data["sessions"][k]
                for k in sorted(self.data["sessions"], key=int)]

    def _session(self, session_id):
        if _is_int(session_id):
            key = str(session_id)
        else:
            key = str(session_id) if isinstance(session_id, str) else ""
        s = self.data["sessions"].get(key)
        if s is None:
            raise CatalogError("unknown_session", {"session": session_id},
                               status=404)
        return s

    def _groups_by_seq(self):
        return sorted(self.data["groups"].values(),
                      key=lambda g: g["seq"])

    def _group(self, gid):
        g = self.data["groups"].get(gid)
        if g is None:
            raise CatalogError("unknown_group", {"group": gid}, status=404)
        return g

    def _next_settle_minute(self):
        last = self.data["last_settled_minute"]
        opens = [s["open"] for s in self.data["sessions"].values()
                 if not s["closed"] and s["open"] > last]
        return min(opens) if opens else None

    # -- registration (before the first application only) ----------------
    def _require_registration_open(self):
        if self.data["groups"]:
            raise CatalogError(
                "registration_closed",
                {"why": "sessions and walks are registered before the "
                        "first group application"}, status=409)

    @staticmethod
    def _clean_session(item):
        if not isinstance(item, dict):
            raise CatalogError("bad_session", {"session": item})
        exhibit = item.get("exhibit")
        open_m, close_m = item.get("open"), item.get("close")
        capacity = item.get("capacity")
        if not isinstance(exhibit, str) or not exhibit.strip():
            raise CatalogError("bad_session", {"field": "exhibit",
                                               "session": item})
        if not _is_int(open_m) or not _is_int(close_m) \
                or not _is_int(capacity):
            raise CatalogError("bad_session",
                               {"field": "open/close/capacity",
                                "why": "integers required", "session": item})
        if open_m < 0 or close_m <= open_m:
            raise CatalogError("bad_session",
                               {"why": "0 <= open < close required",
                                "session": item})
        if capacity < 1:
            raise CatalogError("bad_session",
                               {"why": "capacity >= 1 required",
                                "session": item})
        return {"exhibit": exhibit.strip(), "open": open_m,
                "close": close_m, "capacity": capacity}

    def register_sessions(self, items):
        """Register one day's sessions (atomic batch)."""
        with self._lock:
            self._require_registration_open()
            if not isinstance(items, list) or not items:
                raise CatalogError("bad_request",
                                   {"why": "non-empty session list needed"})
            clean = [self._clean_session(it) for it in items]
            made = []
            for it in clean:
                self.data["session_seq"] += 1
                sid = self.data["session_seq"]
                self.data["sessions"][str(sid)] = {
                    "id": sid, "exhibit": it["exhibit"], "open": it["open"],
                    "close": it["close"], "capacity": it["capacity"],
                    "closed": False}
                made.append(sid)
            self._save()
            return {"sessions": [self._session_view(
                self.data["sessions"][str(sid)]) for sid in made]}

    def register_walks(self, items):
        """Register directed walking minutes between exhibits (atomic)."""
        with self._lock:
            self._require_registration_open()
            if not isinstance(items, list) or not items:
                raise CatalogError("bad_request",
                                   {"why": "non-empty walk list needed"})
            clean = []
            for it in items:
                if not isinstance(it, dict):
                    raise CatalogError("bad_walk", {"walk": it})
                src, dst, minutes = it.get("from"), it.get("to"), \
                    it.get("minutes")
                if not isinstance(src, str) or not src.strip() \
                        or not isinstance(dst, str) or not dst.strip() \
                        or src.strip() == dst.strip():
                    raise CatalogError("bad_walk", {"walk": it})
                if not _is_int(minutes) or minutes < 0:
                    raise CatalogError("bad_walk",
                                       {"walk": it,
                                        "why": "minutes >= 0 required"})
                clean.append((src.strip(), dst.strip(), minutes))
            for src, dst, minutes in clean:
                self.data["walks"].setdefault(src, {})[dst] = minutes
            self._save()
            return self.walks_view()

    # -- group applications ------------------------------------------------
    def apply_group(self, size, route, earliest_open, latest_end):
        with self._lock:
            if not _is_int(size) or size < 1:
                raise CatalogError("bad_group",
                                   {"field": "size",
                                    "why": "integer >= 1 required"})
            if not isinstance(route, list) or not route \
                    or any(not isinstance(e, str) or not e.strip()
                           for e in route):
                raise CatalogError("bad_group",
                                   {"field": "route",
                                    "why": "non-empty exhibit list needed"})
            route = [e.strip() for e in route]
            if len(set(route)) != len(route):
                raise CatalogError("bad_group",
                                   {"field": "route",
                                    "why": "each exhibit is visited once"})
            known = {s["exhibit"] for s in self.data["sessions"].values()}
            unknown = [e for e in route if e not in known]
            if unknown:
                raise CatalogError("unknown_exhibit",
                                   {"exhibits": unknown}, status=400)
            if not _is_int(earliest_open) or not _is_int(latest_end) \
                    or earliest_open < 0 or latest_end < earliest_open:
                raise CatalogError(
                    "bad_group", {"field": "earliest_open/latest_end",
                                  "why": "0 <= earliest_open <= latest_end"})
            self.data["group_seq"] += 1
            seq = self.data["group_seq"]
            gid = f"G{seq:04d}"
            self.data["groups"][gid] = {
                "id": gid, "seq": seq, "size": size, "route": route,
                "earliest_open": earliest_open, "latest_end": latest_end,
                "status": WAITLISTED, "end_reason": None,
                "visited": [], "plan": []}
            self._replan()
            self._save()
            return self._group_view(gid)

    # -- staff operations --------------------------------------------------
    def set_session_closed(self, session_id, closed):
        with self._lock:
            s = self._session(session_id)
            last = self.data["last_settled_minute"]
            if s["open"] <= last:
                raise CatalogError(
                    "session_locked",
                    {"session": s["id"],
                     "why": "only sessions opening after the last settled "
                            "minute can change", "last_settled_minute": last},
                    status=409)
            if closed and s["closed"]:
                raise CatalogError("already_closed", {"session": s["id"]},
                                   status=409)
            if not closed and not s["closed"]:
                raise CatalogError("not_closed", {"session": s["id"]},
                                   status=409)
            s["closed"] = closed
            self._replan()
            self._save()
            return self._session_view(s)

    def end_group(self, gid):
        with self._lock:
            g = self._group(gid)
            if g["status"] == ENDED:
                raise CatalogError("already_ended",
                                   {"group": gid,
                                    "end_reason": g["end_reason"]},
                                   status=409)
            g["status"] = ENDED
            g["end_reason"] = END_CANCELLED
            g["plan"] = []
            self._replan()
            self._save()
            return self._group_view(gid)

    # -- check-in settlement ----------------------------------------------
    @staticmethod
    def _clean_arrivals(arrivals):
        """Canonical arrivals map: {str(session id): sorted [group ids]}."""
        if not isinstance(arrivals, dict):
            raise CatalogError("bad_arrivals",
                               {"why": "object {session: [group, ...]}"})
        out = {}
        for key, gids in arrivals.items():
            try:
                sid = int(key)
            except (TypeError, ValueError):
                raise CatalogError("bad_arrivals", {"session": key})
            if not isinstance(gids, list) \
                    or any(not isinstance(g, str) or not g for g in gids):
                raise CatalogError("bad_arrivals",
                                   {"session": key,
                                    "why": "list of group ids required"})
            out[str(sid)] = sorted(gids)
        return out

    def settle(self, request_id, minute, arrivals):
        """Settle one open minute; returns (receipt, created)."""
        with self._lock:
            if not isinstance(request_id, str) or not request_id.strip():
                raise CatalogError("bad_request", {"field": "request_id"})
            request_id = request_id.strip()
            if not _is_int(minute):
                raise CatalogError("bad_request", {"field": "minute",
                                                   "value": minute})
            canonical = self._clean_arrivals(arrivals)
            prev = self.data["checkins"].get(request_id)
            if prev is not None:
                if prev["minute"] == minute and prev["arrivals"] == canonical:
                    return copy.deepcopy(prev["receipt"]), False
                raise CatalogError(
                    "duplicate_request",
                    {"request_id": request_id,
                     "why": "same request id with a different minute or "
                            "arrival list"}, status=409)
            expected = self._next_settle_minute()
            if expected is None:
                raise CatalogError("nothing_to_settle",
                                   {"why": "no unsettled open session"},
                                   status=409)
            if minute != expected:
                raise CatalogError("wrong_minute",
                                   {"expected": expected, "got": minute},
                                   status=409)
            want = {str(s["id"]) for s in self._sessions()
                    if not s["closed"] and s["open"] == minute}
            if set(canonical) != want:
                raise CatalogError(
                    "bad_arrivals",
                    {"why": "list every open session opening at this minute",
                     "expected_sessions": sorted(want, key=int),
                     "got": sorted(canonical)}, status=400)
            problems = []
            listed = []
            seen = set()
            for sid_s in sorted(canonical, key=int):
                sid = int(sid_s)
                for gid in canonical[sid_s]:
                    if gid in seen:
                        problems.append({"group": gid,
                                         "why": "listed_twice"})
                        continue
                    seen.add(gid)
                    g = self.data["groups"].get(gid)
                    if g is None:
                        problems.append({"group": gid,
                                         "why": "unknown_group"})
                    elif g["status"] != SCHEDULED or not g["plan"] \
                            or g["plan"][0]["session"] != sid:
                        problems.append({"group": gid, "session": sid,
                                         "why": "not_reserved_or_not_turn"})
                    else:
                        listed.append((sid, gid))
            if problems:
                raise CatalogError("invalid_checkin",
                                   {"problems": problems}, status=409)

            listed_ids = {gid for _, gid in listed}
            checked_in = []
            for sid, gid in listed:
                g = self.data["groups"][gid]
                stop = dict(g["plan"][0])
                stop["checked_minute"] = minute
                g["visited"].append(stop)
                checked_in.append({"group": gid, "session": sid,
                                   "exhibit": stop["exhibit"]})
            settled_sids = {int(k) for k in canonical}
            absent = []
            for g in self._groups_by_seq():
                if g["status"] != SCHEDULED or not g["plan"]:
                    continue
                if g["plan"][0]["session"] in settled_sids \
                        and g["id"] not in listed_ids:
                    g["status"] = ENDED
                    g["end_reason"] = END_ABSENT
                    g["plan"] = []
                    absent.append(g["id"])
            self.data["last_settled_minute"] = minute
            self._replan()
            receipt = {
                "request_id": request_id,
                "minute": minute,
                "arrivals": canonical,
                "settled_sessions": sorted(settled_sids),
                "checked_in": sorted(checked_in,
                                     key=lambda r: (r["session"],
                                                    r["group"])),
                "absent": absent,
                "last_settled_minute": minute,
                "replan": self._replan_summary(),
            }
            self.data["checkins"][request_id] = {
                "minute": minute, "arrivals": canonical, "receipt": receipt}
            self.data["settled"].append(request_id)
            self._save()
            return copy.deepcopy(receipt), True

    # -- re-planning ---------------------------------------------------------
    def _replan(self):
        last = self.data["last_settled_minute"]
        pool = {}
        by_exhibit = {}
        for s in self._sessions():
            if s["closed"] or s["open"] <= last:
                continue
            pool[s["id"]] = s["capacity"]
            by_exhibit.setdefault(s["exhibit"], []).append(s)
        for exhibit in by_exhibit:
            by_exhibit[exhibit].sort(key=lambda s: (s["open"], s["id"]))
        walks = self.data["walks"]
        active = [g for g in self._groups_by_seq() if g["status"] != ENDED]
        # checked-in groups first (complete continuations), then the rest
        ordered = [g for g in active if g["visited"]] + \
                  [g for g in active if not g["visited"]]
        for g in ordered:
            remaining = g["route"][len(g["visited"]):]
            if not remaining:
                g["status"] = ENDED
                g["end_reason"] = END_COMPLETED
                g["plan"] = []
                continue
            if g["visited"]:
                last_stop = g["visited"][-1]
                walk = walks.get(last_stop["exhibit"], {}).get(remaining[0])
                if walk is None:
                    g["status"] = WAITLISTED
                    g["plan"] = []
                    continue
                earliest = last_stop["close"] + walk
            else:
                earliest = g["earliest_open"]
            itinerary = _best_itinerary(remaining, earliest,
                                        g["latest_end"], g["size"], pool,
                                        by_exhibit, walks)
            if itinerary is None:
                g["status"] = WAITLISTED
                g["plan"] = []
            else:
                g["status"] = SCHEDULED
                g["plan"] = itinerary
                for stop in itinerary:
                    pool[stop["session"]] -= g["size"]

    def _replan_summary(self):
        scheduled, waitlisted = [], []
        for g in self._groups_by_seq():
            if g["status"] == SCHEDULED:
                scheduled.append(g["id"])
            elif g["status"] == WAITLISTED:
                waitlisted.append(g["id"])
        return {"scheduled": scheduled, "waitlisted": waitlisted}

    # -- views -----------------------------------------------------------
    def _session_view(self, s):
        reserved, attended = 0, 0
        groups, attended_groups = [], []
        for g in self._groups_by_seq():
            if any(stop["session"] == s["id"] for stop in g["plan"]):
                reserved += g["size"]
                groups.append(g["id"])
            if any(stop["session"] == s["id"] for stop in g["visited"]):
                attended += g["size"]
                attended_groups.append(g["id"])
        return {"id": s["id"], "exhibit": s["exhibit"], "open": s["open"],
                "close": s["close"], "capacity": s["capacity"],
                "closed": s["closed"],
                "settled": s["open"] <= self.data["last_settled_minute"],
                "reserved": reserved, "attended": attended,
                "remaining": s["capacity"] - reserved - attended,
                "groups": groups, "attended_groups": attended_groups}

    def sessions_view(self):
        with self._lock:
            return {"sessions": [self._session_view(s)
                                 for s in self._sessions()]}

    def walks_view(self):
        with self._lock:
            walks = []
            for src in sorted(self.data["walks"]):
                for dst in sorted(self.data["walks"][src]):
                    walks.append({"from": src, "to": dst,
                                  "minutes": self.data["walks"][src][dst]})
            return {"walks": walks}

    def _group_view(self, gid):
        g = self._group(gid)
        return {"id": g["id"], "size": g["size"], "route": list(g["route"]),
                "earliest_open": g["earliest_open"],
                "latest_end": g["latest_end"],
                "status": g["status"], "end_reason": g["end_reason"],
                "visited": copy.deepcopy(g["visited"]),
                "plan": copy.deepcopy(g["plan"]),
                "next_stop": copy.deepcopy(g["plan"][0]) if g["plan"]
                else None,
                "progress": {"visited": len(g["visited"]),
                             "total": len(g["route"])}}

    def group_view(self, gid):
        with self._lock:
            return self._group_view(gid)

    def groups_view(self, status=None):
        with self._lock:
            groups = [self._group_view(g["id"])
                      for g in self._groups_by_seq()
                      if status is None or g["status"] == status]
            return {"groups": groups}

    def checkins_view(self):
        with self._lock:
            return {"checkins": [
                copy.deepcopy(self.data["checkins"][rid]["receipt"])
                for rid in self.data["settled"]]}

    def day_view(self):
        with self._lock:
            last = self.data["last_settled_minute"]
            counts = {SCHEDULED: 0, WAITLISTED: 0, ENDED: 0}
            for g in self.data["groups"].values():
                counts[g["status"]] += 1
            return {
                "last_settled_minute": None if last == NEVER_SETTLED else last,
                "next_settle_minute": self._next_settle_minute(),
                "groups": counts,
                "sessions": {
                    "total": len(self.data["sessions"]),
                    "closed": sum(1 for s in self.data["sessions"].values()
                                  if s["closed"]),
                },
                "checkins": len(self.data["settled"]),
            }
