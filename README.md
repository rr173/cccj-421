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
  api/guide.py          HTTP routes for the program layer
  server.py             stdlib HTTP API
  tests/                unit, API and end-to-end tests
  tools/make_artifacts.py
  tools/demo_program.py end-to-end program demo (see below)
  artifacts/            generated JSON reports (checked in)
  docs/CONTRACT.md      detailed semantics of the rehearsal
  docs/PROGRAM.md       guide-board program API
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

## Running

All commands work under isolated Python (`-I`), so no site-packages or
current-directory imports are involved:

```bash
python3 -I aquarium/tests/run_all.py          # 84 tests
python3 -I aquarium/tools/demo_program.py     # program demo (asserts)
python3 -I aquarium/tools/make_artifacts.py   # regenerate artifacts/
python3 -I aquarium/server.py --port 8765     # HTTP API
```

HTTP endpoints: `/api/health`, `/api/scenario`, `/api/stream?now=<us>`,
`/api/final`, `/api/tracks/<1|2>`, `/api/receipts/<1|2>`, `/api/bus`,
`/api/restarts`, `/api/artifacts/<name>`, plus the guide-board routes
`/api/guide/channels`, `/api/guide/materials`, `/api/guide/clips`,
`/api/guide/grants`, `/api/guide/releases`, `/api/guide/pub/release`,
`/api/guide/pub/play` (details in `docs/PROGRAM.md`).

Everything is deterministic: repeated runs produce byte-identical JSON,
independent of `PYTHONHASHSEED` (hashing uses FNV-1a directly).
