# Guide-board program API

The rehearsal backend keeps its original endpoints untouched.  On top of it,
`aquarium/engine/program.py` implements the program layer and
`aquarium/api/guide.py` exposes it over HTTP.  Roles and channel identities
are simulated locally: there is no real login, a caller simply says who it is.

| actor | how it identifies |
|---|---|
| curator (馆务员) | `"role": "curator"` in the JSON body, or header `X-Role: curator` |
| editor (编辑员) | `"role": "editor"`, or header `X-Role: editor` |
| channel (导览牌) | `"channel": "<id>"` and `"token": "<token>"`, or headers `X-Channel` / `X-Channel-Token` |

Errors are JSON `{"error": "<code>", "detail": {...}}` with a stable code
(`forbidden_role`, `narr_missing_frames`, `release_unauthorized`,
`not_your_release`, `bad_channel_identity`, ...).

## Frames and conventions

* Audio is a sequence of **integer frames**; durations are integer counts.
* Material indices are 0-based; every interval elsewhere is **0-based,
  inclusive at the start, exclusive at the end** (`[start, end)`).
* Copied narration audio is addressed by the rehearsal's **1-based audible
  frame** range (`aud_from..aud_to`, inclusive) because that is how the
  rehearsal clock identifies saved audio.  Inside a material those audible
  frames become contiguous 0-based material indices, and the mapping is kept
  in `origin_frames`.
* Release positions (`t`) are absolute within the published program, not
  within the read interval.

## Materials (immutable once registered)

`POST /api/guide/materials` — upload frames (curator)

```json
{"role": "curator", "name": "bed", "frames": [1, -2, 3], "note": "opt"}
```

`POST /api/guide/materials/copy` — copy audio the listener really saved
(curator).  Every frame in the range must have a saved `content` receipt.
A cleared, stopped-saving, lost or never-received frame refuses the whole
copy; nothing is registered.

```json
{"role": "curator", "name": "depth", "track": 2,
 "aud_from": 701, "aud_to": 710}
```

`detail.missing` lists the unusable audible frames as inclusive runs, and
`detail.reasons` explains them (`not_received`, `audio_cleared`,
`saving_stopped`).  A channel may be named instead of a track:
`{"channel": "channel-2", ...}` uses that channel's rehearsal track.

`GET /api/guide/materials` — list; `GET /api/guide/materials/<id>` — full
frames; `GET /api/guide/materials/narration` — per track, the received and
saved-content runs (use this to pick a copy interval).

## Clip versions (immutable, independently numbered)

Clips are built only by editors.  `POST /api/guide/clips` creates a clip
(numbered `c-00001`, version 1); `POST /api/guide/clips/<clip>` appends a
new version to that clip.  A spec is one of:

| op | shape | meaning |
|---|---|---|
| `seg` | `{"seg": "<material>"}` or `{"seg": {"clip": "<clip>", "version": n}}` | the whole of a material or of a **saved clip version** |
| `part` | `{"part": {"src": <reference>, "start": a, "end": b}}` | `[a, b)` of a reference — this is how a crop nests in another crop |
| `tile` | `{"tile": {"src": <reference>, "start": a, "end": b, "count": k}}` | repeat that crop k times |
| `seq` | `{"seq": [spec, spec, ...]}` | concatenate |
| `mix` | `{"mix": [spec, spec, ...]}` | equal-length layers, integer frame sums at every instant (叠播) |

A reference is a material id, a clip id (latest version), or
`{"clip": id, "version": n}` — always a *saved* version, never a
forward reference.  `{"clip_ref": ...}` is a shorthand for `{"seg": ...}`.
The same selection may appear at several positions or on several layers.

`GET /api/guide/clips` lists clips/versions; `GET /api/guide/clips/<clip>`
returns the latest version with `frames` and `pieces` (per tick, the list of
`[material_id, material_frame]` layers), and `GET /api/guide/clips/<clip>/<version>`
returns a specific saved version.

## Grants (per channel, per material)

`POST /api/guide/grants` — curator.  Replaces the whole list for one
channel/material pair; `[]` revokes everything.

```json
{"role": "curator", "channel": "channel-1", "material": "m-00001",
 "ranges": [[0, 1], [4, 9]]}
```

Ranges are inclusive `[lo, hi]` **original material frame indices**.  Ranges
outside `0..duration-1` are refused.  The reply contains `revision`, which
increases on every set.  `GET /api/guide/grants?channel=<id>` lists grants.

## Releases

`POST /api/guide/pub/release` — curator publishes a clip version to one
channel over an interval of the clip.

```json
{"role": "curator", "channel": "channel-1", "clip": "c-00004",
 "version": 1, "start": 16, "end": 22, "name": "depth show"}
```

The release number (`rel-00001`, ...) is immutable: it fixes the interval,
the duration, every program position, the layer values and the material
frames.  Publishing the same name again — or saving newer clip versions —
creates a new release and never changes an old one.

At publication **every original frame used inside the interval** must be
granted to the channel.  Frames outside the interval need no grant, so a
release of the overlay block alone is allowed when only the overlay's
frames are granted.  If something is missing the request is refused with
`release_unauthorized` and lists the materials, the ungranted frames and
their positions.

`GET /api/guide/releases?channel=<id>` lists releases;
`GET /api/guide/releases/<id>` returns the frozen arrangement.

## Playback

`POST /api/guide/pub/play` — the channel itself, using its token.

```json
{"channel": "channel-1", "token": "channel-1",
 "release": "rel-00001", "start": 16, "end": 22}
```

`start`/`end` are relative to the release's own program (defaults: the whole
release).  A release can only be read by the channel it was published to
(`not_your_release`, 403).  Authorization is evaluated at read time, and
one complete grant snapshot covers every material of the reply.

Response:

```json
{"release": "rel-00001", "channel": "channel-1",
 "release_interval": [0, 28], "request": {"start": 16, "end": 22},
 "duration": 6, "grant_revision": 3,
 "frames": [13, 14, 453550086531674460, ...],
 "statuses": ["partially_muted", "partially_muted", "fully_audible", ...],
 "runs": {"fully_audible": [[18, 21]], "partially_muted": [[16, 17]],
          "fully_muted": []},
 "fully_audible": 4, "partially_muted": 2, "fully_muted": 0,
 "ticks": [{"t": 16, "status": "partially_muted", "sum": 13,
            "nominal": 18175192630002015066, "layers": [...]}]}
```

* `sum` is the integer sum of all *authorized* layers at that instant;
* status is decided only by authorization, never by the value:
  all layers contribute → `fully_audible` (even if the integer sum is 0),
  some → `partially_muted`, none → `fully_muted`;
* a muted layer contributes 0 but keeps its place, and the other layers and
  the program position stay unchanged;
* revoking then restoring grants makes the **same release number** play the
  original content again.

## Channels and persistence

`GET /api/guide/channels` lists the two default channels (channel 1 → track
1, channel 2 → track 2).  `GET /api/guide/channels/tokens` (curator) shows
their local tokens.  `POST /api/guide/channels` (curator,
`{"name": ..., "track": 1}`) creates another channel.

`python3 -I aquarium/server.py` persists the catalog to
`aquarium/state/programs.json` (`--program-state` to choose a path).  Clip
versions, release numbers, grants and the sequence counters survive a
restart; with `--program-state ""` the store is memory-only (used by tests).
