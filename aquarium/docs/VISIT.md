# Group-visit API: reservations and on-site check-in

The rehearsal backend keeps its original endpoints untouched.
`aquarium/engine/visit.py` adds the group-visit layer and
`aquarium/api/visit.py` exposes it over HTTP.  Simulated time is
**integer minutes** of one operating day.

| actor | how it identifies |
|---|---|
| staff (馆务) | `"role": "curator"` in the JSON body, or header `X-Role: curator` |
| teacher / group | no identity needed -- the original reservation number (`G0001`, ...) is the key |

Errors are JSON `{"error": "<code>", "detail": {...}}` with a stable
code (`registration_closed`, `unknown_exhibit`, `session_locked`,
`wrong_minute`, `invalid_checkin`, `duplicate_request`,
`already_ended`, ...).

## The day: sessions and walking minutes

Registered by the staff **before the first group application is
accepted** (`registration_closed` afterwards).  Each session gets a
fixed sequential number.

`POST /api/visit/sessions` (staff) — one session or a batch:

```json
{"role": "curator", "sessions": [
  {"exhibit": "reef", "open": 540, "close": 580, "capacity": 30},
  {"exhibit": "kelp", "open": 600, "close": 640, "capacity": 20}]}
```

`POST /api/visit/walks` (staff) — directed walking minutes between
exhibits (register both directions if needed):

```json
{"role": "curator", "walks": [{"from": "reef", "to": "kelp", "minutes": 10}]}
```

`GET /api/visit/sessions` — every session with `closed`, `settled`
(open minute already settled), `reserved`/`attended`/`remaining` seats
and the groups holding them.  `GET /api/visit/walks` — the walk list.
`GET /api/visit/day` — `last_settled_minute`, `next_settle_minute`,
group counts by status.

## Applications

`POST /api/visit/groups` (open) — the group applies with its party
size, the exhibits in visiting order (each exhibit once), the earliest
open minute it can start and the latest close minute it can stay:

```json
{"size": 12, "route": ["reef", "kelp", "otters"],
 "earliest_open": 540, "latest_end": 780}
```

The reply is the group view (below).  The whole group enters and leaves
every stop together; stop *n+1* never opens before stop *n* closes plus
the walking minutes; the summed party sizes reserved for one session
never exceed its capacity.  A group that cannot get a complete
itinerary is `waitlisted`.

`GET /api/visit/groups` (optional `?status=scheduled|waitlisted|ended`)
and `GET /api/visit/groups/<id>` — the teacher's query with the
original reservation number:

```json
{"id": "G0001", "status": "scheduled", "end_reason": null,
 "visited": [{"exhibit": "reef", "session": 1, "open": 540,
              "close": 580, "checked_minute": 540}],
 "plan": [{"exhibit": "kelp", "session": 3, "open": 600, "close": 640}],
 "next_stop": {"exhibit": "kelp", "session": 3, "open": 600, "close": 640},
 "progress": {"visited": 1, "total": 3}}
```

* `visited` — checked-in stops (facts, kept by every re-plan);
* `plan` / `next_stop` — the reserved stops that have not opened yet;
* `status` — `scheduled`, `waitlisted` or `ended`;
* `end_reason` — `completed` (visited every stop), `absent` (reserved a
  settled session but never arrived) or `cancelled` (ended by staff).

## Closing and restoring sessions, ending reservations

`POST /api/visit/sessions/<id>/close` and
`POST /api/visit/sessions/<id>/restore` (staff) — only for sessions
whose open minute is **later than the last settled minute**
(`session_locked` otherwise).  `POST /api/visit/groups/<id>/end`
(staff) ends a reservation and releases its unused seats.

Every application, session change, reservation end and check-in
settlement re-plans every group still needing visits from scratch:

1. first as many already checked-in groups as possible get a complete
   continuation (from the last attended session's close minute and
   exhibit, plus the walking minutes);
2. then as many not-yet-started groups as possible get a complete
   itinerary;
3. ties go to the earlier application; each group receives the
   itinerary that compares stop by stop with the earlier open minute
   and then the lower session number.

Sessions at or before the last settled minute never take part again.

## Check-in settlement

`POST /api/visit/checkins` (staff) — settle one open minute.  The day
is settled in strictly increasing open-minute order, starting from the
earliest unsettled open session (`wrong_minute` names the expected
minute; `GET /api/visit/day` shows it as `next_settle_minute`).  The
`arrivals` object must list **every open session opening at that
minute**; empty lists are allowed:

```json
{"role": "curator", "request_id": "ck-600", "minute": 600,
 "arrivals": {"2": [], "3": ["G0001"]}}
```

Only a group that reserved that session and whose turn it is may check
in; one invalid entry refuses the whole batch (`invalid_checkin` with
`detail.problems`) and nothing is applied.  A group that reserved a
session settled at that minute but is not listed becomes `absent`: its
day ends and its later seats are released.  Checked-in stops become
fact.

The receipt (`201`) records the settled sessions, the checked-in and
absent groups and the re-plan summary.  Re-submitting the same
`request_id` with the same minute and list returns the original receipt
(`200`); the same request number with a different minute or list is
refused (`409 duplicate_request`).  `GET /api/visit/checkins` lists all
receipts in settlement order.

## Consistency

The ledger holds one lock around every complete operation (mutation +
re-plan + durable write) and persists atomic JSON snapshots to
`aquarium/state/visit.json`, so concurrent requests and restarts only
ever observe completely applied check-ins, itineraries and quotas, and
one seat is never promised to two groups at once.

## Try it

```bash
python3 -I aquarium/server.py --port 8765
curl -s localhost:8765/api/visit/day
curl -s -XPOST localhost:8765/api/visit/sessions -H'X-Role: curator' -d '
 {"sessions":[{"exhibit":"reef","open":540,"close":580,"capacity":30},
              {"exhibit":"kelp","open":600,"close":640,"capacity":20}]}'
curl -s -XPOST localhost:8765/api/visit/walks -H'X-Role: curator' -d '
 {"from":"reef","to":"kelp","minutes":10}'
curl -s -XPOST localhost:8765/api/visit/groups -d '
 {"size":10,"route":["reef","kelp"],"earliest_open":540,"latest_end":700}'
curl -s -XPOST localhost:8765/api/visit/checkins -H'X-Role: curator' -d '
 {"request_id":"ck-540","minute":540,"arrivals":{"1":["G0001"]}}'
curl -s localhost:8765/api/visit/groups/G0001
```

`python3 -I aquarium/tools/demo_visit.py` runs the full closure story
in-process with assertions.
