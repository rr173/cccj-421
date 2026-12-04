# Contract: audience join semantics

This document fixes the meaning of every state and the timing rules the
engine enforces.

## Frame identity

* An audible frame `a` is an integer (1-based) at simulated time
  `a * 1000` microseconds.  A player sample `t` sounds at `t + 1`.
* A played unit is `(narrator track, segment, host frame, audible frame)`.
  The content token `body(narration, seg, host)` is shared by both
  narrators, so one narration's same host frame sounds identical on both
  machines.
* The account token additionally binds the entry (`eid`), track, audible
  frame, host frame and entry start `a0`.  It is used for cross-checking
  the announced mapping; it never creates extra audio.

## Receipts

The listener records a receipt for every frame that reaches it:

```
{track, seg, aud, host, a0, host0, body, acct, arrive_us, state, path}
```

* The log is append-only and never rewritten by the join.
* A receipt with a non-empty `body` is `content`.
* A receipt whose audio was cleared afterwards (`720..729`) is
  `audio_cleared`.
* A receipt whose audio was never saved (`740..759`) is `saving_stopped`.
* A duplicate re-send (`path=resend`) of the same `(track, aud)` merges
  into the first receipt; it never adds a second entry at that instant.

## Joined instant

A joined instant is keyed only by `aud`.  It holds **at most one entry per
source track**.  Two entries exist only when the two tracks both have
receipts at that instant (two narrators truly sounding at once).  Joined
content contains receipts only; per-track gaps are not promoted into joined
content entries.

## Per-track states

| state | condition | has audio |
|---|---|---|
| `content` | receipt, audio saved | yes |
| `audio_cleared` | receipt, audio store cleared later | no |
| `saving_stopped` | receipt, receiver stopped saving | no |
| `silent` | narrator had no stream (declared downtime) | no |
| `gap` | played or accepted, no receipt at the listener | no |
| `missing` | unrecoverable history before the durable prefix | no |
| `idle` | nothing was ever played on this track | no |

`audio_cleared` / `saving_stopped` always imply a receipt.  `gap` never
implies a receipt.  A lost in-flight write is never classified as
`audio_cleared` or `saving_stopped`.

## Timing

* A **cut** is the host's planned start of another segment.  The old
  segment's already-received frames stay in the audience history; no
  retraction happens.
* Streaming joins expose rows as receipts are committed; they never look
  ahead of arrival.
* The final join may wait for real receipts, but completes within
  `FINAL_GRACE` (90 frames) after narration end once all recoverable
  messages were delivered.  Organizing the old segment on the listener is
  not on this path.

## Restart rules

* Host: re-reads the durable plan byte-identically, resumes the same
  absolute clock; it does not replay announcements.
* Narrator: resumes at a host position derived from durable audio state
  (late join).  The new entry must not repeat any host frame it already
  played; down windows are declared and produce `silent`, not `missing`.
* Listener: uncommitted (in-flight) writes are lost on restart.  They are
  `gap`, never an empty receipt.  All committed receipts survive.
