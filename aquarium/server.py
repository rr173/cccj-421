"""HTTP service over the simulated rehearsal (stdlib only).

Endpoints (all JSON, no third-party packages):

  GET  /api/health              liveness + determinism probe
  GET  /api/scenario            the plan/ledger/policy data
  GET  /api/stream?now=<ms>     streaming join at simulated instant ``now``
  GET  /api/final               final join (bounded after narration end)
  GET  /api/tracks/<track>      full row list for one narrator track
  GET  /api/receipts/<track>    append-only receipt log for a track
  GET  /api/bus                 delivery/loss/duplicate events
  GET  /api/restarts            restart recovery report
  GET  /api/artifacts/<name>    stored JSON artifacts
  GET  /api/guide/...           guide-board program layer (see api/guide.py)
  GET  /api/visit/...           group reservations + check-in (api/visit.py)
  /api/receiver/...            guide-receiver loans, offline counter books
                               and center deposit reconciliation
                               (api/receiver.py, engine/receiver.py)

The service never opens a real audio device.  ``--now`` is simulated
microseconds; omission means "after the narration and the grace period".
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from aquarium import api as guide_api                              # noqa: E402
from aquarium.api import visit as visit_api                     # noqa: E402
from aquarium.api import receiver as receiver_api               # noqa: E402
from aquarium.engine import scenario as sc                    # noqa: E402
from aquarium.engine.program import CatalogError, ProgramLedger  # noqa: E402
from aquarium.engine.restart import recover                   # noqa: E402
from aquarium.engine.runner import run                        # noqa: E402
from aquarium.engine.util import stable_json, FRAME_US        # noqa: E402
from aquarium.engine.visit import VisitLedger                 # noqa: E402
from aquarium.engine.receiver import ReceiverService          # noqa: E402

ARTIFACT_PATH = re.compile(r"^/api/artifacts/([a-z0-9_.-]+)$")
MAX_BODY = 4 * 1024 * 1024


class State:
    def __init__(self, artifacts_dir, program_path=None, visit_path=None,
                 receiver_counter_dir=None, receiver_center_path=None):
        self.artifacts_dir = artifacts_dir
        self.full = run()
        self.programs = ProgramLedger(self.full, path=program_path)
        self.visit = VisitLedger(path=visit_path)
        self.receiver = ReceiverService(
            counter_dir=receiver_counter_dir,
            center_path=receiver_center_path)

    def final(self):
        return self.full.final()

    def scenario(self):
        return sc.scenario_view()

    def stream(self, now_us):
        from aquarium.engine.runner import streaming
        rep, short = streaming(now_us)
        return rep

    def tracks(self, track):
        rep = self.final()
        return rep["tracks"][str(track)]

    def receipts(self, track):
        return [r.__dict__ for r in self.full.listener.rows(track)]

    def bus(self):
        return {"lost": {str(t): v for t, v in self.full.bus.lost.items()},
                "events": self.full.bus.events,
                "duplicate_resends": sc.DUPLICATE_RESENDS}

    def restarts(self):
        rr = recover(self.full)
        return {"ok": rr.ok, "problems": rr.problems,
                "host": rr.host, "narrators": rr.narrators,
                "listener": rr.listener}

    def artifact(self, name):
        path = os.path.join(self.artifacts_dir, name)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)


def make_handler(state):

    class Handler(BaseHTTPRequestHandler):
        server_version = "aquarium-rehearsal/1.0"

        def log_message(self, fmt, *args):        # quiet, deterministic
            pass

        def _json(self, code, payload):
            body = stable_json(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length < 0 or length > MAX_BODY:
                raise CatalogError("bad_request",
                                   {"why": "content length out of range"})
            raw = self.rfile.read(length) if length else b""
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise CatalogError("bad_json", {"why": "body is not JSON"})
            if not isinstance(data, dict):
                raise CatalogError("bad_json", {"why": "object required"})
            return data

        def _guide(self, method):
            path, _, query = self.path.partition("?")
            headers = {k: v for k, v in self.headers.items()}
            try:
                body = self._body() if method in ("POST", "PUT", "PATCH") \
                    else {}
                code, payload = guide_api.dispatch(
                    state.programs, method, path, query, body, headers)
                return self._json(code, payload)
            except CatalogError as exc:
                return self._json(exc.status,
                                  {"error": exc.code, "detail": exc.detail})
            except Exception as exc:               # pragma: no cover
                return self._json(500, {"error": "internal",
                                        "detail": repr(exc)})

        def _visit(self, method):
            path, _, query = self.path.partition("?")
            headers = {k: v for k, v in self.headers.items()}
            try:
                body = self._body() if method in ("POST", "PUT", "PATCH") \
                    else {}
                code, payload = visit_api.dispatch(
                    state.visit, method, path, query, body, headers)
                return self._json(code, payload)
            except CatalogError as exc:
                return self._json(exc.status,
                                  {"error": exc.code, "detail": exc.detail})
            except Exception as exc:               # pragma: no cover
                return self._json(500, {"error": "internal",
                                        "detail": repr(exc)})

        def _receiver(self, method):
            path, _, query = self.path.partition("?")
            headers = {k: v for k, v in self.headers.items()}
            try:
                body = self._body() if method in ("POST", "PUT", "PATCH") \
                    else {}
                code, payload = receiver_api.dispatch(
                    state.receiver, method, path, query, body, headers)
                return self._json(code, payload)
            except CatalogError as exc:
                return self._json(exc.status,
                                  {"error": exc.code, "detail": exc.detail})
            except Exception as exc:               # pragma: no cover
                return self._json(500, {"error": "internal",
                                        "detail": repr(exc)})

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path.startswith("/api/guide/"):
                return self._guide("GET")
            if path.startswith("/api/visit/"):
                return self._visit("GET")
            if path.startswith("/api/receiver/"):
                return self._receiver("GET")
            params = {}
            for part in query.split("&") if query else []:
                if "=" in part:
                    k, v = part.split("=", 1)
                    params[k] = v
            try:
                if path == "/api/health":
                    return self._json(200, {
                        "ok": True, "deterministic": True,
                        "narration_end_us": sc.AUDIBLE_END * FRAME_US,
                        "final_at_us": (sc.AUDIBLE_END
                                        + sc.FINAL_GRACE) * FRAME_US,
                        "guide_program": True,
                        "group_visit": True,
                        "receiver_loans": True,
                    })
                if path == "/api/scenario":
                    return self._json(200, state.scenario())
                if path == "/api/final":
                    return self._json(200, state.final())
                if path == "/api/stream":
                    if "now" not in params:
                        return self._json(400, {"error": "now required"})
                    now = int(params["now"])
                    return self._json(200, state.stream(now))
                m = re.match(r"^/api/tracks/([12])$", path)
                if m:
                    return self._json(200, state.tracks(int(m.group(1))))
                m = re.match(r"^/api/receipts/([12])$", path)
                if m:
                    return self._json(200,
                                      state.receipts(int(m.group(1))))
                if path == "/api/bus":
                    return self._json(200, state.bus())
                if path == "/api/restarts":
                    return self._json(200, state.restarts())
                m = ARTIFACT_PATH.match(path)
                if m:
                    data = state.artifact(m.group(1))
                    if data is None:
                        return self._json(404, {"error": "not found"})
                    return self._json(200, data)
                if path == "/":
                    return self._json(200, {
                        "service": "aquarium-rehearsal",
                        "simulated": True,
                        "endpoints": ["/api/health", "/api/scenario",
                                      "/api/stream?now=us", "/api/final",
                                      "/api/tracks/1", "/api/tracks/2",
                                      "/api/receipts/1", "/api/receipts/2",
                                      "/api/bus", "/api/restarts",
                                      "/api/artifacts/<name>",
                                      "/api/guide/channels",
                                      "/api/guide/materials",
                                      "/api/guide/materials/copy",
                                      "/api/guide/clips",
                                      "/api/guide/grants",
                                      "/api/guide/pub/release",
                                      "/api/guide/pub/play",
                                      "/api/visit/day",
                                      "/api/visit/sessions",
                                      "/api/visit/sessions/<id>/close",
                                      "/api/visit/sessions/<id>/restore",
                                      "/api/visit/walks",
                                      "/api/visit/groups",
                                      "/api/visit/groups/<id>",
                                      "/api/visit/groups/<id>/end",
                                      "/api/visit/checkins",
                                      "/api/receiver/counters",
                                      "/api/receiver/devices",
                                      "/api/receiver/counters/<id>/lend",
                                      "/api/receiver/counters/<id>/return",
                                      "/api/receiver/counters/<id>/sync",
                                      "/api/receiver/center/devices",
                                      "/api/receiver/center/reconciliation",
                                      "/api/receiver/center/ingest",
                                      "/api/receiver/finance/loans",
                                      "/api/receiver/finance/refunds",
                                      "/api/receiver/finance/refunds/<loan>/confirm"],
                    })
                return self._json(404, {"error": "unknown path"})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            except Exception as exc:               # pragma: no cover
                return self._json(500, {"error": repr(exc)})

        def do_POST(self):
            if self.path.partition("?")[0].startswith("/api/guide/"):
                return self._guide("POST")
            if self.path.partition("?")[0] == "/api/guide":
                return self._guide("POST")
            if self.path.partition("?")[0].startswith("/api/visit/"):
                return self._visit("POST")
            if self.path.partition("?")[0] == "/api/visit":
                return self._visit("POST")
            if self.path.partition("?")[0].startswith("/api/receiver/"):
                return self._receiver("POST")
            return self._json(404, {"error": "unknown path"})

        do_PUT = do_POST

    return Handler


def build_server(host="127.0.0.1", port=0, artifacts_dir="",
                 program_path=None, visit_path=None,
                 receiver_counter_dir=None, receiver_center_path=None):
    state = State(artifacts_dir, program_path=program_path,
                  visit_path=visit_path,
                  receiver_counter_dir=receiver_counter_dir,
                  receiver_center_path=receiver_center_path)
    server = ThreadingHTTPServer((host, port), make_handler(state))
    return server, state


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--artifacts", default=os.path.join(HERE, "artifacts"))
    ap.add_argument("--program-state",
                    default=os.path.join(HERE, "state", "programs.json"),
                    help="durable JSON store for clips, releases and grants")
    ap.add_argument("--visit-state",
                    default=os.path.join(HERE, "state", "visit.json"),
                    help="durable JSON store for sessions, groups, check-ins")
    ap.add_argument("--receiver-counter-dir",
                    default=os.path.join(HERE, "state", "receiver_counters"),
                    help="directory of per-counter durable receiver books")
    ap.add_argument("--receiver-center-state",
                    default=os.path.join(HERE, "state",
                                          "receiver_center.json"),
                    help="durable JSON store for the reconciliation center")
    ns = ap.parse_args(argv)
    server, _ = build_server(ns.host, ns.port, ns.artifacts,
                             program_path=ns.program_state,
                             visit_path=ns.visit_state,
                             receiver_counter_dir=ns.receiver_counter_dir,
                             receiver_center_path=ns.receiver_center_state)
    print(f"aquarium rehearsal backend on http://{ns.host}:{ns.port}"
          f"  (simulated; no audio device)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
