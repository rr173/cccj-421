"""HTTP tests for the guide-board routes (in-process server)."""

import json
import threading
import unittest
import urllib.error
import urllib.request

from aquarium.server import build_server


class GuideApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.state = build_server(port=0, artifacts_dir="")
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever,
                         daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def call(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data,
            method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as fh:
                return fh.status, json.loads(fh.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def post(self, path, body):
        return self.call("POST", path, body)

    def test_health_and_channels(self):
        code, health = self.call("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["guide_program"])
        code, chans = self.call("GET", "/api/guide/channels")
        self.assertEqual(code, 200)
        self.assertEqual([c["id"] for c in chans["channels"]],
                         ["channel-1", "channel-2"])
        code, tokens = self.call("GET", "/api/guide/channels/tokens",
                 headers={"X-Role": "curator"})
        self.assertEqual(code, 200)
        self.assertEqual(len(tokens["channels"]), 2)

    def test_curator_copies_from_rehearsal_audio(self):
        code, view = self.call("GET", "/api/guide/materials/narration")
        self.assertEqual(code, 200)
        self.assertIn([701, 719], view["tracks"][1]["saved_content"])
        code, m = self.post("/api/guide/materials/copy", {
            "role": "curator", "name": "depth", "track": 2,
            "aud_from": 701, "aud_to": 710})
        self.assertEqual(code, 201)
        self.assertEqual(m["duration"], 10)
        code, bad = self.post("/api/guide/materials/copy", {
            "role": "curator", "name": "loss", "track": 2,
            "aud_from": 400, "aud_to": 405})
        self.assertEqual(code, 400)
        self.assertEqual(bad["error"], "narr_missing_frames")
        self.assertEqual(bad["detail"]["missing"], [[400, 405]])

    def test_editor_saves_versions_and_curator_publishes(self):
        code, m = self.post("/api/guide/materials", {
            "role": "curator", "name": "bed", "frames": [3, 4, 5, 6]})
        self.assertEqual(code, 201)
        code, v1 = self.post("/api/guide/clips", {
            "role": "editor", "name": "bed", "spec": {"seg": m["id"]}})
        self.assertEqual(code, 201)
        code, v2 = self.post(f"/api/guide/clips/{v1['clip']}", {
            "role": "editor",
            "spec": {"part": {"src": m["id"], "start": 1, "end": 3}}})
        self.assertEqual(code, 201)
        self.assertEqual(v2["version"], 2)
        self.assertEqual(self.call("GET",
            f"/api/guide/clips/{v1['clip']}/1")[1]["frames"], [3, 4, 5, 6])
        # editor may not publish
        code, err = self.post("/api/guide/pub/release", {
            "role": "editor", "channel": "channel-1",
            "clip": v1["clip"], "version": 1})
        self.assertEqual(code, 403)
        for ch in ("channel-1", "channel-2"):
            self.post("/api/guide/grants", {
                "role": "curator", "channel": ch, "material": m["id"],
                "ranges": [[0, 3]]})
        code, rel = self.post("/api/guide/pub/release", {
            "role": "curator", "channel": "channel-1",
            "clip": v1["clip"], "version": 1, "name": "bed"})
        self.assertEqual(code, 201)
        self.assertEqual(rel["duration"], 4)

    def test_playback_requires_the_channel_identity(self):
        code, m = self.post("/api/guide/materials", {
            "role": "curator", "name": "p", "frames": [1, 2]})
        code, v = self.post("/api/guide/clips", {
            "role": "editor", "spec": {"seg": m["id"]}})
        self.post("/api/guide/grants", {
            "role": "curator", "channel": "channel-1",
            "material": m["id"], "ranges": [[0, 1]]})
        code, rel = self.post("/api/guide/pub/release", {
            "role": "curator", "channel": "channel-1",
            "clip": v["clip"], "version": 1})
        self.assertEqual(code, 201)
        code, out = self.post("/api/guide/pub/play", {
            "channel": "channel-1", "token": "channel-1",
            "release": rel["id"]})
        self.assertEqual(code, 200)
        self.assertEqual(out["frames"], [1, 2])
        code, err = self.post("/api/guide/pub/play", {
            "channel": "channel-2", "token": "channel-2",
            "release": rel["id"]})
        self.assertEqual(code, 403)
        self.assertEqual(err["error"], "not_your_release")
        code, err = self.post("/api/guide/pub/play", {
            "channel": "channel-1", "token": "wrong",
            "release": rel["id"]})
        self.assertEqual(code, 403)
        # the curator role is not a channel identity
        code, err = self.post("/api/guide/pub/play", {
            "role": "curator", "release": rel["id"]})
        self.assertEqual(code, 403)

    def test_grant_replacement_and_lists(self):
        code, m = self.post("/api/guide/materials", {
            "role": "curator", "name": "g", "frames": [1, 2, 3]})
        code, g = self.post("/api/guide/grants", {
            "role": "curator", "channel": "channel-1",
            "material": m["id"], "ranges": [[0, 0], [2, 2]]})
        self.assertEqual(code, 200)
        self.assertEqual(g["ranges"], [[0, 0], [2, 2]])
        code, g = self.post("/api/guide/grants", {
            "role": "curator", "channel": "channel-1",
            "material": m["id"], "ranges": []})
        self.assertEqual(g["ranges"], [])
        code, listing = self.call("GET", "/api/guide/grants?channel=channel-1")
        mine = [g for g in listing["grants"] if g["material"] == m["id"]]
        self.assertEqual(mine, [])
        code, err = self.post("/api/guide/grants", {
            "role": "curator", "channel": "channel-1",
            "material": m["id"], "ranges": [[0, 3]]})
        self.assertEqual(code, 400)

    def test_bad_json_and_unknown_paths(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/guide/materials",
            data=b"{oops", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 400)
        code, err = self.call("GET", "/api/guide/nope")
        self.assertEqual(code, 404)
        code, err = self.call("GET", "/api/guide/releases/rel-99999")
        self.assertEqual(code, 404)


class GuidePersistenceApiTests(unittest.TestCase):
    def test_program_store_survives_a_server_restart(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "programs.json")
            server, state = build_server(port=0, artifacts_dir="",
                                         program_path=path)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever,
                             daemon=True).start()
            try:
                def post(p, b):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{p}",
                        data=json.dumps(b).encode(), method="POST")
                    with urllib.request.urlopen(req) as fh:
                        return json.loads(fh.read())
                m = post("/api/guide/materials", {
                    "role": "curator", "name": "p", "frames": [7, 8]})
                v = post("/api/guide/clips", {
                    "role": "editor", "spec": {"seg": m["id"]}})
                post("/api/guide/grants", {
                    "role": "curator", "channel": "channel-1",
                    "material": m["id"], "ranges": [[0, 1]]})
                rel = post("/api/guide/pub/release", {
                    "role": "curator", "channel": "channel-1",
                    "clip": v["clip"], "version": 1})
            finally:
                server.shutdown()
                server.server_close()

            server2, state2 = build_server(port=0, artifacts_dir="",
                                          program_path=path)
            port2 = server2.server_address[1]
            threading.Thread(target=server2.serve_forever,
                             daemon=True).start()
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port2}/api/guide/releases/"
                        f"{rel['id']}") as fh:
                    again = json.loads(fh.read())
                self.assertEqual(again["positions"], rel["positions"])
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port2}/api/guide/pub/play",
                    data=json.dumps({"channel": "channel-1",
                                     "token": "channel-1",
                                     "release": rel["id"]}).encode(),
                    method="POST")
                with urllib.request.urlopen(req) as fh:
                    out = json.loads(fh.read())
                self.assertEqual(out["frames"], [7, 8])
            finally:
                server2.shutdown()
                server2.server_close()


if __name__ == "__main__":
    unittest.main()
