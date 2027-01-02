import json
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from studio import media, workflows
from studio.comfy import ComfyClient, ComfyValidationError, MockComfy
from studio.director import DirectorError, OfflineDirector
from studio.models import ModelRegistry
from studio.pipeline import Studio
from studio.server import create_server

PNG = media.placeholder_png(32, 18, 1)


def wait_until(fn, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("timed out")


class WorkflowTests(unittest.TestCase):
    def check_graph(self, g):
        for nid, node in g.items():
            self.assertIn("class_type", node)
            for v in node["inputs"].values():
                if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str):
                    self.assertIn(v[0], g, f"{node['class_type']} links to missing node")
                    self.assertIsInstance(v[1], int)

    def test_every_model_builds_for_every_aspect(self):
        reg = ModelRegistry()
        for aspect in ("16:9", "9:16", "1:1", "4:5"):
            for m in reg.list("image"):
                g = workflows.build_image(m, "a bottle", "blurry", 7, aspect)
                self.check_graph(g)
                self.assertIn("SaveImage", {n["class_type"] for n in g.values()})
            for m in reg.list("video"):
                g = workflows.build_video(m, "slow push-in", "", 7, aspect, "start.png", 3.0)
                self.check_graph(g)
                classes = [n["class_type"] for n in g.values()]
                self.assertIn("SaveVideo", classes)
                self.assertIn("LoadImage", classes)
            self.check_graph(workflows.build_upscale(reg.list("upscale")[0], "x.png"))

    def test_frame_counts_follow_model_rules(self):
        self.assertEqual(workflows.frame_count(3, 24, 8), 73)   # LTX: 8n+1
        self.assertEqual(workflows.frame_count(3, 24, 4), 73)   # Wan: 4n+1
        self.assertEqual(workflows.frame_count(3, 16, 4), 49)
        self.assertEqual(workflows.frame_count(3, 8, 1), 24)    # SVD
        for fam, sizes in workflows.VIDEO_SIZES.items():
            for w, h in sizes.values():
                self.assertEqual((w % 16, h % 16), (0, 0), fam)

    def test_flux_uses_gguf_and_img2img_encodes(self):
        flux = ModelRegistry().get("flux_dev")
        g = workflows.build_image(flux, "p", "", 1, "1:1", init_image="ref.png", denoise=0.5)
        classes = {n["class_type"] for n in g.values()}
        self.assertTrue({"UnetLoaderGGUF", "DualCLIPLoader", "FluxGuidance", "VAEEncode"} <= classes)
        ks = next(n for n in g.values() if n["class_type"] == "KSampler")
        self.assertEqual(ks["inputs"]["denoise"], 0.5)

    def test_legacy_save_video_variant(self):
        m = ModelRegistry().get("ltxv_2b_distilled")
        g = workflows.build_video(m, "p", "", 1, "16:9", "s.png", legacy_save=True)
        save = next(n for n in g.values() if n["class_type"] == "SaveVideo")
        self.assertEqual(save["inputs"]["codec"], "h264")

    def test_registry_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "models.json").write_text(json.dumps([
                {"id": "my_sdxl", "name": "Mine", "family": "sdxl", "default": False,
                 "params": {"steps": 20, "cfg": 5, "sampler": "euler", "scheduler": "normal"},
                 "files": [{"folder": "checkpoints", "name": "mine.safetensors"}]},
                {"id": "juggernaut_xl", "default": False}]))
            reg = ModelRegistry(tmp)
            self.assertEqual(reg.get("my_sdxl")["kind"], "image")
            self.assertNotIn("juggernaut_xl", reg.defaults("image"))


class MediaTests(unittest.TestCase):
    def test_placeholders_are_valid(self):
        png = media.placeholder_png(40, 20, 3)
        self.assertEqual(media.image_size(png), (40, 20))
        gif = media.placeholder_gif(30, 20, 3, frames=3)
        self.assertEqual(gif[:6], b"GIF89a")
        self.assertEqual(media.image_size(gif), (30, 20))
        self.assertTrue(gif.endswith(b"\x3b"))


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.studio = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)

    def tearDown(self):
        self.studio.stop()
        self.tmp.cleanup()

    def idle(self, pid):
        return wait_until(lambda: (lambda p: p if not p["busy"] else None)(self.studio.projects.get(pid)))

    def drain(self):
        while self.studio.process_next():
            pass

    def make_project(self, **brief):
        brief = {"product": "Aurora cold brew", "platform": "instagram_reel", **brief}
        return self.studio.projects.create({"brief": brief})["id"]

    def test_full_flow(self):
        s = self.studio
        pid = self.make_project(brand={"name": "Aurora", "colors": "#0B3D2E, cream", "cta": "Order now"})
        p = s.projects.get(pid)
        self.assertEqual((p["stage"], p["brief"]["aspect_ratio"]), ("brief", "9:16"))
        self.assertEqual(p["brief"]["brand"]["colors"], ["#0B3D2E", "cream"])

        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertEqual((p["stage"], len(p["concepts"])), ("concepts", 3))
        p = s.select_concept(pid, p["concepts"][1]["id"])
        # Default 15 s advert: 12.5 s of footage after the 2.5 s end card at 3 s a clip.
        self.assertEqual(len(p["shots"]), 4)
        sid = p["shots"][0]["id"]

        s.start_images(pid, sid, {"variations": 2})
        p = self.idle(pid)
        # Every default quick image model, twice (heavy ones, over 3 minutes a picture, wait: task 06c).
        n = 2 * len(s._default_models("image"))
        self.assertEqual(len(p["shots"][0]["images"]), n)
        self.assertEqual(p["stage"], "generating_images")
        self.assertEqual(len(s.queue()["items"]), n)
        self.drain()
        p = s.projects.get(pid)
        self.assertEqual(p["stage"], "pick_image")
        img = p["shots"][0]["images"][0]
        self.assertEqual(img["status"], "done")
        self.assertTrue(img["file_url"].endswith(".png"))
        self.assertLess(img["width"], img["height"])  # 9:16

        with self.assertRaises(Exception):
            s.start_videos(pid, sid)  # nothing chosen yet
        s.select(pid, img["id"])
        s.start_videos(pid, sid, {"models": ["ltxv_2b_distilled", "svd_xt"]})
        p = self.idle(pid)
        vids = p["shots"][0]["videos"]
        self.assertEqual([v["model_id"] for v in vids], ["ltxv_2b_distilled", "svd_xt"])
        # SVD ignores text; with no still scene asked for it gets visible movement, not "low".
        self.assertEqual(vids[1]["motion_intensity"], "medium")
        self.drain()
        p = s.projects.get(pid)
        self.assertEqual(p["stage"], "pick_video")
        self.assertEqual(p["shots"][0]["videos"][0]["duration"], 3.04)
        p = s.select(pid, p["shots"][0]["videos"][0]["id"])
        self.assertEqual(p["shots"][0]["stage"], "done")

        s.ad_copy(pid)
        p = self.idle(pid)
        self.assertEqual(p["copy"]["cta"], "Order now")
        self.assertEqual(p["copy"]["end_card_color"], "#0B3D2E")
        p = s.update_copy(pid, {"hashtags": "#coffee, coldbrew"})
        self.assertEqual(p["copy"]["hashtags"], ["coffee", "coldbrew"])

        s.export(pid)
        p = wait_until(lambda: (lambda q: q if q["exports"][0]["status"] != "rendering" else None)(s.projects.get(pid)))
        if not media.which("ffmpeg"):
            self.assertEqual(p["exports"][0]["status"], "failed")
            self.assertIn("ffmpeg", p["exports"][0]["error"])

    def test_regenerate_variations_upscale_and_feedback(self):
        s = self.studio
        pid = self.make_project()
        s.generate_concepts(pid)
        p = self.idle(pid)
        p = s.select_concept(pid, p["concepts"][0]["id"])
        sid = p["shots"][0]["id"]
        s.start_images(pid, sid, {"models": ["juggernaut_xl"], "prompts": {"juggernaut_xl": {"prompt": "my prompt"}}})
        p = s.projects.get(pid)
        self.assertEqual(p["shots"][0]["images"][0]["prompt"], "my prompt")  # no director round-trip
        self.drain()
        cid = s.projects.get(pid)["shots"][0]["images"][0]["id"]
        p = s.regenerate(pid, cid, {"count": 3})
        self.assertEqual(len(p["shots"][0]["images"]), 4)
        self.assertTrue(all(c["parent_id"] == cid for c in p["shots"][0]["images"][1:]))
        s.regenerate(pid, cid, {"feedback": "warmer light"})
        p = self.idle(pid)
        self.assertTrue(p["shots"][0]["images"][-1]["prompt"].endswith("warmer light"))
        s.upscale(pid, cid)
        self.drain()
        p = s.projects.get(pid)
        up = p["shots"][0]["images"][-1]
        self.assertEqual((up["upscale_of"], up["model_id"], up["status"]), (cid, "ultrasharp_4x", "done"))

    def test_cancel_delete_and_restart_recovery(self):
        s = self.studio
        pid = self.make_project()
        p = s.select_concept(pid, s.add_custom_concept(pid, {"title": "Mine", "logline": "x"})["concepts"][0]["id"])
        sid = p["shots"][0]["id"]
        s.start_images(pid, sid, {"models": ["juggernaut_xl", "realvis_xl"],
                                  "prompts": {"juggernaut_xl": {"prompt": "a"}, "realvis_xl": {"prompt": "b"}}})
        c1, c2 = [c["id"] for c in s.projects.get(pid)["shots"][0]["images"]]
        p = s.cancel(pid, c1)
        self.assertEqual(p["shots"][0]["images"][0]["status"], "cancelled")
        self.assertEqual(len(s.queue()["items"]), 1)
        p = s.delete_candidate(pid, c1)
        self.assertEqual(len(p["shots"][0]["images"]), 1)
        # A new process picks the queued job back up.
        s2 = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        self.assertEqual([i["candidate_id"] for i in s2.queue()["items"]], [c2])
        s2.process_next()
        self.assertEqual(s2.projects.get(pid)["shots"][0]["images"][0]["status"], "done")

    def test_own_photo_and_img2img(self):
        s = self.studio
        ref = s.refs.add_upload(PNG, "product.png", "image/png", role="subject")
        pid = self.make_project(reference_ids=[ref.id])
        p = s.select_concept(pid, s.add_custom_concept(pid, {"title": "T"})["concepts"][0]["id"])
        sid = p["shots"][0]["id"]
        p = s.add_own_image(pid, sid, ref.id)
        own = p["shots"][0]["images"][0]
        self.assertEqual((own["status"], own["source"], own["width"]), ("done", "upload", 32))
        s.start_images(pid, sid, {"models": ["realvis_xl"], "prompts": {"realvis_xl": {"prompt": "p"}},
                                  "init_reference_id": ref.id, "denoise": 0.5})
        c = s.projects.get(pid)["shots"][0]["images"][1]
        self.assertEqual((c["init_reference_id"], c["denoise"]), (ref.id, 0.5))
        self.drain()
        self.assertEqual(s.projects.get(pid)["shots"][0]["images"][1]["status"], "done")

    def test_missing_model_files_fail_with_install_hint(self):
        class NoModels(MockComfy):
            def installed_files(self, folders):
                return {f: set() for f in folders} | {"_nodes": set()}
        s = Studio(self.tmp.name + "/b", backend=NoModels(delay=0), start_worker=False)
        pid = s.projects.create({"brief": {"product": "x"}})["id"]
        p = s.select_concept(pid, s.add_custom_concept(pid, {"title": "T"})["concepts"][0]["id"])
        s.start_images(pid, p["shots"][0]["id"], {"models": ["flux_schnell"], "prompts": {"flux_schnell": {"prompt": "p"}}})
        s.process_next()
        c = s.projects.get(pid)["shots"][0]["images"][0]
        self.assertEqual(c["status"], "failed")
        self.assertIn("download_models.py --models flux_schnell", c["error"])
        models = s.models()
        flux = next(m for m in models["image"] if m["id"] == "flux_schnell")
        self.assertFalse(flux["installed"])
        self.assertGreater(flux["download_gb"], 20)

    def test_director_errors_are_reported(self):
        class Broken(OfflineDirector):
            def concepts(self, *a, **k):
                raise DirectorError("nope")
        s = Studio(self.tmp.name + "/c", backend=MockComfy(delay=0), director=Broken(), start_worker=False)
        pid = s.projects.create({"brief": {"product": "x"}})["id"]
        s.generate_concepts(pid)
        p = wait_until(lambda: (lambda q: q if q["last_error"] else None)(s.projects.get(pid)))
        self.assertEqual(p["last_error"]["message"], "nope")
        self.assertIsNone(p["busy"])


class ClaudeDirectorTests(unittest.TestCase):
    """Exercise ClaudeDirector against a stub of the anthropic SDK."""

    def setUp(self):
        self.calls = []
        test = self

        class APIStatusError(Exception):
            status_code, message = 500, "x"

        fake = types.ModuleType("anthropic")
        for name in ("AuthenticationError", "RateLimitError", "APIConnectionError"):
            setattr(fake, name, type(name, (Exception,), {}))
        fake.APIStatusError = APIStatusError

        class Messages:
            def create(self, **kw):
                test.calls.append(kw)
                text = test.reply
                return types.SimpleNamespace(
                    stop_reason=test.stop, content=[types.SimpleNamespace(type="thinking"),
                                                    types.SimpleNamespace(type="text", text=text)],
                    usage=types.SimpleNamespace(input_tokens=1000, output_tokens=200,
                                                cache_read_input_tokens=0, cache_creation_input_tokens=0))

        class Client:
            def __init__(self, api_key=None):
                self.beta = types.SimpleNamespace(messages=Messages())
        fake.Anthropic = Client
        self._saved = sys.modules.get("anthropic")
        sys.modules["anthropic"] = fake
        self.stop = "end_turn"
        from studio.director import ClaudeDirector
        self.d = ClaudeDirector(api_key="sk-test")

    def tearDown(self):
        if self._saved is None:
            sys.modules.pop("anthropic", None)
        else:
            sys.modules["anthropic"] = self._saved

    def test_structured_call_and_usage(self):
        models = [ModelRegistry().get("juggernaut_xl"), ModelRegistry().get("flux_dev")]
        self.reply = json.dumps({"prompts": [{"model_id": "juggernaut_xl", "prompt": "tags, here", "negative_prompt": "text"}]})
        res = self.d.image_prompts({"product": "x"}, [], None, {"description": "hero"}, models,
                                   [("ref", PNG, "image/png")])
        kw = self.calls[-1]
        self.assertEqual(kw["model"], "claude-opus-5")
        self.assertEqual(kw["fallbacks"], "default")
        self.assertEqual(kw["thinking"], {"type": "adaptive"})
        schema = kw["output_config"]["format"]["schema"]
        self.assertEqual(schema["properties"]["prompts"]["items"]["properties"]["model_id"]["enum"],
                         ["juggernaut_xl", "flux_dev"])
        self.assertEqual(kw["messages"][0]["content"][1]["type"], "image")
        self.assertEqual(res["prompts"][0]["prompt"], "tags, here")
        self.assertAlmostEqual(self.d.last_usage["cost_usd"], 1000 / 1e6 * 5 + 200 / 1e6 * 25)
        from studio.director import normalise_prompts
        norm = normalise_prompts(res, models)
        self.assertEqual(norm["flux_dev"]["prompt"], "tags, here")  # gap filled

    def test_refusal_raises(self):
        self.stop, self.reply = "refusal", ""
        with self.assertRaises(DirectorError):
            self.d.ad_copy({"product": "x"}, [], None)


class FakeComfy(BaseHTTPRequestHandler):
    prompts: dict = {}

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/system_stats":
            return self._send(200, {"system": {"comfyui_version": "0.9", "ram_total": 64e9},
                                    "devices": [{"name": "mps", "vram_total": 64e9, "vram_free": 40e9}]})
        if self.path.startswith("/models/"):
            return self._send(200, ["Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors"]
                              if self.path.endswith("checkpoints") else [])
        if self.path.startswith("/object_info/"):
            return self._send(200, {})
        if self.path.startswith("/history/"):
            pid = self.path.rsplit("/", 1)[1]
            return self._send(200, {pid: {"status": {"status_str": "success", "completed": True},
                                          "outputs": {"9": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}}}})
        if self.path.startswith("/view?"):
            return self._send(200, PNG, "image/png")
        if self.path.startswith("/ws"):
            return self._send(404, {})
        self._send(404, {})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/prompt":
            graph = json.loads(body)["prompt"]
            if any(n["class_type"] == "Nope" for n in graph.values()):
                return self._send(400, {"error": {"message": "Prompt outputs failed validation"},
                                        "node_errors": {"1": {"class_type": "Nope", "errors": [{"message": "bad"}]}}})
            return self._send(200, {"prompt_id": "p1", "number": 1})
        if self.path == "/upload/image":
            assert b'name="image"' in body
            return self._send(200, {"name": "x.png", "subfolder": "video_studio", "type": "input"})
        self._send(200, {})


class ComfyClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeComfy)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.client = ComfyClient(f"http://127.0.0.1:{cls.srv.server_port}")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_health_models_upload_run(self):
        h = self.client.health()
        self.assertEqual((h["ok"], h["device"], h["vram_total_gb"]), (True, "mps", 64.0))
        inst = self.client.installed_files(["checkpoints", "unet"])
        self.assertIn("Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors", inst["checkpoints"])
        with tempfile.NamedTemporaryFile(suffix=".png") as f:
            f.write(PNG)
            f.flush()
            self.assertEqual(self.client.upload_image(Path(f.name)), "video_studio/x.png")
        out = self.client.run({"1": {"class_type": "SaveImage", "inputs": {}}})
        self.assertEqual(out, [(PNG, "out.png")])

    def test_validation_errors_are_readable(self):
        with self.assertRaises(ComfyValidationError) as cm:
            self.client.run({"1": {"class_type": "Nope", "inputs": {}}})
        self.assertIn("Nope: bad", str(cm.exception))

    def test_offline(self):
        self.assertFalse(ComfyClient("http://127.0.0.1:9").health()["ok"])


class StudioApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        studio = Studio(cls.tmp.name, backend=MockComfy(delay=0.02))
        cls.srv = create_server("127.0.0.1", 0, cls.tmp.name, studio=studio)
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.studio.stop()
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Content-Type": "application/json", "Origin": self.base})  # as the page sends
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def project(self, pid):
        return self.call("GET", f"/api/projects/{pid}")[1]

    def test_end_to_end_over_http(self):
        status, p = self.call("POST", "/api/projects", {"brief": {"product": "Trail shoe", "platform": "youtube"},
                                                        "auto_concepts": True})
        self.assertEqual(status, 201)
        pid = p["id"]
        p = wait_until(lambda: (lambda q: q if q["concepts"] and not q["busy"] else None)(self.project(pid)))
        status, p = self.call("POST", f"/api/projects/{pid}/concepts/{p['concepts'][0]['id']}/select")
        sid = p["shots"][0]["id"]
        status, p = self.call("POST", f"/api/projects/{pid}/shots/{sid}/images", {"models": ["juggernaut_xl", "flux_schnell"]})
        self.assertEqual(status, 202)
        p = wait_until(lambda: (lambda q: q if q["stage"] == "pick_image" else None)(self.project(pid)))
        img = p["shots"][0]["images"][0]
        with urllib.request.urlopen(self.base + img["file_url"]) as r:
            self.assertEqual(r.headers["Content-Type"], "image/png")
        with urllib.request.urlopen(self.base + img["file_url"] + "?download=1") as r:
            self.assertIn("attachment", r.headers["Content-Disposition"])
        self.call("POST", f"/api/projects/{pid}/candidates/{img['id']}/select")
        status, p = self.call("POST", f"/api/projects/{pid}/shots/{sid}/videos", {"models": ["wan22_ti2v_5b"]})
        p = wait_until(lambda: (lambda q: q if q["stage"] == "pick_video" else None)(self.project(pid)))
        self.assertEqual(p["shots"][0]["videos"][0]["media_type"], "image/gif")

        status, lst = self.call("GET", "/api/projects")
        self.assertEqual(lst[0]["thumbnail_url"], img["file_url"])
        status, q = self.call("GET", "/api/queue")
        self.assertEqual(q["items"], [])

    def test_system_endpoints(self):
        status, h = self.call("GET", "/api/health")
        self.assertTrue(h["comfyui"]["ok"])
        self.assertEqual(h["director"]["provider"], "offline")
        status, m = self.call("GET", "/api/models")
        self.assertEqual(len(m["image"]), 9)
        self.assertIsNone(m["image"][0]["installed"])
        status, s = self.call("PATCH", "/api/settings", {"anthropic_api_key": "sk-ant-secret-1234", "clip_seconds": 4})
        self.assertNotIn("anthropic_api_key", s)
        self.assertEqual((s["anthropic_api_key_hint"], s["clip_seconds"]), ("…1234", 4.0))
        status, s = self.call("PATCH", "/api/settings", {"director_effort": "extreme"})
        self.assertEqual(status, 400)
        self.call("PATCH", "/api/settings", {"anthropic_api_key": "", "clip_seconds": 3})
        status, pr = self.call("GET", "/api/presets")
        self.assertIn("instagram_reel", [x["id"] for x in pr["platforms"]])
        self.assertIn("short_film", [x["id"] for x in pr["video_types"]])
        status, p = self.call("POST", "/api/projects", {"brief": {"description": "A short film about a lighthouse keeper"}})
        self.assertEqual((status, p["brief"]["video_type"], p["brief"]["end_card"]), (201, "short_film", False))
        self.call("DELETE", f"/api/projects/{p['id']}")
        self.assertEqual(self.call("GET", "/api/projects/ffffff")[0], 404)
        self.assertEqual(self.call("POST", "/api/projects", {"brief": {"aspect_ratio": "7:3"}})[0], 400)

    def test_events_stream(self):
        r = urllib.request.urlopen(self.base + "/api/events", timeout=10)
        self.assertEqual(r.readline().strip(), b"event: hello")
        r.readline(), r.readline()
        self.call("POST", "/api/projects", {"brief": {"product": "Ping"}})
        self.assertEqual(r.readline().strip(), b"event: change")
        data = json.loads(r.readline().decode().split("data: ", 1)[1])
        self.assertTrue(data["project_ids"])
        r.close()


if __name__ == "__main__":
    unittest.main()
