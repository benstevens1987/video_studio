"""Using an existing ComfyUI: finding it, reading its models, matching file names, running only installed models."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from studio import local_comfy as lc
from studio import media
from studio.comfy import ComfyClient, MockComfy
from studio.models import ModelRegistry
from studio.pipeline import Studio
from studio.projects import ProjectError
from studio.settings import Settings, SettingsError

REPO = Path(__file__).resolve().parents[1]
PNG = media.placeholder_png(32, 18, 1)


def make_install(path: Path, version: str, yaml_text: str | None = None) -> Path:
    (path / "comfy").mkdir(parents=True)
    (path / "main.py").write_text("")
    (path / "models" / "checkpoints").mkdir(parents=True)
    (path / "comfyui_version.py").write_text(f'__version__ = "{version}"\n')
    (path / "venv" / "bin").mkdir(parents=True)
    (path / "venv" / "bin" / "python").write_text("")
    if yaml_text:
        (path / "extra_model_paths.yaml").write_text(yaml_text)
    return path


def touch(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


class MacLayout:
    """Two installs side by side (one working, one old), models in a shared folder, spaces in paths."""

    def __init__(self, root: Path, yaml_style: str = "models_subdir"):
        self.home = root / "home dir"
        self.shared = self.home / "Shared Models"
        if yaml_style == "models_subdir":
            yaml_text = (f"comfyui:\n    base_path: {self.shared}/\n    is_default: true\n"
                         "    checkpoints: models/checkpoints/\n    text_encoders: |\n"
                         "        models/text_encoders/\n        models/clip/\n    vae: models/vae/\n")
            mdir = self.shared / "models"
        else:  # absolute paths, no base_path
            yaml_text = (f"shared:\n    checkpoints: \"{self.shared}/checkpoints\"\n"
                         f"    text_encoders: '{self.shared}/text_encoders'\n")
            mdir = self.shared
        self.good = make_install(self.home / "ComfyUI-Installs" / "Personal Video", "0.42.5", yaml_text)
        self.old = make_install(self.home / "ComfyUI-Installs" / "ComfyUI", "0.3.10")
        # What's installed: LTX-Video 2B under its own name, LTX 2.x 22B, Kandinsky, an fp8 T5.
        touch(mdir / "checkpoints" / "LTX" / "ltx-video-2b-v0.9.1.safetensors")
        touch(mdir / "checkpoints" / "ltx-2.5-22b-distilled.safetensors")
        touch(mdir / "checkpoints" / "kandinsky-6.safetensors")
        touch(mdir / "text_encoders" / "t5xxl_fp8_e4m3fn_scaled.safetensors")
        touch(self.old / "models" / "checkpoints" / "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors")


class DetectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mac = MacLayout(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_finds_both_installs_and_never_guesses(self):
        found = lc.find_installs(home=self.mac.home)
        self.assertEqual({Path(i["base_dir"]).name for i in found}, {"Personal Video", "ComfyUI"})
        self.assertEqual({i["version"] for i in found}, {"0.42.5", "0.3.10"})
        with self.assertRaises(lc.AmbiguousInstall):  # none running -> don't pick one
            lc.pick_install(None, "http://127.0.0.1:9", installs=found, stats={}, cwd="")

    def test_picks_the_running_install(self):
        found = lc.find_installs(home=self.mac.home)
        stats = {"system": {"comfyui_version": "0.42.5", "argv": ["main.py"]}}
        best, _, why = lc.pick_install(None, "http://127.0.0.1:8188", installs=found, stats=stats, cwd="")
        self.assertEqual(Path(best["base_dir"]), self.mac.good)
        self.assertIn("version", why)
        # By the folder it runs from, even if versions were equal.
        stats = {"system": {"comfyui_version": "0.3.10"}}
        for i in found:
            i["version"] = "0.3.10"
        best, _, why = lc.pick_install(None, "http://127.0.0.1:8188", installs=found, stats=stats,
                                       cwd=str(self.mac.good))
        self.assertEqual(Path(best["base_dir"]), self.mac.good)
        # Running, same version, unknown folder: still no guess.
        with self.assertRaises(lc.AmbiguousInstall):
            lc.pick_install(None, "http://127.0.0.1:8188", installs=found, stats=stats, cwd="/elsewhere")

    def test_explicit_folder_wins_and_reads_extra_model_paths(self):
        best, _, _ = lc.pick_install(str(self.mac.good))
        self.assertEqual(Path(best["code_dir"]), self.mac.good)
        self.assertTrue(best["python"].endswith("venv/bin/python"))
        files = lc.scan_folders(lc.model_folders(best))
        self.assertIn("LTX/ltx-video-2b-v0.9.1.safetensors", files["checkpoints"])
        self.assertIn("t5xxl_fp8_e4m3fn_scaled.safetensors", files["text_encoders"])
        self.assertNotIn("Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors", files["checkpoints"])

    def test_absolute_yaml_paths(self):
        mac = MacLayout(Path(self.tmp.name) / "b", yaml_style="absolute")
        files = lc.scan_folders(lc.model_folders(lc.install_at(mac.good)))
        self.assertIn("LTX/ltx-video-2b-v0.9.1.safetensors", files["checkpoints"])

    def test_cli_env_is_shell_safe_and_ambiguity_exits_3(self):
        out = subprocess.run([sys.executable, "-m", "studio.local_comfy", "--env", "--comfy-dir", str(self.mac.good)],
                             cwd=REPO, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = subprocess.run(["bash", "-c", out.stdout + '\nprintf "%s\\n" "$COMFY_DIR" "$COMFY_PYTHON"'],
                             capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(got[0], str(self.mac.good))
        env = {"HOME": str(self.mac.home), "PATH": "/usr/bin:/bin"}
        out = subprocess.run([sys.executable, "-m", "studio.local_comfy", "--env", "--comfy-url", "http://127.0.0.1:9"],
                             cwd=REPO, capture_output=True, text=True, env=env)
        self.assertEqual(out.returncode, 3)
        self.assertIn("won't guess", out.stderr)
        self.assertEqual(out.stdout, "")


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.reg = ModelRegistry()

    def file(self, mid, i=0):
        return self.reg.get(mid)["files"][i]

    def test_ltx_2b_under_another_name_but_not_22b(self):
        inst = {"checkpoints": {"ltx-2.5-22b-distilled.safetensors", "ltx-2-19b-dev.safetensors",
                                "ltxv-13b-0.9.7-dev.safetensors", "sub/ltxv-2b-0.9.6-dev-04-25.safetensors"}}
        self.assertEqual(lc.match_file(self.file("ltxv_2b"), inst), "sub/ltxv-2b-0.9.6-dev-04-25.safetensors")
        self.assertIsNone(lc.match_file(self.file("ltxv_2b_distilled"), inst))
        inst["checkpoints"].add("ltxv-2b-0.9.8-distilled.safetensors")
        self.assertEqual(lc.match_file(self.file("ltxv_2b_distilled"), inst), "ltxv-2b-0.9.8-distilled.safetensors")

    def test_fp8_only_as_last_resort_for_text_encoders(self):
        t5 = self.file("ltxv_2b", 1)
        inst = {"clip": {"t5xxl_fp8_e4m3fn.safetensors"}}
        self.assertEqual(lc.match_file(t5, inst), "t5xxl_fp8_e4m3fn.safetensors")  # legacy clip/ folder too
        inst["text_encoders"] = {"t5xxl_fp16.safetensors"}
        self.assertEqual(lc.match_file(t5, inst), "t5xxl_fp16.safetensors")
        flux = self.file("flux_dev")
        self.assertIsNone(lc.match_file(flux, {"diffusion_models": {"flux1-dev-fp8.safetensors"}}))
        self.assertEqual(lc.match_file(flux, {"unet": {"flux1-dev-Q4_K_S.gguf"}}), "flux1-dev-Q4_K_S.gguf")

    def test_lookalikes_and_overrides(self):
        jug = self.file("juggernaut_xl")
        inst = {"checkpoints": {"juggernautXL_lightning.safetensors", "my-favourite.safetensors"}}
        self.assertIsNone(lc.match_file(jug, inst))
        self.assertEqual(lc.match_file(jug, inst, {jug["name"]: "my-favourite.safetensors"}), "my-favourite.safetensors")


class RecordingComfy(MockComfy):
    """Demo backend that reports a fixed set of installed files and records the graphs it runs."""

    def __init__(self, files, nodes=()):
        super().__init__(delay=0)
        self.files, self.nodes, self.graphs = files, set(nodes), []

    def installed_files(self, folders):
        return {f: set(self.files.get(f, ())) for f in folders} | {"_nodes": self.nodes}

    def run(self, graph, on_progress=None, cancelled=None):
        self.graphs.append(graph)
        return super().run(graph, on_progress, cancelled)


class StudioInstalledTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mac = MacLayout(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def studio(self, backend, **settings):
        s = Studio(Path(self.tmp.name) / "data", backend=backend, start_worker=False)
        s.settings._data.update(settings)
        return s

    def test_only_installed_models_run_and_the_ltx_file_is_substituted(self):
        be = RecordingComfy({"checkpoints": {"LTX/ltx-video-2b-v0.9.1.safetensors"},
                             "text_encoders": {"t5xxl_fp16.safetensors"}})
        s = self.studio(be)
        m = s.models()
        self.assertEqual(m["selected"], {"image": [], "video": ["ltxv_2b"]})
        ltx = next(x for x in m["video"] if x["id"] == "ltxv_2b")
        self.assertTrue(ltx["installed"])
        self.assertEqual(ltx["substitutes"][0]["using"], "LTX/ltx-video-2b-v0.9.1.safetensors")
        self.assertEqual(m["install"]["installed"], ["ltxv_2b"])
        self.assertIn("no image step", m["install"]["notes"][0])

        pid = s.projects.create({"brief": {"description": "a cup of coffee"}})["id"]
        p = s.select_concept(pid, s.add_custom_concept(pid, {"title": "T"})["concepts"][0]["id"])
        sid = p["shots"][0]["id"]
        with self.assertRaises(ProjectError) as cm:
            s.start_images(pid, sid, {})
        msg = str(cm.exception)
        self.assertIn("no image step on this Mac yet", msg)
        for name in ("Juggernaut XL v9", "RealVisXL V5", "DreamShaper XL Lightning", "FLUX.1 schnell", "FLUX.1 dev"):
            self.assertIn(name, msg)
        self.assertIn("ComfyUI-GGUF add-on", msg)
        self.assertIn("own photo", msg)

        ref = s.refs.add_upload(PNG, "photo.png")
        p = s.add_own_image(pid, sid, ref.id)
        s.select(pid, p["shots"][0]["images"][0]["id"])
        p = s.start_videos(pid, sid, {"prompts": {"ltxv_2b": {"prompt": "push in"}}})
        self.assertEqual([c["model_id"] for c in p["shots"][0]["videos"]], ["ltxv_2b"])  # not all 4 defaults
        while s.process_next():
            pass
        c = s.projects.get(pid)["shots"][0]["videos"][0]
        self.assertEqual(c["status"], "done", c.get("error"))
        loaders = [n["inputs"] for n in be.graphs[-1].values() if n["class_type"] == "CheckpointLoaderSimple"]
        self.assertEqual(loaders[0]["ckpt_name"], "LTX/ltx-video-2b-v0.9.1.safetensors")

    def test_gguf_addon_missing_means_flux_is_not_installed(self):
        be = RecordingComfy({"unet": {"flux1-schnell-Q8_0.gguf"}, "text_encoders": {"t5xxl_fp16.safetensors",
                             "clip_l.safetensors"}, "vae": {"ae.safetensors"}})
        flux = next(x for x in self.studio(be).models()["image"] if x["id"] == "flux_schnell")
        self.assertFalse(flux["installed"])
        self.assertEqual((flux["missing_files"], flux["custom_nodes_ok"]), ([], False))

    def test_models_folder_on_disk_when_comfyui_is_off(self):
        s = self.studio(ComfyClient("http://127.0.0.1:9"), comfy_dir=str(self.mac.good))
        m = s.models(refresh=True)
        self.assertEqual(m["install"]["source"], "disk")
        self.assertEqual(Path(m["install"]["comfy_install"]), self.mac.good)
        self.assertTrue(any("Shared Models" in d for d in m["install"]["models_dirs"]))
        self.assertEqual(m["install"]["installed"], ["ltxv_2b"])  # with the fp8 T5 as a last resort
        self.assertEqual(m["selected"]["video"], ["ltxv_2b"])
        svd = next(x for x in m["video"] if x["id"] == "svd_xt")
        self.assertEqual(svd["license"], "Stability AI Community License (free under $1M revenue)")
        self.assertGreater(svd["download_gb"], 9)
        # The models folder setting points somewhere else entirely.
        other = Path(self.tmp.name) / "Other Drive" / "models"
        touch(other / "checkpoints" / "svd_xt_1_1.safetensors")
        s.settings._data["models_dir"] = str(other)
        m = s.models(refresh=True)
        self.assertIn("svd_xt", m["install"]["installed"])

    def test_explicit_missing_model_fails_with_plain_words(self):
        s = self.studio(RecordingComfy({}))
        pid = s.projects.create({"brief": {"description": "x"}})["id"]
        p = s.select_concept(pid, s.add_custom_concept(pid, {"title": "T"})["concepts"][0]["id"])
        s.start_images(pid, p["shots"][0]["id"], {"models": ["juggernaut_xl"], "prompts": {"juggernaut_xl": {"prompt": "p"}}})
        s.process_next()
        err = s.projects.get(pid)["shots"][0]["images"][0]["error"]
        self.assertIn("isn't installed", err)
        self.assertIn("Nothing was downloaded", err)

    def test_settings_validation(self):
        st = Settings(Path(self.tmp.name) / "d")
        with self.assertRaises(SettingsError):
            st.update({"models_dir": "/no/such/folder"})
        with self.assertRaises(SettingsError):
            st.update({"file_overrides": ["x"]})
        out = st.update({"models_dir": str(self.mac.shared), "file_overrides": {"a.safetensors": "b.safetensors"}})
        self.assertEqual(out["models_dir"], str(self.mac.shared))


class FakeComfyHandler(BaseHTTPRequestHandler):
    files: dict = {}
    missing_nodes: set = set()   # node types this fake ComfyUI doesn't have (it has every other one)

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
            return self._send(200, {"system": {"comfyui_version": "0.42.5", "ram_total": 64e9},
                                    "devices": [{"name": "mps", "vram_total": 64e9, "vram_free": 40e9}]})
        if self.path.startswith("/models/"):
            return self._send(200, sorted(self.files.get(self.path.rsplit("/", 1)[1], [])))
        if self.path.startswith("/object_info/"):
            name = self.path.rsplit("/", 1)[1]
            return self._send(200, {} if name in self.missing_nodes else {name: {"input": {}}})
        if self.path.startswith("/history/"):
            pid = self.path.rsplit("/", 1)[1]
            return self._send(200, {pid: {"status": {"status_str": "success", "completed": True},
                                          "outputs": {"9": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}}}})
        if self.path.startswith("/view?"):
            return self._send(200, PNG, "image/png")
        self._send(404, {})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/prompt":
            return self._send(200, {"prompt_id": "p1", "number": 1})
        if self.path == "/upload/image":
            return self._send(200, {"name": "x.png", "subfolder": "video_studio", "type": "input"})
        self._send(200, {})


class RealTestScriptTests(unittest.TestCase):
    """scripts/real_test.py against a fake ComfyUI (the real run is for the Mac)."""

    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeComfyHandler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}"
        sys.path.insert(0, str(REPO / "scripts"))
        import real_test
        cls.rt = real_test

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()
        (self.data / "settings.json").write_text(json.dumps({"comfy_url": self.url}))

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = self.rt.main(["--data-dir", str(self.data), *args])
        return code, buf.getvalue()

    def test_photo_fallback_when_no_image_model(self):
        FakeComfyHandler.files = {"checkpoints": ["ltxv-2b-0.9.6-dev-04-25.safetensors"],
                                  "text_encoders": ["t5xxl_fp16.safetensors"]}
        code, out = self.run_script()
        self.assertEqual(code, 2)
        self.assertIn("no image step on this Mac yet", out)
        self.assertIn("--photo", out)
        photo = Path(self.tmp.name) / "my photo.png"
        photo.write_bytes(PNG)
        code, out = self.run_script("--photo", str(photo))
        self.assertEqual(code, 0, out)
        self.assertIn("using your photo", out)
        self.assertIn("using your ltxv-2b-0.9.6-dev-04-25.safetensors", out)
        report = json.loads((self.data / "real_test" / "last_report.json").read_text())
        self.assertTrue(report["ok"])
        clip = report["steps"][-1]
        self.assertEqual((clip["step"], clip["model"], clip["status"]), ("clip", "ltxv_2b", "done"))
        self.assertTrue(Path(clip["file"]).exists())
        self.assertFalse((self.data / "projects").exists())  # the real projects folder is left alone

    def test_image_then_clip(self):
        FakeComfyHandler.files = {"checkpoints": ["DreamShaperXL_Lightning.safetensors", "svd_xt.safetensors"]}
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertIn("[1/2] Image: DreamShaper XL Lightning", out)
        self.assertIn("Stable Video Diffusion XT", out)
        self.assertIn("Result: it worked.", out)

    def test_time_images_times_each_installed_model_and_saves_the_times(self):
        FakeComfyHandler.files = {"checkpoints": ["DreamShaperXL_Lightning.safetensors"],
                                  "diffusion_models": ["z_image_turbo_bf16.safetensors"],
                                  "text_encoders": ["qwen_3_4b.safetensors"], "vae": ["ae.safetensors"]}
        code, out = self.run_script("--time-images")
        self.assertEqual(code, 0, out)
        self.assertIn("juiciest burger", out)
        self.assertIn("not timed on this Mac yet", out)
        self.assertIn("DreamShaper XL Lightning", out)
        self.assertIn("Z-Image Turbo", out)
        stats = json.loads((self.data / "model_stats.json").read_text())   # the main data folder: the app reads it
        self.assertEqual(set(stats), {"dreamshaper_xl_lightning", "z_image_turbo"})
        for st in stats.values():   # the first picture loads the model: kept apart from the warm one
            self.assertEqual((st["cold_runs"], st["warm_runs"]), (1, 1), st)
        self.assertIn("with loading the model", out)
        report = json.loads((self.data / "real_test" / "last_report.json").read_text())
        page = Path(report["project_dir"]) / "compare.html"
        self.assertIn("<img", page.read_text())
        self.assertFalse(any(s["step"] == "clip" for s in report["steps"]))   # images only

    def test_time_images_one_picture_is_saved_as_a_first_time(self):
        FakeComfyHandler.files = {"checkpoints": ["DreamShaperXL_Lightning.safetensors"]}
        code, out = self.run_script("--time-images", "--one-picture")
        self.assertEqual(code, 0, out)
        st = json.loads((self.data / "model_stats.json").read_text())["dreamshaper_xl_lightning"]
        self.assertEqual((st["cold_runs"], st["warm_runs"]), (1, 0), "it never decides quick or stronger")
        self.assertIn("doesn't decide quick or stronger", out)

    def test_time_images_says_which_nodes_an_old_comfyui_lacks(self):
        FakeComfyHandler.files = {"diffusion_models": ["z_image_turbo_bf16.safetensors"],
                                  "text_encoders": ["qwen_3_4b.safetensors"], "vae": ["ae.safetensors"]}
        FakeComfyHandler.missing_nodes = {"ModelComputeDtype"}
        try:
            code, out = self.run_script("--time-images")
        finally:
            FakeComfyHandler.missing_nodes = set()
        self.assertEqual(code, 1)
        self.assertIn("doesn't have the nodes Z-Image Turbo needs (ModelComputeDtype)", out)
        self.assertIn("Update ComfyUI", out)
        self.assertFalse((self.data / "model_stats.json").exists())   # a failure is never saved as a time

    def test_time_images_unknown_model(self):
        FakeComfyHandler.files = {"checkpoints": ["DreamShaperXL_Lightning.safetensors"]}
        with self.assertRaises(SystemExit):
            self.run_script("--time-images", "--models", "nope")

    def test_comfyui_not_running(self):
        (self.data / "settings.json").write_text(json.dumps({"comfy_url": "http://127.0.0.1:9"}))
        code, out = self.run_script()
        self.assertEqual(code, 2)
        self.assertIn("isn't answering", out)


class ScriptSyntaxTests(unittest.TestCase):
    def test_shell_scripts_parse(self):
        for name in ("setup_mac.sh", "start.sh"):
            r = subprocess.run(["bash", "-n", str(REPO / "scripts" / name)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
