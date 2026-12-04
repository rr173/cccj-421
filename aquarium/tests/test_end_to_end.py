"""End-to-end: server + artifacts agree with a freshly computed report."""

import json
import os
import threading
import unittest
import urllib.request

from aquarium.engine.restart import recover
from aquarium.engine.runner import run
from aquarium.engine import scenario as sc
from aquarium.server import build_server

ARTIFACTS = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "artifacts")


class EndToEndTests(unittest.TestCase):
    def test_run_is_deterministic(self):
        a = run()
        b = run()
        self.assertEqual(a.final_json(), b.final_json())
        self.assertEqual(a.message_count(), b.message_count())
        self.assertEqual(a.multiplicity(), [])

    def test_artifacts_match_live_run(self):
        result = run()
        with open(os.path.join(ARTIFACTS, "expected.json")) as fh:
            expected = json.load(fh)
        rep = result.final()
        self.assertEqual(expected["two_track_instants"],
                         rep["two_track_instants"])
        self.assertEqual(expected["empty_but_received"],
                         rep["empty_but_received"])
        self.assertEqual(expected["final_at_us"], rep["final_at_us"])
        self.assertEqual(expected["message_count"], result.message_count())
        self.assertEqual(expected["receipt_count"],
                         len(result.listener.rows()))

    def test_artifacts_are_canonical_json(self):
        for name in ("final.json", "scenario.json", "expected.json",
                     "restarts.json", "receipts.json"):
            with open(os.path.join(ARTIFACTS, name)) as fh:
                raw = fh.read().strip()
            self.assertEqual(raw, json.dumps(json.loads(raw),
                                             sort_keys=True,
                                             separators=(",", ":"),
                                             ensure_ascii=False),
                             name)

    def test_server_serves_stored_artifact(self):
        server, _ = build_server(port=0, artifacts_dir=ARTIFACTS)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/artifacts/expected.json") as fh:
                data = json.loads(fh.read())
            self.assertTrue(data["restart_ok"])
            self.assertTrue(data["deterministic"])
        finally:
            server.shutdown()
            server.server_close()

    def test_every_observed_recipient_row_comes_from_a_play(self):
        result = run()
        played = set()
        for t, n in result.narrators.items():
            for p in n.played:
                played.add((t, p["seg"], p["aud"], p["host"]))
        for row in result.listener.rows():
            key = (row.track, row.seg, row.aud, row.host)
            self.assertIn(key, played)

    def test_arrival_order_respects_stream_order(self):
        # Stream sends are ordered; only a later duplicate re-send may
        # arrive after newer frames (the log is append-only and keeps it).
        result = run()
        for t in (1, 2):
            stream = [r.arrive_us for r in result.listener.rows(t)
                      if r.path == "stream"]
            self.assertEqual(stream, sorted(stream))
            resend = [r.arrive_us for r in result.listener.rows(t)
                      if r.path == "resend"]
            self.assertEqual(resend, sorted(resend))


if __name__ == "__main__":
    unittest.main()
