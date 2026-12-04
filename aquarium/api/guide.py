"""HTTP routes for the guide-board program layer.

Everything here is plain data in / JSON out.  The routes call
``aquarium.engine.program.ProgramLedger``; roles and channel tokens are
simulated locally as the task allows:

* curator routes need ``"role": "curator"`` (or header ``X-Role``);
* editor routes need ``"role": "editor"`` (or header ``X-Role``);
* playback needs the channel token (``channel`` + ``token`` or header
  ``X-Channel`` / ``X-Channel-Token``), never the curator role.
"""

from __future__ import annotations

from urllib.parse import parse_qs

from ..engine.program import CatalogError


def _int(value, name):
    if type(value) is bool:
        raise CatalogError("bad_request", {"field": name, "value": value})
    try:
        return int(value)
    except (TypeError, ValueError):
        raise CatalogError("bad_request",
                           {"field": name, "value": value,
                            "why": "integer required"})


def _lenient_int(value):
    """Query-string numbers: absent/invalid become None."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _identity(body, headers):
    role = body.get("role") or headers.get("X-Role")
    channel = body.get("channel") or headers.get("X-Channel")
    token = body.get("token") or headers.get("X-Channel-Token")
    return role, channel, token


PLAYBACK_ROUTES = {"/api/guide/pub/play"}


def dispatch(ledger, method, path, query, body, headers=None):
    """Return (status, payload).  Raises CatalogError for refusals."""
    headers = headers or {}
    if path in PLAYBACK_ROUTES:
        role, channel, token = _identity(body, headers)
        known = ledger.data["channels"].get(channel)
        ok = known is not None and token == known["token"]
        if not ok:
            raise CatalogError("bad_channel_identity",
                               {"channel": channel}, status=403)
    else:
        role, channel, token = _identity(body, headers)

    rel_inc = "/api/guide/pub/release" in path or \
        path == "/api/guide/pub/release/withdraw"

    if method == "GET":
        if path == "/api/guide/channels":
            return 200, ledger.channels()
        if path == "/api/guide/channels/tokens":
            _curator(role)
            return 200, {"channels": [
                {"id": c["id"], "name": c["name"], "token": c["token"]}
                for c in _channels(ledger)]}
        if path == "/api/guide/materials":
            return 200, ledger.materials()
        if path == "/api/guide/materials/narration":
            cid = (parse_qs(query).get("channel") or [None])[0]
            return 200, _narration_view(ledger, cid)
        if path.startswith("/api/guide/materials/"):
            return 200, ledger.material_view(path.rsplit("/", 1)[-1])
        if path == "/api/guide/clips":
            return 200, ledger.clips()
        if path.startswith("/api/guide/clips/"):
            parts = path.split("/")[4:]
            if len(parts) == 1:
                return 200, ledger.clip_view(parts[0])
            if len(parts) == 2:
                want = _lenient_int(parts[1].lstrip("v"))
                return 200, ledger.clip_view(
                    parts[0], want if parts[1].lstrip("v") else None)
            raise CatalogError("unknown_path", {"path": path}, status=404)
        if path == "/api/guide/grants":
            cid = (parse_qs(query).get("channel") or [None])[0]
            return 200, ledger.grants(cid)
        if path == "/api/guide/releases":
            cid = (parse_qs(query).get("channel") or [None])[0]
            if cid is not None:
                ledger.channel(cid)
            return 200, ledger.releases(cid)
        if path.startswith("/api/guide/releases/"):
            rid = path.rsplit("/", 1)[-1]
            return 200, ledger.release_view(rid)
        raise CatalogError("unknown_path", {"path": path}, status=404)

    if method == "POST":
        if path == "/api/guide/channels":
            return 201, ledger.create_channel(role, body.get("name"),
                                              body.get("track"))
        if path == "/api/guide/materials":
            if body.get("kind", "upload") not in ("upload", "frames"):
                raise CatalogError("bad_request",
                                   {"why": "unsupported material kind"})
            return 201, ledger.upload_material(
                role, body.get("name"), body.get("frames"),
                body.get("note"))
        if path == "/api/guide/materials/copy":
            return 201, ledger.copy_material(
                role, body.get("name"), body.get("track"),
                body.get("channel"), body.get("aud_from"),
                body.get("aud_to"))
        if path == "/api/guide/clips":
            return 201, ledger.save_clip(
                role, body.get("spec"), body.get("clip"), body.get("name"),
                body.get("clip_ref"))
        if path.startswith("/api/guide/clips/"):
            cid = path.split("/api/guide/clips/", 1)[1]
            if body.get("spec") is None and body.get("clip_ref") is None:
                raise CatalogError("bad_request", {"why": "spec required"})
            return 201, ledger.save_clip(
                role, body.get("spec"), cid, body.get("name"),
                body.get("clip_ref"))
        if path == "/api/guide/grants":
            _curator(role)
            return 200, ledger.set_grants(role, body.get("channel"),
                                          body.get("material"),
                                          body.get("ranges"))
        if path == "/api/guide/pub/release":
            return 201, ledger.release(
                role, body.get("channel"), body.get("clip"),
                body.get("version"), body.get("start", 0), body.get("end"),
                body.get("name"))
        if path == "/api/guide/pub/play":
            return 200, ledger.play(channel, body.get("release"),
                                    body.get("start"), body.get("end"))
        raise CatalogError("unknown_path", {"path": path}, status=404)

    raise CatalogError("method_not_allowed", {"method": method}, status=405)


def _curator(role):
    if (role or "").strip().lower() != "curator":
        raise CatalogError("forbidden_role",
                           {"role": role, "allowed": ["curator"]}, status=403)


def _channels(ledger):
    return [c for c in ledger.channels()["channels"]]


def _narration_view(ledger, channel=None):
    """Saved-audio availability (for choosing a copy interval)."""
    from ..engine import scenario as sc
    default_track = None
    if channel is not None:
        default_track = ledger.channel(channel)["track"]
    out = []
    for t in (1, 2):
        merged = ledger.run.listener.merged(t)
        avail = sorted(merged)
        content = sorted(a for a, r in merged.items()
                         if r.state == "content" and r.body)
        out.append({"track": t,
                    "received": [list(r) for r in _runs(avail)],
                    "saved_content": [list(r) for r in _runs(content)]})
    return {"narration": sc.NARRATION, "audible_end": sc.AUDIBLE_END,
            "default_track": default_track, "tracks": out}


def _runs(values):
    from ..engine.util import runs
    return runs(values)


