import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import jianpu_ui  # noqa: E402


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), jianpu_ui.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        return urllib.request.urlopen(req)

    def test_index_and_examples(self):
        self.assertIn(b"<title>", urllib.request.urlopen(self.base + "/").read())
        names = [e["name"] for e in json.load(urllib.request.urlopen(self.base + "/api/examples"))]
        self.assertIn("小星星", names)

    def test_parse_with_overrides(self):
        d = json.load(self.post("/api/parse", {"text": "速度: 60\n1 - 2_ 3_ |", "key": "G",
                                               "bpm": "120", "transpose": "2"}))
        self.assertEqual(d["bpm"], 120)
        notes = d["tracks"][0]["notes"]
        self.assertEqual([n["midi"] for n in notes], [69, 71, 73])
        self.assertEqual(notes[0]["dashes"], 1)
        self.assertTrue(notes[-1]["bar"])
        self.assertAlmostEqual(notes[1]["start"], 1.0)
        self.assertAlmostEqual(d["duration"], 1.5)

    def test_parse_tracks_and_mute(self):
        d = json.load(self.post("/api/parse", {"text": "[右] 1 2\n[左 音色=organ] 1 - - -",
                                               "mute": ["左"]}))
        self.assertEqual([(t["name"], t["timbre"], t["muted"]) for t in d["tracks"]],
                         [("右", "piano", False), ("左", "organ", True)])
        self.assertAlmostEqual(d["duration"], 4 * 60 / 90)

    def test_parse_blocks(self):
        d = json.load(self.post("/api/parse", {"text": "[a] 1__2__ 3\n[b] 5 0",
                                               "blocks": {"lanes": 2, "cellBeats": 0.5}}))
        b = d["blocks"]
        self.assertEqual((b["lanes"], b["lengthCells"], b["count"], b["problems"]), (2, 4, 4, 1))
        self.assertEqual([(c["label"], c["count"]) for c in b["counts"]], [("1", 1), ("2", 1), ("3", 1), ("5", 1)])
        self.assertNotIn("blocks", json.load(self.post("/api/parse", {"text": "1"})))

    def test_parse_error(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.post("/api/parse", {"text": "1 2\n9"})
        self.assertEqual(cm.exception.code, 422)
        self.assertIn("第 2 行", json.load(cm.exception)["error"])

    def test_parse_timbre_and_reverb(self):
        d = json.load(self.post("/api/parse", {"text": "[a 音色=弦乐] 1", "reverb": "0.4"}))
        self.assertEqual((d["tracks"][0]["timbre"], d["reverb"]), ("strings", 0.4))

    def test_render_wav(self):
        r = self.post("/api/render", {"text": "1 2 3", "timbre": "sine"})
        self.assertEqual(r.headers["Content-Type"], "audio/wav")
        self.assertEqual(r.read(4), b"RIFF")


if __name__ == "__main__":
    unittest.main()
