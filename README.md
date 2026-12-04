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
  server.py             stdlib HTTP API
  tests/                unit, API and end-to-end tests
  tools/make_artifacts.py
  artifacts/            generated JSON reports (checked in)
  docs/CONTRACT.md      detailed semantics
```

## Running

All commands work under isolated Python (`-I`), so no site-packages or
current-directory imports are involved:

```bash
python3 -I aquarium/tests/run_all.py          # 50 tests
python3 -I tools/make_artifacts.py            # regenerate artifacts/
python3 -I aquarium/server.py --port 8765     # HTTP API
```

HTTP endpoints: `/api/health`, `/api/scenario`, `/api/stream?now=<us>`,
`/api/final`, `/api/tracks/<1|2>`, `/api/receipts/<1|2>`, `/api/bus`,
`/api/restarts`, `/api/artifacts/<name>`.

Everything is deterministic: repeated runs produce byte-identical JSON,
independent of `PYTHONHASHSEED` (hashing uses FNV-1a directly).
