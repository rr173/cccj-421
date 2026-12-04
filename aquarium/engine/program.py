"""Programs for the electronic guide board.

This module is the back office on top of the rehearsal: it cuts material out
of the rehearsal's saved audio, edits clips (versions), publishes them to a
guide-board channel and plays a published program back under a channel
identity, muted per instant by the channel's grants.

Vocabulary (all durations are integer frame counts):

* **material** -- an immutable, numbered array of integer frames.  It is
  either uploaded directly or copied from the audio that the rehearsal
  listener *actually saved* for one track and one audible-frame range.  Once
  registered neither its number nor its frame content can change.
* **clip version** -- an immutable arrangement of selections.  A selection
  may take a whole material, a whole saved clip version, a part of either,
  or repeat a part.  Selections can be concatenated or, when they have equal
  length, mixed (summed frame by frame at every instant).  Saving a clip
  again appends a new version; old versions never change.
* **release** -- a fixed publication of one clip version and one interval of
  it to one channel.  The release number fixes the arrangement, duration and
  positions that were computed when it was published.  Releasing a
  same-named program again creates a new release and leaves old releases
  byte-identical.
* **grant** -- for one channel and one material, the inclusive ranges of
  *original material frame indices* that the channel may play.  Setting a
  grant replaces that channel/material list; an empty list revokes all.
* **playback** -- a channel reads one release over a sub-interval of the
  released program.  The reply contains the summed integer frame at every
  instant and marks that instant fully audible, partially muted or fully
  muted.  Only layers whose original frame is granted at read time
  contribute; the position of the program and the other layers are kept.

Two invariants the implementation guards directly:

1. a release or a playback takes **one** complete grant snapshot for every
   material it touches (never a mix of old and new state);
2. a release only needs grants for the original frames that its interval
   really uses -- material frames outside the used selections may stay
   unauthorised.

Everything is deterministic (no wall clock, no randomness); the store can be
persisted to JSON and reloaded, keeping clip versions, release numbers and
grants.
"""

from __future__ import annotations

import copy
import json
import os

from . import scenario as sc
from .util import in_ranges, runs

MAX_FRAMES = 8000
ROLE_CURATOR = "curator"
ROLE_EDITOR = "editor"
ROLES = (ROLE_CURATOR, ROLE_EDITOR)
CHANNEL_TRACKS = (1, 2)

STATUS_AUDIBLE = "fully_audible"
STATUS_PARTIAL = "partially_muted"
STATUS_MUTED = "fully_muted"
STATUSES = (STATUS_AUDIBLE, STATUS_PARTIAL, STATUS_MUTED)

STATE_FORMAT = 1


class CatalogError(Exception):
    """A business-rule refusal with a stable code and JSON detail."""

    def __init__(self, code, detail=None, status=400):
        super().__init__(code)
        self.code = code
        self.detail = detail or {}
        self.status = status


# --------------------------------------------------------------------------
# grant snapshot
# --------------------------------------------------------------------------
class Grants:
    """One complete, immutable grant state used by a release or a read."""

    def __init__(self, revision, data):
        self.revision = revision
        # {channel: {material: ((lo, hi), ...)}}
        self.data = data

    def allowed(self, channel, material, frame):
        ranges = self.data.get(channel, {}).get(material)
        return bool(ranges) and in_ranges(frame, ranges)

    def ranges(self, channel, material):
        return [list(r) for r in self.data.get(channel, {}).get(material, ())]


def _clean_ranges(ranges, duration, code="range_out_of_bounds"):
    """Validate and merge inclusive [lo, hi] material-frame ranges."""
    if ranges is None:
        ranges = []
    if not isinstance(ranges, list):
        raise CatalogError("bad_ranges", {"ranges": ranges})
    out = []
    for pair in ranges:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise CatalogError("bad_ranges", {"range": pair})
        lo, hi = pair
        if type(lo) is not int or type(hi) is not int:
            raise CatalogError("bad_ranges", {"range": pair})
        if lo > hi:
            raise CatalogError("bad_ranges", {"range": pair,
                                              "why": "lo > hi"})
        if lo < 0 or hi >= duration:
            raise CatalogError(code, {"range": pair, "duration": duration})
        out.append([lo, hi])
    out.sort()
    merged = []
    for lo, hi in out:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return merged


def _frame_runs(values):
    """Inclusive runs of a sorted iterable of ints."""
    return runs(values)


# --------------------------------------------------------------------------
# the store
# --------------------------------------------------------------------------
def empty_state():
    return {
        "format": STATE_FORMAT,
        "channel_seq": 0,
        "material_seq": 0,
        "clip_seq": 0,
        "release_seq": 0,
        "version_seq": 0,
        "grant_rev": 0,
        "channels": {},
        "materials": {},
        "clips": {},
        "grants": {},
        "releases": {},
    }


class ProgramLedger:
    """Durable catalog + publication + playback for the guide boards."""

    def __init__(self, run, path=None):
        self.run = run
        self.path = path
        self.data = empty_state()
        if path and os.path.exists(path):
            self._load()
        self._ensure_default_channels()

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
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, self.path)

    # -- identities ------------------------------------------------------
    @staticmethod
    def _require(role, allowed=ROLES):
        role = (role or "").strip().lower()
        if role not in allowed:
            raise CatalogError("forbidden_role",
                               {"role": role,
                                "allowed": list(allowed)}, status=403)
        return role

    def _ensure_default_channels(self):
        defaults = [("channel-1", "Channel 1", 1),
                    ("channel-2", "Channel 2", 2)]
        for cid, name, track in defaults:
            if cid in self.data["channels"]:
                continue
            self._new_channel(cid, cid, name, track)

    def _new_channel(self, cid, token, name, track):
        seq = self.data["channel_seq"] + 1
        self.data["channel_seq"] = seq
        self.data["channels"][cid] = {
            "id": cid, "name": name, "track": track,
            "token": token, "created_seq": seq,
        }

    def create_channel(self, role, name, track):
        self._require(role, (ROLE_CURATOR,))
        if type(track) is not int or track not in CHANNEL_TRACKS:
            raise CatalogError("bad_track", {"track": track})
        if not isinstance(name, str) or not name.strip():
            raise CatalogError("bad_name", {"name": name})
        seq = self.data["channel_seq"] + 1
        cid = f"chan-{seq:05d}"
        while cid in self.data["channels"]:
            seq += 1
            cid = f"chan-{seq:05d}"
        self._new_channel(cid, cid, name.strip(), track)
        self._save()
        return self.channel(cid)

    def channel(self, cid):
        ch = self.data["channels"].get(cid)
        if ch is None:
            raise CatalogError("unknown_channel", {"channel": cid}, status=404)
        return copy.deepcopy(ch)

    def channels(self):
        return {"channels": [copy.deepcopy(c)
                             for c in self.data["channels"].values()]}

    # -- materials -------------------------------------------------------
    def _next(self, seq_key, prefix):
        n = self.data[seq_key] + 1
        self.data[seq_key] = n
        return f"{prefix}-{n:05d}"

    def upload_material(self, role, name, frames, note=None):
        self._require(role, (ROLE_CURATOR,))
        if not isinstance(name, str) or not name.strip():
            raise CatalogError("bad_name", {"name": name})
        if not isinstance(frames, list) or not frames:
            raise CatalogError("bad_frames", {"why": "non-empty list required"})
        if len(frames) > MAX_FRAMES:
            raise CatalogError("too_many_frames", {"limit": MAX_FRAMES,
                                                   "got": len(frames)})
        for v in frames:
            if type(v) is not int:
                raise CatalogError("bad_frames", {"frame": v,
                                                  "why": "integer required"})
            if not -(1 << 63) <= v <= (1 << 63):
                raise CatalogError("bad_frames", {"frame": v,
                                                  "why": "out of range"})
        mid = self._next("material_seq", "m")
        material = {
            "id": mid, "name": name.strip(), "kind": "upload",
            "duration": len(frames),
            "frames": [int(v) for v in frames],
            "source": {"kind": "upload", "note": note},
            "created_seq": self.data["material_seq"],
        }
        self.data["materials"][mid] = material
        self._save()
        return self.material_view(mid)

    def copy_material(self, role, name, track=None, channel=None,
                      aud_from=None, aud_to=None):
        """Copy a run of audio the rehearsal listener really saved.

        ``track`` is 1 or 2.  Optionally name the listening ``channel``
        instead (its identity is bound to the track).  ``aud_from``..
        ``aud_to`` are inclusive 1-based audible frames.  Every frame must
        have a saved *content* receipt: a cleared, stopped-saving, lost or
        never-received frame refuses the whole copy.
        """
        self._require(role, (ROLE_CURATOR,))
        if not isinstance(name, str) or not name.strip():
            raise CatalogError("bad_name", {"name": name})
        if channel is not None:
            ch = self.data["channels"].get(channel)
            if ch is None:
                raise CatalogError("unknown_channel", {"channel": channel},
                                   status=404)
            if track is None:
                track = ch["track"]
            elif type(track) is not int or track != ch["track"]:
                raise CatalogError("channel_track_mismatch",
                                   {"channel": channel, "track": track,
                                    "channel_track": ch["track"]})
        if type(track) is not int or track not in CHANNEL_TRACKS:
            raise CatalogError("bad_track", {"track": track})
        if type(aud_from) is not int or type(aud_to) is not int:
            raise CatalogError("bad_interval", {"from": aud_from,
                                                "to": aud_to})
        if aud_from < 1 or aud_to < aud_from or aud_to > sc.AUDIBLE_END:
            raise CatalogError("bad_interval",
                               {"from": aud_from, "to": aud_to,
                                "audible_end": sc.AUDIBLE_END})

        merged = self.run.listener.merged(track)
        missing = {}
        frames = []
        origins = []
        for aud in range(aud_from, aud_to + 1):
            receipt = merged.get(aud)
            if receipt is None:
                reason = "not_received"
            elif receipt.state != "content" or not receipt.body:
                reason = receipt.state
            else:
                reason = None
            if reason is not None:
                missing[aud] = reason
                continue
            frames.append(int(receipt.body, 16))
            origins.append(aud)
        if missing:
            raise CatalogError(
                "narr_missing_frames",
                {"track": track, "interval": [aud_from, aud_to],
                 "missing": _frame_runs(missing),
                 "missing_count": len(missing),
                 "reasons": sorted(set(missing.values())),
                 "why": "only audio actually saved by the listener may be "
                        "copied; cleared, stopped-saving, lost or never "
                        "received frames refuse the copy"})

        mid = self._next("material_seq", "m")
        self.data["materials"][mid] = {
            "id": mid, "name": name.strip(), "kind": "narration",
            "duration": len(frames),
            "frames": frames,
            "origin_frames": origins,
            "source": {"kind": "narration", "narration": sc.NARRATION,
                       "track": track,
                       "audible": [aud_from, aud_to],
                       "channel": channel},
            "created_seq": self.data["material_seq"],
        }
        self._save()
        return self.material_view(mid)

    def material(self, mid):
        m = self.data["materials"].get(mid)
        if m is None:
            raise CatalogError("unknown_material", {"material": mid},
                               status=404)
        return m

    def material_view(self, mid):
        return copy.deepcopy(self.material(mid))

    def materials(self):
        out = []
        for m in self.data["materials"].values():
            out.append({"id": m["id"], "name": m["name"],
                        "kind": m["kind"], "duration": m["duration"],
                        "source": copy.deepcopy(m["source"])})
        return {"materials": out}

    def _material_value(self, mid, frame):
        m = self.material(mid)
        if not 0 <= frame < m["duration"]:
            raise CatalogError("bad_state_file", {"material": mid,
                                                  "frame": frame})
        return m["frames"][frame]

    # -- clip versions ---------------------------------------------------
    def _resolve_ref(self, ref):
        """Return (kind, frames, pieces, label) for a material or clip."""
        version = None
        if isinstance(ref, dict):
            if set(ref) - {"clip", "version"}:
                raise CatalogError("bad_reference", {"reference": ref})
            cid = ref.get("clip")
            version = ref.get("version")
        elif isinstance(ref, str):
            cid = ref
        else:
            raise CatalogError("bad_reference", {"reference": ref})
        if not isinstance(cid, str):
            raise CatalogError("bad_reference", {"reference": ref})
        if cid.startswith("m-"):
            m = self.material(cid)
            if version is not None:
                raise CatalogError("bad_reference",
                                   {"reference": ref,
                                    "why": "materials have no versions"})
            pieces = [[[cid, i]] for i in range(m["duration"])]
            return ("material", m["frames"], pieces,
                    {"material": cid, "frames": m["duration"]})
        clip = self.data["clips"].get(cid)
        if clip is None:
            raise CatalogError("unknown_clip", {"clip": cid}, status=404)
        cv = self._clip_version(cid, version)
        return ("clip", cv["frames"], cv["pieces"],
                {"clip": cid, "version": cv["version"]})

    def _clip_version(self, cid, version=None):
        clip = self.data["clips"].get(cid)
        if clip is None:
            raise CatalogError("unknown_clip", {"clip": cid}, status=404)
        if version is None:
            version = clip["latest_version"]
        if type(version) is not int:
            raise CatalogError("bad_version", {"clip": cid,
                                               "version": version})
        for cv in clip["versions"]:
            if cv["version"] == version:
                return cv
        raise CatalogError("unknown_version", {"clip": cid,
                                               "version": version},
                           status=404)

    def _eval_spec(self, spec, depth=0):
        """Evaluate an arrangement to (frames, provenance pieces)."""
        if depth > 16:
            raise CatalogError("clip_too_deep", {"depth": depth})
        if not isinstance(spec, dict) or not spec:
            raise CatalogError("bad_spec", {"spec": spec})
        ops = set(spec) & {"seg", "part", "tile", "seq", "mix"}
        if len(ops) != 1:
            raise CatalogError("bad_spec", {"spec": spec,
                                            "why": "exactly one op required",
                                            "ops": sorted(ops)})
        op = ops.pop()
        if op == "seg":
            _, frames, pieces, _label = self._resolve_ref(spec["seg"])
            return list(frames), [[list(layer) for layer in tick]
                                 for tick in pieces]
        if op in ("part", "tile"):
            inner = spec[op]
            if not isinstance(inner, dict):
                raise CatalogError("bad_spec", {"spec": spec})
            _, frames, pieces, _label = self._resolve_ref(inner.get("src"))
            start, end = inner.get("start"), inner.get("end")
            if type(start) is not int or type(end) is not int:
                raise CatalogError("bad_slice", {"spec": spec})
            if start < 0 or end <= start or end > len(frames):
                raise CatalogError("bad_slice", {"spec": spec,
                                                 "length": len(frames)})
            if op == "part":
                return (list(frames[start:end]),
                        [[list(layer) for layer in tick]
                         for tick in pieces[start:end]])
            count = inner.get("count")
            if type(count) is not int or count < 1:
                raise CatalogError("bad_tile", {"spec": spec})
            return (list(frames[start:end]) * count,
                    [[list(layer) for layer in tick]
                     for tick in pieces[start:end]] * count)
        if op not in ("seq", "mix"):
            raise CatalogError("bad_spec", {"spec": spec})
        sub = spec[op]
        if not isinstance(sub, list) or not sub:
            raise CatalogError("bad_spec", {"op": op, "spec": spec})
        parts = [self._eval_spec(s, depth + 1) for s in sub]
        if op == "seq":
            frames, pieces = [], []
            for f, p in parts:
                frames.extend(f)
                pieces.extend(p)
            return frames, pieces
        # mix: equal length, frame-wise integer sum, all layers kept.
        lengths = {len(f) for f, _ in parts}
        if len(lengths) != 1:
            raise CatalogError("mix_unequal_lengths",
                               {"lengths": sorted(lengths),
                                "why": "叠播 requires equal lengths"})
        n = lengths.pop()
        frames = [0] * n
        pieces = [[] for _ in range(n)]
        for f, p in parts:
            for i in range(n):
                frames[i] += f[i]
                pieces[i].extend(p[i])
        return frames, pieces

    def save_clip(self, role, spec=None, clip=None, name=None, clip_ref=None):
        """Save a new clip or a new, independently numbered version."""
        self._require(role, (ROLE_EDITOR,))
        if clip_ref is not None and spec is not None:
            raise CatalogError("bad_request", {"why": "give spec or clip_ref"})
        if spec is None:
            spec = {"seg": clip_ref}
        if clip is not None:
            existing = self.data["clips"].get(clip)
            if existing is None:
                raise CatalogError("unknown_clip", {"clip": clip},
                                   status=404)
            if name is None:
                name = existing["name"]
            version = existing["latest_version"] + 1
        else:
            if name is not None and not (
                    isinstance(name, str) and name.strip()):
                raise CatalogError("bad_name", {"name": name})
            clip = self._next("clip_seq", "c")
            version = 1
        if not isinstance(name, str) or not name.strip():
            name = clip

        try:
            frames, pieces = self._eval_spec(spec)
        except RecursionError:                  # made-up cyclic structure
            raise CatalogError("clip_too_deep", {"spec": spec})
        if not frames:
            raise CatalogError("empty_clip", {"spec": spec})
        if len(frames) > MAX_FRAMES:
            raise CatalogError("too_many_frames",
                               {"limit": MAX_FRAMES, "got": len(frames)})

        cv = {"version": version, "name": name.strip(),
              "spec": copy.deepcopy(spec), "frames": frames,
              "pieces": pieces, "created_seq": self.data["version_seq"] + 1}
        self.data["version_seq"] += 1
        if clip not in self.data["clips"]:
            self.data["clips"][clip] = {
                "id": clip, "name": name.strip(),
                "versions": [], "latest_version": 0,
            }
        entry = self.data["clips"][clip]
        entry["versions"].append(cv)
        entry["latest_version"] = version
        entry["name"] = name.strip()
        self._save()
        return self.clip_view(clip, version)

    def clip_view(self, cid, version=None):
        cv = self._clip_version(cid, version)
        clip = self.data["clips"][cid]
        return {
            "clip": cid, "name": clip["name"],
            "version": cv["version"], "length": len(cv["frames"]),
            "latest_version": clip["latest_version"],
            "frames": list(cv["frames"]),
            "pieces": [[[mid, frame] for mid, frame in tick]
                       for tick in cv["pieces"]],
            "spec": copy.deepcopy(cv["spec"]),
            "versions": [{"version": v["version"], "length": len(v["frames"]),
                          "created_seq": v["created_seq"]}
                         for v in clip["versions"]],
        }

    def clips(self):
        return {"clips": [{"clip": c["id"], "name": c["name"],
                           "latest_version": c["latest_version"],
                           "versions": [v["version"] for v in c["versions"]]}
                          for c in self.data["clips"].values()]}

    # -- grants ----------------------------------------------------------
    def set_grants(self, role, channel, material, ranges):
        """Replace the channel/material range list (empty = revoke all)."""
        self._require(role, (ROLE_CURATOR,))
        self.channel(channel)
        m = self.material(material)
        clean = _clean_ranges(ranges, m["duration"])
        bucket = self.data["grants"].setdefault(channel, {})
        if clean:
            bucket[material] = clean
        else:
            bucket.pop(material, None)
            if not bucket:
                self.data["grants"].pop(channel, None)
        self.data["grant_rev"] += 1
        self._save()
        return self.grant_view(channel, material)

    def grant_view(self, channel, material):
        self.channel(channel)
        m = self.material(material)
        ranges = self.data["grants"].get(channel, {}).get(material, [])
        return {"channel": channel, "material": material,
                "duration": m["duration"], "ranges": [list(r) for r in ranges],
                "frames": sum(hi - lo + 1 for lo, hi in ranges),
                "revision": self.data["grant_rev"]}

    def grants(self, channel=None):
        out = []
        buckets = ([(channel, self.data["grants"].get(channel, {}))]
                   if channel is not None else self.data["grants"].items())
        if channel is not None:
            self.channel(channel)
        for cid, mats in buckets:
            for mid, ranges in mats.items():
                out.append({"channel": cid, "material": mid,
                            "ranges": [list(r) for r in ranges]})
        return {"revision": self.data["grant_rev"], "grants": out}

    def _snapshot(self):
        """One full, immutable copy of every grant (for a transaction)."""
        data = {}
        for cid, mats in self.data["grants"].items():
            data[cid] = {mid: tuple(tuple(r) for r in ranges)
                         for mid, ranges in mats.items()}
        return Grants(self.data["grant_rev"], data)

    # -- releases --------------------------------------------------------
    def release(self, role, channel, clip, version=None, start=0, end=None,
                name=None):
        self._require(role, (ROLE_CURATOR,))
        self.channel(channel)
        if end is None:
            end = len(self._clip_version(clip, version)["frames"])
        cv = self._clip_version(clip, version)
        n = len(cv["frames"])
        if type(start) is not int or type(end) is not int:
            raise CatalogError("bad_interval", {"start": start, "end": end})
        if start < 0 or end <= start or end > n:
            raise CatalogError("bad_interval",
                               {"start": start, "end": end, "clip_length": n})

        # ---- one grant snapshot for every material this release touches
        snap = self._snapshot()
        unauthorized = {}
        positions = []
        used_materials = set()
        used_frames = 0
        for t in range(start, end):
            layers = []
            nominal = 0
            for mid, frame in cv["pieces"][t]:
                value = self._material_value(mid, frame)
                used_materials.add(mid)
                used_frames += 1
                if not snap.allowed(channel, mid, frame):
                    bucket = unauthorized.setdefault(
                        mid, {"frames": [], "used_at": [],
                              "granted": snap.ranges(channel, mid)})
                    bucket["frames"].append(frame)
                    bucket["used_at"].append(t)
                layers.append({"material": mid, "frame": frame,
                               "value": value})
                nominal += value
            positions.append({"t": t, "span": len(layers),
                              "nominal": nominal, "layers": layers})
        if unauthorized:
            for mid, bucket in unauthorized.items():
                bucket["frames"] = _frame_runs(bucket["frames"])
                bucket["used_at"] = _frame_runs(bucket["used_at"])
                bucket["unauthorized_count"] = sum(
                    hi - lo + 1 for lo, hi in bucket["frames"])
            raise CatalogError(
                "release_unauthorized",
                {"channel": channel, "clip": clip,
                 "version": cv["version"], "interval": [start, end],
                 "materials": unauthorized,
                 "used_frames": used_frames,
                 "why": "every original frame used by the interval must be "
                        "granted to this channel; unused frames need no "
                        "grant"})

        rid = self._next("release_seq", "rel")
        record = {
            "id": rid, "name": name.strip() if isinstance(name, str)
            and name.strip() else f"{clip}@v{cv['version']}",
            "channel": channel, "clip": clip, "version": cv["version"],
            "interval": [start, end], "duration": end - start,
            "positions": positions,
            "materials": sorted(used_materials),
            "used_frames": used_frames,
            "source_grant_revision": snap.revision,
            "created_seq": self.data["release_seq"],
        }
        self.data["releases"][rid] = record
        self._save()
        return copy.deepcopy(record)

    def release_view(self, rid):
        rec = self.data["releases"].get(rid)
        if rec is None:
            raise CatalogError("unknown_release", {"release": rid},
                               status=404)
        return copy.deepcopy(rec)

    def releases(self, channel=None):
        if channel is not None:
            self.channel(channel)
        out = []
        for rec in self.data["releases"].values():
            if channel is not None and rec["channel"] != channel:
                continue
            out.append({"release": rec["id"], "name": rec["name"],
                        "channel": rec["channel"], "clip": rec["clip"],
                        "version": rec["version"],
                        "interval": rec["interval"],
                        "duration": rec["duration"],
                        "materials": rec["materials"]})
        return {"releases": out}

    # -- playback --------------------------------------------------------
    def play(self, channel, release_id, start=None, end=None):
        """Play a released program under a channel identity."""
        self.channel(channel)
        rec = self.data["releases"].get(release_id)
        if rec is None:
            raise CatalogError("unknown_release", {"release": release_id},
                               status=404)
        if rec["channel"] != channel:
            raise CatalogError("not_your_release",
                               {"channel": channel,
                                "release_channel": rec["channel"]},
                               status=403)
        duration = rec["duration"]
        if start is None:
            start = 0
        if end is None:
            end = duration
        if type(start) is not int or type(end) is not int:
            raise CatalogError("bad_interval", {"start": start, "end": end})
        if start < 0 or end <= start or end > duration:
            raise CatalogError("bad_interval",
                               {"start": start, "end": end,
                                "duration": duration})

        # ---- one grant snapshot for every material read in this reply
        snap = self._snapshot()
        ticks = []
        frames = []
        statuses = []
        for pos in rec["positions"][start:end]:
            layers = []
            authorized = 0
            total = 0
            for layer in pos["layers"]:
                ok = snap.allowed(channel, layer["material"], layer["frame"])
                authorized += 1 if ok else 0
                contribution = layer["value"] if ok else 0
                total += contribution
                layers.append({"material": layer["material"],
                               "frame": layer["frame"],
                               "value": layer["value"],
                               "authorized": ok,
                               "contribution": contribution})
            if pos["span"] == 0 or authorized == pos["span"]:
                status = STATUS_AUDIBLE
            elif authorized == 0:
                status = STATUS_MUTED
            else:
                status = STATUS_PARTIAL
            ticks.append({"t": pos["t"], "status": status, "sum": total,
                          "nominal": pos["nominal"], "layers": layers})
            frames.append(total)
            statuses.append(status)

        def runs_of(status):
            return runs([tick["t"] for tick in ticks
                         if tick["status"] == status])

        return {
            "release": rec["id"], "channel": channel,
            "clip": rec["clip"], "version": rec["version"],
            "release_interval": list(rec["interval"]),
            "request": {"start": start, "end": end},
            "duration": end - start,
            "grant_revision": snap.revision,
            "frames": frames,
            "statuses": statuses,
            "runs": {
                "fully_audible": runs_of(STATUS_AUDIBLE),
                "partially_muted": runs_of(STATUS_PARTIAL),
                "fully_muted": runs_of(STATUS_MUTED),
            },
            "fully_audible": sum(1 for s in statuses if s == STATUS_AUDIBLE),
            "partially_muted": sum(1 for s in statuses
                                   if s == STATUS_PARTIAL),
            "fully_muted": sum(1 for s in statuses if s == STATUS_MUTED),
            "ticks": ticks,
        }

    # -- whole state -----------------------------------------------------
    def state(self):
        return copy.deepcopy(self.data)
