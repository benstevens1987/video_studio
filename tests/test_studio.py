import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from studio.jobs import JobStore
from studio.references import ReferenceError, ReferenceStore
from studio.server import create_server

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
MOV = b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 64


class ReferenceStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReferenceStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_image_upload_is_stored_and_persisted(self):
        ref = self.store.add_upload(PNG, "shot.png", "image/png", notes="like this", role="style")
        self.assertEqual((ref.kind, ref.media_type, ref.role), ("image", "image/png", "style"))
        self.assertEqual(self.store.path_for(ref).read_bytes(), PNG)
        reloaded = ReferenceStore(self.tmp.name)
        self.assertEqual(reloaded.get(ref.id).notes, "like this")

    def test_video_upload_detected_from_bytes(self):
        self.assertEqual(self.store.add_upload(MP4, "clip", "").media_type, "video/mp4")
        self.assertEqual(self.store.add_upload(MOV, "clip.mov", "").kind, "video")

    def test_sniffed_type_beats_misleading_name(self):
        ref = self.store.add_upload(PNG, "actually-png.mp4", "video/mp4")
        self.assertEqual(ref.kind, "image")
        self.assertTrue(ref.filename.endswith(".png"))

    def test_rejects_non_media_and_empty(self):
        with self.assertRaises(ReferenceError):
            self.store.add_upload(b"%PDF-1.4 hello", "doc.pdf", "application/pdf")
        with self.assertRaises(ReferenceError):
            self.store.add_upload(b"", "x.png", "image/png")

    def test_filename_is_sanitised(self):
        ref = self.store.add_upload(PNG, "../../etc/<evil>.png", "image/png")
        self.assertEqual(ref.title, "_evil_.png")
        self.assertEqual(self.store.path_for(ref).parent, self.store.files_dir)

    def test_links_are_classified(self):
        self.assertEqual(self.store.add_link("https://ex.com/a/photo.JPG").kind, "image")
        self.assertEqual(self.store.add_link("https://ex.com/v.webm").kind, "video")
        self.assertEqual(self.store.add_link("https://www.youtube.com/watch?v=x").kind, "video")
        self.assertEqual(self.store.add_link("https://dribbble.com/shots/1").kind, "link")

    def test_rejects_bad_links_and_roles(self):
        for bad in ("javascript:alert(1)", "ftp://x/y.png", "not a url", ""):
            with self.assertRaises(ReferenceError):
                self.store.add_link(bad)
        with self.assertRaises(ReferenceError):
            self.store.add_link("https://ex.com", role="bogus")

    def test_update_and_delete(self):
        ref = self.store.add_upload(PNG, "a.png")
        self.store.update(ref.id, notes="new", role="subject")
        self.assertEqual((ref.notes, ref.role), ("new", "subject"))
        path = self.store.path_for(ref)
        self.assertTrue(self.store.delete(ref.id))
        self.assertFalse(path.exists())
        self.assertFalse(self.store.delete(ref.id))


class JobStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.refs = ReferenceStore(self.tmp.name)
        self.jobs = JobStore(self.tmp.name, self.refs)

    def tearDown(self):
        self.tmp.cleanup()

    def test_job_embeds_reference_snapshots(self):
        img = self.refs.add_upload(PNG, "a.png", role="subject")
        link = self.refs.add_link("https://vimeo.com/123", role="motion")
        job = self.jobs.create({"output_type": "video_clip", "prompt": "spin it",
                                "duration_seconds": 8, "reference_ids": [img.id, link.id]})
        self.assertEqual(job["duration_seconds"], 8)
        self.assertTrue(Path(job["references"][0]["path"]).is_file())
        self.assertEqual(job["references"][1]["url"], "https://vimeo.com/123")
        saved = json.loads((Path(self.tmp.name) / "jobs.json").read_text())
        self.assertEqual(saved[0]["id"], job["id"])

    def test_reference_only_job_allowed(self):
        img = self.refs.add_upload(PNG, "a.png")
        job = self.jobs.create({"output_type": "image", "reference_ids": [img.id]})
        self.assertIsNone(job["duration_seconds"])

    def test_validation(self):
        bad = [
            {"output_type": "gif", "prompt": "x"},
            {"output_type": "image"},
            {"output_type": "image", "prompt": "x", "reference_ids": ["nope"]},
            {"output_type": "video_clip", "prompt": "x", "duration_seconds": 500},
            {"output_type": "image", "prompt": "x", "aspect_ratio": "3:1"},
        ]
        for payload in bad:
            with self.assertRaises(ReferenceError, msg=payload):
                self.jobs.create(payload)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.srv = create_server("127.0.0.1", 0, cls.tmp.name)
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def req(self, method, path, data=None, headers=None):
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def post_json(self, path, body):
        return self.req("POST", path, json.dumps(body).encode(), {"Content-Type": "application/json"})

    def test_index_served(self):
        status, body, _ = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Drop images or videos here", body)

    def test_static_path_traversal_blocked(self):
        status, _, _ = self.req("GET", "/../references.py")
        self.assertEqual(status, 404)

    def test_upload_link_job_flow(self):
        status, body, _ = self.req("POST", "/api/references/upload?filename=ref%20shot.png&role=style",
                                   PNG, {"Content-Type": "image/png"})
        self.assertEqual(status, 201, body)
        img = json.loads(body)
        self.assertEqual((img["title"], img["role"]), ("ref shot.png", "style"))

        status, data, headers = self.req("GET", img["file_url"])
        self.assertEqual((status, data, headers["Content-Type"]), (200, PNG, "image/png"))
        status, data, _ = self.req("GET", img["file_url"], headers={"Range": "bytes=0-7"})
        self.assertEqual((status, data), (206, PNG[:8]))

        status, body, _ = self.post_json("/api/references/link", {"url": "https://youtu.be/abc"})
        link = json.loads(body)
        self.assertEqual((status, link["kind"]), (201, "video"))

        status, body, _ = self.req("PATCH", f"/api/references/{link['id']}",
                                   json.dumps({"notes": "camera move"}).encode())
        self.assertEqual(json.loads(body)["notes"], "camera move")

        status, body, _ = self.post_json("/api/jobs", {
            "output_type": "image", "prompt": "hero shot", "reference_ids": [img["id"], link["id"]]})
        self.assertEqual(status, 201, body)
        status, body, _ = self.req("GET", "/api/jobs")
        self.assertEqual(len(json.loads(body)[0]["references"]), 2)

        status, _, _ = self.req("DELETE", f"/api/references/{img['id']}")
        self.assertEqual(status, 204)
        status, _, _ = self.req("GET", img["file_url"])
        self.assertEqual(status, 404)

    def test_rejections_return_400(self):
        status, body, _ = self.req("POST", "/api/references/upload?filename=a.txt", b"hello",
                                   {"Content-Type": "text/plain"})
        self.assertEqual(status, 400)
        self.assertIn("Unsupported", json.loads(body)["error"])
        status, _, _ = self.post_json("/api/references/link", {"url": "javascript:x"})
        self.assertEqual(status, 400)
        status, _, _ = self.post_json("/api/jobs", {"output_type": "image"})
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
