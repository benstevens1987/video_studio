"""Fixes after testing the first screens (task 08b): video type guessing (8), failed videos in the
list (4), ComfyUI's --models-directory and sure-match launch saving (9), and setup_mac.sh with a
.venv made by uv (9). The browser-side fixes (1, 5, 6, 7) are tested in tests/js/app_logic.test.js."""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import local_comfy as lc
from studio.pipeline import Studio
from studio.projects import ProjectStore, infer_video_type, project_failure
from tests.test_comfy_launch import FAKE_COMFY_MAIN, FAKE_GIT, FAKE_PYTHON, OFF, free_port
from tests.test_local_comfy import REPO, make_install, touch


class VideoTypeGuessTests(unittest.TestCase):
    """8. Review of pull request 2: adverts described with a kind or platform word, and negated ad words."""

    def guess(self, text, **brief):
        return infer_video_type({"description": text, **brief})

    def test_adverts_named_with_a_kind_or_platform_word(self):
        self.assertEqual(self.guess("A 15s TikTok ad for Aurora cold brew"), "advert")
        self.assertEqual(self.guess("An explainer ad for our app"), "advert")
        self.assertEqual(self.guess("An explainer video ad for our app"), "advert")
        self.assertEqual(self.guess("A documentary-style commercial for hiking boots"), "advert")
        self.assertEqual(self.guess("A TikTok about my cat"), "social")  # a platform alone still hints

    def test_negated_advert_words_dont_make_an_advert(self):
        self.assertNotEqual(self.guess("An ad-free family vlog"), "advert")
        self.assertNotEqual(self.guess("A non-commercial film about my gran"), "advert")
        self.assertEqual(self.guess("A non-commercial film about my gran"), "short_film")
        self.assertNotEqual(self.guess("Not an advert: a walk in the woods"), "advert")
        self.assertNotEqual(self.guess("Road trip, no commercials, just vibes"), "advert")
        self.assertEqual(self.guess("An ad for our ad-free app"), "advert")  # one real advert word is enough

    def test_earlier_rules_still_hold(self):
        self.assertEqual(self.guess("A documentary about a commercial fishing crew"), "documentary")
        self.assertEqual(self.guess("Music video for my band, no ads"), "music_video")
        self.assertEqual(self.guess("A short-film about a lighthouse keeper"), "short_film")
        self.assertEqual(self.guess("A short film about an advertising executive"), "short_film")
        self.assertEqual(self.guess("A lyrical ad for Aurora cold brew"), "advert")
        self.assertEqual(self.guess("The story of our brand", product="Cold brew"), "advert")
        self.assertEqual(self.guess("A red fox exploring a snowy city at night"), "other")

    def test_docs_describe_the_new_rules(self):
        text = (REPO / "docs" / "API.md").read_text()
        for phrase in ("a 15s TikTok ad for Aurora cold brew", "an explainer ad for our app",
                       "an ad-free family vlog", "a non-commercial film about my gran"):
            self.assertIn(phrase, text)


class FailedVideoSummaryTests(unittest.TestCase):
    """4. A video whose images all failed says so in the list, with the error."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ProjectStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def cand(cid, status, **extra):
        return {"id": cid, "status": status, "error": None, "file": None, **extra}

    def project_with(self, images=(), videos=(), **extra):
        pid = self.store.create({"brief": {"description": "A fox"}})["id"]

        def fn(p):
            p["concepts"], p["concept_id"] = [{"id": "k"}], "k"
            p["shots"] = [{"id": "s", "index": 0, "images": list(images), "videos": list(videos),
                           "image_prompts": {"m": {}}, "chosen_image_id": extra.pop("chosen", None),
                           "chosen_video_id": None}]
            p.update(extra)
        self.store.mutate(pid, fn)
        return next(s for s in self.store.list() if s["id"] == pid)

    def test_all_images_failed(self):
        s = self.project_with([self.cand("a", "failed", error="ComfyUI error: out of memory"),
                               self.cand("b", "cancelled")])
        self.assertEqual(s["failed"], {"step": "images", "error": "ComfyUI error: out of memory"})
        self.assertEqual(s["stage"], "images_needed")  # the stage alone said "Starting"

    def test_not_failed_while_something_is_on_its_way_or_done(self):
        self.assertIsNone(self.project_with([self.cand("a", "failed"), self.cand("b", "running")])["failed"])
        self.assertIsNone(self.project_with([self.cand("a", "failed"), self.cand("b", "done")])["failed"])
        self.assertIsNone(self.project_with([self.cand("a", "failed")], busy={"action": "refine"})["failed"])

    def test_all_clips_of_the_chosen_image_failed(self):
        s = self.project_with([self.cand("a", "done")],
                              [self.cand("v", "failed", error="Timed out waiting for ComfyUI.", source_image_id="a")],
                              chosen="a")
        self.assertEqual(s["failed"], {"step": "clips", "error": "Timed out waiting for ComfyUI."})

    def test_director_failed_before_any_image(self):
        p = {"busy": None, "shots": [{"images": [], "image_prompts": {}, "chosen_image_id": None}],
             "last_error": {"action": "image_prompts", "message": "No image model is installed."}}
        self.assertEqual(project_failure(p), {"step": "images", "error": "No image model is installed."})


class ModelsDirectoryTests(unittest.TestCase):
    """9. ComfyUI started with --models-directory and a shared folder outside the install."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.code = make_install(self.root / "ComfyUI Installs" / "Personal Video", "0.9.9")
        self.shared = self.root / "AI Drive" / "Shared Models"
        touch(self.shared / "checkpoints" / "ltxv-2b-0.9.6-dev-04-25.safetensors")
        touch(self.code / "models" / "checkpoints" / "only-in-the-install.safetensors")

    def tearDown(self):
        self.tmp.cleanup()

    def stats(self, *flags):
        return {"system": {"comfyui_version": "0.9.9",
                           "argv": [str(self.code / "main.py"), "--models-directory", str(self.shared), *flags]}}

    def test_reads_models_directory_in_every_form(self):
        got = lc.launch_options(["main.py", "--models-directory", str(self.shared)])
        self.assertEqual(got["models_directory"], str(self.shared))
        got = lc.launch_options(["main.py", f"--models-directory={self.shared}"])
        self.assertEqual(got["models_directory"], str(self.shared))
        got = lc.launch_options(["main.py", "--models-directory", "../../AI Drive/Shared Models"], cwd=str(self.code))
        self.assertEqual(got["models_directory"], str(self.shared))  # relative to the folder it runs from

    def test_it_is_comfyuis_models_folder(self):
        best, _, why = lc.pick_install(None, OFF, installs=[], stats=self.stats(), cwd="")
        self.assertIn("command line", why)
        self.assertEqual(Path(best["models_dir"]), self.shared)
        self.assertEqual(Path(best["base_dir"]), self.code)
        files = lc.scan_folders(lc.model_folders(best))
        self.assertIn("ltxv-2b-0.9.6-dev-04-25.safetensors", files["checkpoints"])
        self.assertNotIn("only-in-the-install.safetensors", files["checkpoints"])  # ComfyUI doesn't read it
        # It beats <--base-directory>/models too.
        best, _, _ = lc.pick_install(None, OFF, installs=[], stats=self.stats("--base-directory", str(self.root)), cwd="")
        self.assertEqual(Path(best["models_dir"]), self.shared)

    def test_remembered_and_passed_again(self):
        path = self.root / "data" / lc.LAUNCH_FILE
        self.assertTrue(lc.remember_launch(path, lc.running_launch(OFF, stats=self.stats(), cwd="")))
        got = lc.remembered_launch(path, self.code)
        self.assertEqual(got["models_directory"], str(self.shared))
        self.assertEqual(lc.launch_flags(got), ["--models-directory", str(self.shared)])
        out = subprocess.run([sys.executable, "-m", "studio.local_comfy", "--launch-flags", str(path),
                              "--comfy-dir", str(self.code)], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        shown = subprocess.run(["bash", "-c", "set -u\n" + out.stdout + 'echo "$LAUNCH_MODELS_DIR"\nprintf "%s\\n" "${LAUNCH_ARGS[@]}"'],
                               capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(shown, [str(self.shared), "--models-directory", str(self.shared)])
        # ComfyUI is off now: the studio still reads the shared folder, and downloads go there.
        s = Studio(self.root / "data", start_worker=False)
        s.settings.override({"comfy_dir": str(self.code), "comfy_url": OFF, "mock_mode": False})
        m = s.models(refresh=True)
        self.assertEqual(m["install"]["source"], "disk")
        self.assertEqual(Path(s.models_dirs()[0]), self.shared)
        self.assertEqual(Path(m["install"]["models_dirs"][0]), self.shared)
        ltx = next(x for x in m["video"] if x["id"] == "ltxv_2b")
        self.assertEqual(ltx["substitutes"][0]["using"], "ltxv-2b-0.9.6-dev-04-25.safetensors")

    def studio_without_comfy_dir(self, stats):
        """A Studio with no comfy_dir setting that sees ``stats`` from the running ComfyUI."""
        s = Studio(self.root / "data", start_worker=False)
        s.settings.override({"comfy_url": OFF, "mock_mode": False})
        real_pick = lc.pick_install
        patches = [mock.patch.object(lc, "find_installs", lambda **kw: [lc.install_at(self.code)]),
                   mock.patch.object(lc, "pick_install",
                                     lambda d, u, **kw: real_pick(d, u, **{**kw, "stats": stats, "cwd": ""}))]
        return s, patches

    def test_saved_only_for_a_sure_match_without_comfy_dir(self):
        launch_file = self.root / "data" / lc.LAUNCH_FILE
        # Matched only by its version (relative main.py, folder unknown): used, but not saved.
        by_version = {"system": {"comfyui_version": "0.9.9",
                                 "argv": ["main.py", "--models-directory", str(self.shared)]}}
        s, patches = self.studio_without_comfy_dir(by_version)
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            s.models(refresh=True)
            self.assertIn("version", s.local_install()["why"])
        self.assertFalse(launch_file.exists())
        # Matched by its command line: saved, with the models directory.
        s, patches = self.studio_without_comfy_dir(self.stats())
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            s.models(refresh=True)
        self.assertEqual(lc.remembered_launch(launch_file, self.code)["models_directory"], str(self.shared))


class StartShModelsDirectoryTests(unittest.TestCase):
    """9. start.sh starts ComfyUI again with the --models-directory it was last seen with."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "video studio"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "scripts" / "start.sh").write_text((REPO / "scripts" / "start.sh").read_text())
        os.symlink(REPO / "studio", self.repo / "studio")
        (self.repo / ".venv" / "bin").mkdir(parents=True)
        fake_py = self.repo / ".venv" / "bin" / "python"
        fake_py.write_text(FAKE_PYTHON.replace("{real}", json.dumps(sys.executable)))
        fake_py.chmod(0o755)
        self.code = make_install(self.root / "ComfyUI Installs" / "Personal Video", "0.9.9")
        (self.code / "main.py").write_text(FAKE_COMFY_MAIN)
        (self.code / "venv" / "bin" / "python").unlink()
        os.symlink(sys.executable, self.code / "venv" / "bin" / "python")
        self.shared = self.root / "AI Drive" / "Shared Models"
        (self.shared / "checkpoints").mkdir(parents=True)
        self.argv_file = self.root / "comfy argv.json"

    def tearDown(self):
        with contextlib.suppress(OSError, ValueError, ProcessLookupError):
            os.kill(json.loads(self.argv_file.read_text())["pid"], 15)  # never leave the fake ComfyUI running
        self.tmp.cleanup()

    def test_models_directory_is_passed_again(self):
        lc.remember_launch(self.repo / "data" / lc.LAUNCH_FILE,
                           {"code_dir": str(self.code), "models_directory": str(self.shared)})
        port = free_port()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root / "home"),
               "COMFY_DIR": str(self.code), "COMFY_PORT": str(port), "STUDIO_PORT": str(free_port()),
               # The studio's models folder setting is that same shared folder: no extra yaml needed.
               "COMFY_MODELS_DIR": str(self.shared), "FAKE_COMFY_ARGV": str(self.argv_file)}
        r = subprocess.run(["bash", str(self.repo / "scripts" / "start.sh")], env=env, capture_output=True,
                           text=True, timeout=120)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("STUDIO SERVER", out)
        argv = json.loads(self.argv_file.read_text())["argv"]
        self.assertEqual(argv[1:], ["--listen", "127.0.0.1", "--port", str(port), "--models-directory", str(self.shared)])
        self.assertFalse((self.repo / "data" / "extra_model_paths.yaml").exists())


# A python whose venv has no pip (like one made by uv): "-m pip" fails, "-m ensurepip" is recorded.
NO_PIP_PYTHON = """#!/bin/bash
if [[ "$1" == -m && "$2" == pip ]]; then
  if [[ -f "$(dirname "$0")/pip-added" ]]; then echo "PIP $*" >> "$FAKE_LOG"; exit 0; fi
  echo "No module named pip" >&2; exit 1
fi
if [[ "$1" == -m && "$2" == ensurepip ]]; then
  [[ -n "${ENSUREPIP_WORKS:-}" ]] || exit 1
  : > "$(dirname "$0")/pip-added"; echo "ENSUREPIP" >> "$FAKE_LOG"; exit 0
fi
exec {real} "$@"
"""
FAKE_UV = """#!/bin/bash
echo "UV $*" >> "$FAKE_LOG"
"""


class SetupWithUvVenvTests(unittest.TestCase):
    """9. setup_mac.sh works when .venv was made by uv and has no pip."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "Ben Home"
        self.home.mkdir()
        self.repo = self.root / "video studio"
        (self.repo / "scripts").mkdir(parents=True)
        for name in ("setup_mac.sh", "models_status.py"):
            (self.repo / "scripts" / name).write_text((REPO / "scripts" / name).read_text())
        (self.repo / "requirements.txt").write_text("anthropic>=1.0,<3\n")
        os.symlink(REPO / "studio", self.repo / "studio")
        self.bin = self.root / "bin"
        brew_py = self.root / "brew python" / "bin"
        brew_py.mkdir(parents=True)
        self.bin.mkdir()
        real = json.dumps(sys.executable)
        files = {
            self.bin / "uname": '#!/bin/bash\ncase "$1" in -m) echo arm64 ;; *) echo Darwin ;; esac\n',
            self.bin / "brew": f'#!/bin/bash\n[[ "$1" == --prefix ]] && echo "{self.root / "brew python"}"\nexit 0\n',
            self.bin / "git": FAKE_GIT,
            brew_py / "python3.12": FAKE_PYTHON.replace("{real}", real),
            self.repo / ".venv" / "bin" / "python": NO_PIP_PYTHON.replace("{real}", real),  # made by uv
        }
        for path, text in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o755)
        self.comfy = make_install(self.home / "ComfyUI", "0.9.9")
        self.log = self.root / "calls.log"
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home), "FAKE_LOG": str(self.log)}

    def tearDown(self):
        self.tmp.cleanup()

    def run_setup(self, **env):
        return subprocess.run(["bash", str(self.repo / "scripts" / "setup_mac.sh"), "--comfy-dir", str(self.comfy)],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=120)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_uv_installs_into_a_venv_without_pip(self):
        uv = self.bin / "uv"
        uv.write_text(FAKE_UV)
        uv.chmod(0o755)
        r = self.run_setup()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Setup complete", r.stdout)
        venv_py = self.repo / ".venv" / "bin" / "python"
        self.assertEqual(self.calls(), [f"UV pip install --python {venv_py} -r {self.repo / 'requirements.txt'}"])
        self.assertEqual(json.loads((self.repo / "data" / "settings.json").read_text())["comfy_dir"], str(self.comfy))

    def test_without_uv_pip_is_added_first(self):
        r = self.run_setup(ENSUREPIP_WORKS="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["ENSUREPIP", f"PIP -m pip install -r {self.repo / 'requirements.txt'}"])

    def test_plain_message_when_neither_works(self):
        r = self.run_setup()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("has no pip, and uv isn't installed", r.stderr)


if __name__ == "__main__":
    unittest.main()
