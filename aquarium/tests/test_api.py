"""HTTP service tests (started in-process on an ephemeral port)."""

import json
import threading
import unittest
import urllib.request

from aquarium.server import build_server


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.state = build_server(port=0, artifacts_dir="")
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}") as fh:
            return json.loads(fh.read())

    def test_health(self):
        h = self.get("/api/health")
        self.assertTrue(h["ok"])
        self.assertEqual(h["final_at_us"] - h["narration_end_us"], 90_000)

    def test_scenario_reports_patterns(self):
        data = self.get("/api/scenario")
        for key in ("segments", "played_ledger", "presses", "save_policy"):
            self.assertIn(key, data)

    def test_final_join_contains_required_demonstrations(self):
        rep = self.get("/api/final")
        self.assertEqual(rep["two_track_instants"], [[701, 801]])
        self.assertEqual(rep["empty_but_received"], [[720, 729], [740, 759]])
        self.assertEqual(rep["missing"], [])
        self.assertEqual(rep["gaps"]["2"], [[400, 430], [890, 909]])
        for t in ("1", "2"):
            self.assertTrue(rep["tracks"][t]["merged"])
            self.assertIsNotNone(rep["tracks"][t]["prefix"])

    def test_stream_is_monotone_in_time(self):
        a = self.get("/api/stream?now=700000")
        b = self.get("/api/stream?now=900000")
        n_a = len(a["tracks"]["2"]["merged"])
        n_b = len(b["tracks"]["2"]["merged"])
        self.assertGreaterEqual(n_a, 1)
        self.assertGreater(n_b, n_a)

    def test_stream_requires_now(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.get("/api/stream")

    def test_track_and_receipt_endpoints(self):
        t1 = self.get("/api/tracks/1")
        self.assertEqual(t1["track"], 1)
        r2 = self.get("/api/receipts/2")
        self.assertTrue(all(row["track"] == 2 for row in r2))

    def test_bus_and_restarts(self):
        bus = self.get("/api/bus")
        self.assertIn("2", bus["lost"])
        rr = self.get("/api/restarts")
        self.assertTrue(rr["ok"])

    def test_unknown_path_is_404(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.get("/api/nope")


if __name__ == "__main__":
    unittest.main()
