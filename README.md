# Aquarium Narration Rehearsal Backend

A simulated back office for an aquarium's two-machine narration rehearsal.
Nothing here opens a real audio device: audio is represented by **integer
frame indices**, and every "machine" is a deterministic simulation peer.

```
 host-1  ── plan, presses, announcements, finalization
   │
   ├─▶ nar-alpha (track 1) ──┐
   └─▶ nar-beta  (track 2) ──┤  serialized simulated bus (latency + losses)
                             ▼
                          aud-1  (listener / auditing machine)
                             │  append-only receipt log
                             ▼
                    streaming joins + final join
```

Two narrators play the same narration segments, alternating the primary
role.  Each narrator rebuilds its own audio stream into messages
(segment, audible instant, host frame, content token).  The listener stores
receipts and joins them.  The host can pre-announce a segment start; the
new segment may start sounding before the old one has finished, in which
case both tracks are kept at that instant.  A cut never waits for the
listener to finish organizing the old segment.

## Clocks and frames

* audible frame `a` is a 1-based integer; frame `a` starts at simulated
  microsecond `a * 1000`;
* a player sample `t` (0-based) starts at `t * 1000` and sounds at audible
  frame `t + 1`;
* one **stream entry** plays a segment from a host position:
  `host(a) = host0 + (a - a0)`.  Entries never overlap on one narrator and
  never repeat a host frame.  A restart selects a new `host0` (late join),
  it never replays from the beginning;
* the audience join keys everything by the audible instant, never by arrival
  order or sequence numbers.

## What the scenario demonstrates

| requirement | where it happens |
|---|---|
| duplicate frames | re-sends of `320..329` (beta) and `1100..1109` (alpha); merged to one entry per track/instant |
| two sound tracks at one instant | beta starts segment 4 at 701 while alpha still sounds segment 3 until 801; both kept for `701..801` |
| audio cleared but previously received | listener clears its audio store for `720..729`; receipts remain (`audio_cleared`) and the receiver stops saving for `740..759` (`saving_stopped`) |
| planned to sound but never received | beta plays `400..430` but the link drops them (gap, not empty); listener restart loses in-flight `890..919` on beta (gap, never invented) |
| planned start announced but never sounded | alpha absorbed press `935` while restarting; the announcement exists, no audio is claimed |
| three-machine restart recovery | host re-reads the durable plan; both narrators resume with late joins; the listener loses only uncommitted rows |

Per-row states: `content`, `audio_cleared`, `saving_stopped`, `silent`
(declared downtime), `gap` (played/accepted but never received), `missing`
(history older than the durable prefix, unrecoverable), `idle`.

In this scenario no row is `missing`: every frame that reached the listener
is either content, cleared-audio or a stopped-saving receipt, and every
frame that did not reach it is a `gap`.

## Final join timing

The final join is allowed to wait for real receipts and completes no later
than `narration_end + FINAL_GRACE` frames (1291 + 90 = 1381 ms of simulated
time) after the bus delivered every recoverable message.  It is not affected
by how long the listener takes to organize an old segment.

## Layout

```
aquarium/
  engine/scenario.py    plan, played ledgers, impairments, downtime
  engine/machines.py    Narrator, Listener (append-only receipts), Bus
  engine/join.py        streaming/final joins and row states
  engine/restart.py     three-machine restart recovery checks
  engine/runner.py      deterministic rehearsal runner
  engine/btoken.py      content + account tokens
  engine/program.py     guide-board programs: materials, clip versions,
                        releases, per-channel grants, playback
  engine/visit.py       group visits: sessions, walks, applications,
                        re-planning, check-in settlement
  engine/receiver.py    guide receivers: offline per-counter desks,
                        center reconciliation, deposits and refunds
  api/guide.py          HTTP routes for the program layer
  api/visit.py          HTTP routes for the group-visit layer
  api/receiver.py       HTTP routes for the receiver loan/deposit layer
  server.py             stdlib HTTP API
  tests/                unit, API and end-to-end tests
  tools/make_artifacts.py
  tools/demo_program.py end-to-end program demo (see below)
  tools/demo_visit.py   closure-and-replan visit demo (see above)
  tools/demo_receiver.py offline loans + scrambled reconciliation demo
  artifacts/            generated JSON reports (checked in)
  docs/CONTRACT.md      detailed semantics of the rehearsal
  docs/PROGRAM.md       guide-board program API
  docs/VISIT.md         group-visit reservation and check-in API
  docs/RECEIVER.md      receiver loans, counter/center reconciliation API
```

## Guide-board programs

On top of the rehearsal the back office cuts material out of the saved
narration, edits clips, publishes them to a channel and plays them back
muted by the channel's grants:

* **materials** are numbered, immutable integer-frame arrays; a curator
  uploads them or copies a range of audio the listener really saved
  (`POST /api/guide/materials/copy`; any cleared, stopped-saving, lost or
  unreceived frame refuses the whole copy);
* **clip versions** are saved by editors and are immutable: a crop of a
  material, a crop of an already saved version, a concatenation, or an
  equal-length overlay whose layers are summed frame by frame; the same
  selection may be used at several positions and on several layers;
* a **release** fixes one clip version, one interval, its duration, positions
  and layer values to one channel; publishing the same name again never
  changes an old release number;
* **grants** are per channel *and* per material, replaced as a whole list of
  original material frames; a release only requires the frames its interval
  actually uses;
* **playback** is done by the channel with its local token, over an interval
  relative to the release; authorization is read at playback time from one
  complete snapshot.  A lost original frame mutes only that layer's
  contribution at that instant -- positions, other layers and integer sums
  stay -- and each tick is reported as `fully_audible`,
  `partially_muted` or `fully_muted` purely from authorization, even when
  the integer sum is zero.  Restoring a grant makes the same old release
  play the original content again; a grant change on one channel never
  touches another.

The catalog (clip versions, release numbers, grants) is stored in
`aquarium/state/programs.json` by the server and survives a restart.

`python3 -I tools/demo_program.py` shows the required story: a material is
cropped inside a saved version, that crop and an overlay place the same
original frames in several program positions, then part of the material
is revoked for one channel only -- only that channel's playback loses
those contributions, and re-granting restores it.

## Group visits: reservations and on-site check-in

Alongside the rehearsal and the programs, the back office runs one
operating day of school-group visits in integer minutes
(`aquarium/engine/visit.py`, HTTP routes under `/api/visit/`, details in
`docs/VISIT.md`):

* the staff registers the day's **sessions** (fixed number, open/close
  minute, capacity) and the **walking minutes** between exhibits before
  the first application;
* a **group** applies with its party size, its exhibits in order (each
  once) and its earliest-open / latest-close window; stops must chain
  through the walking minutes and never exceed a session's capacity --
  groups that cannot get a complete itinerary are waitlisted;
* the staff settles the day's open sessions in open-minute order,
  submitting the actually arrived groups per session (empty lists
  allowed); invalid entries refuse the whole batch, no-shows are marked
  absent and release their later seats, and check-in requests are
  idempotent (`request_id` + minute + list replays the original
  receipt);
* sessions can be closed and restored (only while they open later than
  the last settled minute) and reservations can be ended; every change
  re-plans everyone: checked-in groups first (their checked-in stops
  are facts and the continuation starts from the last attended
  session), then not-yet-started groups, earlier applications first,
  each group taking the stop-by-stop earliest itinerary.

The visit store (`aquarium/state/visit.json`) is durable and every
operation is atomic under one lock, so concurrent requests and restarts
only observe completely applied check-ins, itineraries and quotas.

`python3 -I aquarium/tools/demo_visit.py` shows the required story: a
group checks in at its first stop, a session closes, and the re-plan
keeps the in-house group's complete continuation while a not-yet-arrived
group is waitlisted -- until the closure is lifted.

## Guide receivers: offline loans, deposits and center reconciliation

The same back office also runs the entrance/exit guide-receiver service
(`aquarium/engine/receiver.py`, HTTP routes under `/api/receiver/`, details
in `docs/RECEIVER.md`).  It simulates **two independent state machines**
with no real device or payment system:

* each **counter** (`CounterDesk`, one durable JSON file per counter) works
  fully offline and knows only the devices it holds and the borrow/return
  facts it has observed.  It lends only a device its own books hold as
  `available`; every loan gets an independent namespaced number
  (`L-C01-0001`, …) and a checksummed portable receipt recording the
  payer, the actual deposit in integer cents and the agreed return
  counter.  The agreed counter verifies the receipt and records a cleaning
  fee `0..deposit`; the device is available for immediate re-lending.  Other
  counters refuse the return, and an old receipt or repeated return can
  never settle a loan twice; lend/return requests are idempotent by
  `request_id` (same content replays the original result, changed content is
  refused).  Counter restarts keep all of it valid;
* the **center** (`CenterLedger`, one durable JSON snapshot) later receives
  the counters' immutable facts via `sync` or raw `ingest`.  Uploads may be
  duplicated or arbitrarily reordered (a re-borrow can arrive before the
  previous return).  The center rebuilds, per device, the longest confirmed
  handoff continuation from the registered starting counter and lists the
  gap records (`missing_return`, `unplaced_loan`, `orphan_return`,
  `return_counter_mismatch`, …).  Confirmed history and deposits are
  first-write-wins and never overwritten by late records;
* finance queries every loan's deposit, deduction and
  `pending_refund`/`refunded` state and confirms a simulated refund of
  `deposit - cleaning_fee` to the **original payer**.  A refund is created
  only when the return matches its original loan **and** the device
  handoff chain is complete; each loan is refunded at most once, and
  confirmed refunds survive center restarts and old-record redelivery.
  Ingest, confirmation and queries run concurrently under locks.

`python3 -I aquarium/tools/demo_receiver.py` drives the required story
over HTTP with the single device `RCV-01`: Alice borrows at entrance C01
(10000c, return C02), C02 returns it offline with a 200c fee and immediately
re-lends it to Bob (5000c, return C01), C01 returns it with a 500c fee; the
four facts are then uploaded in scrambled order (`L2` first, `R1` last)
while the gap view closes step by step; the center settles Alice's 9800c
and Bob's 4500c refunds to their own payers, duplicates change nothing,
and a backend restart preserves the books and the confirmed refunds.

## Running

All commands work under isolated Python (`-I`), so no site-packages or
current-directory imports are involved:

```bash
python3 -I aquarium/tests/run_all.py          # 141 tests
python3 -I aquarium/tools/demo_program.py     # program demo (asserts)
python3 -I aquarium/tools/demo_visit.py       # visit closure demo (asserts)
python3 -I aquarium/tools/demo_receiver.py    # receiver loan/reconciliation demo
python3 -I aquarium/tools/make_artifacts.py   # regenerate artifacts/
python3 -I aquarium/server.py --port 8765     # HTTP API
```

HTTP endpoints: `/api/health`, `/api/scenario`, `/api/stream?now=<us>`,
`/api/final`, `/api/tracks/<1|2>`, `/api/receipts/<1|2>`, `/api/bus`,
`/api/restarts`, `/api/artifacts/<name>`, plus the guide-board routes
`/api/guide/channels`, `/api/guide/materials`, `/api/guide/clips`,
`/api/guide/grants`, `/api/guide/releases`, `/api/guide/pub/release`,
`/api/guide/pub/play` (details in `docs/PROGRAM.md`), the
group-visit routes `/api/visit/day`, `/api/visit/sessions` (and
`.../<id>/close` / `.../<id>/restore`), `/api/visit/walks`,
`/api/visit/groups` (and `.../<id>` / `.../<id>/end`) and
`/api/visit/checkins` (details in `docs/VISIT.md`), and the receiver
routes `/api/receiver/counters`, `/api/receiver/devices`,
`/api/receiver/counters/<id>` (and `/devices`, `/loans`, `/loans/<loan>`,
`/returns`, `/returns/<loan>`, `/outbox`, `/lend`, `/return`, `/sync`),
`/api/receiver/center/devices[/<device>]`,
`/api/receiver/center/reconciliation`, `/api/receiver/center/facts`,
`/api/receiver/center/ingest`, `/api/receiver/finance/loans`,
`/api/receiver/finance/refunds` and
`/api/receiver/finance/refunds/<loan>/confirm` (details in
`docs/RECEIVER.md`).

Everything is deterministic: repeated runs produce byte-identical JSON,
independent of `PYTHONHASHSEED` (hashing uses FNV-1a directly).
