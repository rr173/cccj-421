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

from aquarium.engine import scenario as sc                    # noqa: E402
from aquarium.engine.restart import recover                   # noqa: E402
from aquarium.engine.runner import run                        # noqa: E402
from aquarium.engine.util import stable_json, FRAME_US        # noqa: E402

ARTIFACT_PATH = re.compile(r"^/api/artifacts/([a-z0-9_.-]+)$")


class State:
    def __init__(self, artifacts_dir):
        self.artifacts_dir = artifacts_dir
        self.full = run()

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

        def do_GET(self):
            path, _, query = self.path.partition("?")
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
                                      "/api/artifacts/<name>"],
                    })
                return self._json(404, {"error": "unknown path"})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            except Exception as exc:               # pragma: no cover
                return self._json(500, {"error": repr(exc)})

    return Handler


def build_server(host="127.0.0.1", port=0, artifacts_dir=""):
    state = State(artifacts_dir)
    server = ThreadingHTTPServer((host, port), make_handler(state))
    return server, state


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--artifacts", default=os.path.join(HERE, "artifacts"))
    ns = ap.parse_args(argv)
    server, _ = build_server(ns.host, ns.port, ns.artifacts)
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
