"""Deterministic content tokens for frames and accounts."""

from __future__ import annotations

from .hashing import token8, token16


def frame_body(narration, seg, host):
    """Pseudo audio of a host frame; both narrators share it for one
    (segment, host) pair, which is what makes a duplicate audible frame
    recognizable as repetition."""
    return token8("body", narration, seg, host)


def frame_account(narration, seg, eid, track, aud, host, a0):
    """Account binding: source entry, narrator, audible instant, mapping."""
    return token16("acct", narration, seg, eid, track, aud, host, a0)
