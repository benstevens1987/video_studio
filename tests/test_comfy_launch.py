"""Review fixes for using the existing ComfyUI: launch options from argv, remembered launches,
newest-file matching, download planning, caching, run-only settings and real_test time limits."""
import contextlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import local_comfy as lc
from studio.comfy import ComfyClient
from studio.models import ModelRegistry
from studio.pipeline import Studio
from studio.settings import Settings
from tests.test_local_comfy import PNG, REPO, MacLayout, RecordingComfy, make_install, touch

sys.path.insert(0, str(REPO / "scripts"))
import download_models  # noqa: E402
import real_test  # noqa: E402

OFF = "http://127.0.0.1:9"  # nothing listens here, and it isn't a usual ComfyUI port


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LaunchOptionsTests(unittest.TestCase):
    """2. The shared models folder may come from ComfyUI's command line."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.code = make_install(self.root / "Comfy Code", "0.42.5")  # no extra_model_paths.yaml in it
        self.shared = self.root / "AI Drive" / "Shared Models"
        touch(self.shared / "checkpoints" / "ltxv-2b-0.9.6-dev-04-25.safetensors")
        self.yaml = self.root / "AI Drive" / "my paths.yaml"
        self.yaml.write_text(f"shared:\n    base_path: {self.shared}\n    checkpoints: checkpoints\n")
        self.base = self.root / "Comfy Data"
        touch(self.base / "models" / "vae" / "ae.safetensors")

    def tearDown(self):
        self.tmp.cleanup()

    def test_parses_both_options_in_every_form(self):
        got = lc.launch_options([str(self.code / "main.py"), "--listen", "--extra-model-paths-config",
                                 str(self.yaml), "other.yaml", "--base-directory", str(self.base), "--port", "8188"])
        self.assertEqual(got["main"], str(self.code / "main.py"))
        self.assertEqual(got["base_directory"], str(self.base))
        self.assertEqual(got["extra_model_paths_config"], [str(self.yaml), str(self.code / "other.yaml")])
        got = lc.launch_options(["main.py", f"--base-directory={self.base}", "--extra-model-paths-config=a.yaml",
                                 "--extra-model-paths-config", "b.yaml"], cwd=str(self.code))
        self.assertEqual(got["main"], str(self.code / "main.py"))  # relative to the folder it runs from
        self.assertEqual(got["extra_model_paths_config"], [str(self.code / "a.yaml"), str(self.code / "b.yaml")])
        self.assertEqual(lc.launch_options(["main.py"]),
                         {"main": "main.py", "base_directory": None, "models_directory": None,
                          "extra_model_paths_config": []})

    def stats(self):
        return {"system": {"comfyui_version": "0.42.5",
                           "argv": [str(self.code / "main.py"), "--extra-model-paths-config", str(self.yaml),
                                    "--base-directory", str(self.base)]}}

    def test_running_install_reads_models_from_its_command_line(self):
        best, found, why = lc.pick_install(None, OFF, installs=[], stats=self.stats(), cwd="")
        self.assertEqual(Path(best["code_dir"]), self.code)  # found by its argv even though no search found it
        self.assertIn("command line", why)
        self.assertEqual(Path(best["base_dir"]), self.base)
        files = lc.scan_folders(lc.model_folders(best))
        self.assertIn("ltxv-2b-0.9.6-dev-04-25.safetensors", files["checkpoints"])
        self.assertIn("ae.safetensors", files["vae"])  # <base-directory>/models
        # A folder chosen in settings still gets the running ComfyUI's options.
        best, _, _ = lc.pick_install(str(self.code), OFF, stats=self.stats(), cwd="")
        self.assertEqual(best["extra_yamls"], [str(self.yaml)])
        # ...but not those of a different ComfyUI that happens to be running.
        other = make_install(self.root / "Other", "0.3.10")
        best, _, _ = lc.pick_install(str(other), OFF, stats=self.stats(), cwd="")
        self.assertEqual(best["extra_yamls"], [])

    def test_extra_model_paths_yaml_is_read_only_from_the_code_folder(self):
        decoy = self.root / "Decoy Models"
        touch(decoy / "checkpoints" / "decoy.safetensors")
        (self.base / "extra_model_paths.yaml").write_text(f"decoy:\n    base_path: {decoy}\n    checkpoints: checkpoints\n")
        stats = {"system": {"argv": [str(self.code / "main.py"), "--base-directory", str(self.base)]}}
        best, _, _ = lc.pick_install(None, OFF, installs=[], stats=stats, cwd="")
        self.assertEqual(Path(best["base_dir"]), self.base)
        files = lc.scan_folders(lc.model_folders(best))
        self.assertNotIn("decoy.safetensors", files.get("checkpoints", []))  # ComfyUI doesn't read that one
        self.assertIn("ae.safetensors", files["vae"])  # <base-directory>/models still counts
        (self.code / "extra_model_paths.yaml").write_text(self.yaml.read_text())
        files = lc.scan_folders(lc.model_folders(best))
        self.assertIn("ltxv-2b-0.9.6-dev-04-25.safetensors", files["checkpoints"])  # the code folder's one does

    def test_remembered_launch_round_trip_and_shell_flags(self):
        path = self.root / "data" / "comfy_launch.json"
        self.assertIsNone(lc.remembered_launch(path, self.code))
        launch = lc.running_launch(OFF, stats=self.stats(), cwd="")
        self.assertTrue(lc.remember_launch(path, launch))
        got = lc.remembered_launch(path, self.code)
        self.assertEqual(lc.launch_flags(got), ["--base-directory", str(self.base),
                                                "--extra-model-paths-config", str(self.yaml)])
        out = subprocess.run([sys.executable, "-m", "studio.local_comfy", "--launch-flags", str(path),
                              "--comfy-dir", str(self.code)], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        shown = subprocess.run(["bash", "-c", "set -u\n" + out.stdout + 'echo "$LAUNCH_KNOWN"\nprintf "%s\\n" "${LAUNCH_ARGS[@]}"'],
                               capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(shown, ["1", "--base-directory", str(self.base), "--extra-model-paths-config", str(self.yaml)])
        out = subprocess.run([sys.executable, "-m", "studio.local_comfy", "--launch-flags", str(path),
                              "--comfy-dir", str(self.root / "Other")], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(out.returncode, 4)
        self.assertIn("LAUNCH_KNOWN=0", out.stdout)

    def test_version_only_match_neither_passes_on_nor_saves_launch_options(self):
        # Relative main.py and no known working folder: only the version ties it to the chosen folder.
        stats = {"system": {"comfyui_version": "0.42.5",
                            "argv": ["main.py", "--base-directory", "../Comfy Data"]}}
        self.assertIsNone(lc.running_launch(OFF, stats=stats, cwd="")["code_dir"])  # no folder, no guess
        self.assertFalse(lc.remember_launch(self.root / "data" / lc.LAUNCH_FILE,
                                            lc.running_launch(OFF, stats=stats, cwd="")))
        best, _, _ = lc.pick_install(str(self.code), OFF, stats=stats, cwd="")
        self.assertEqual(Path(best["base_dir"]), self.code)  # its options were not passed on
        self.assertIsNone(best["launch"])
        # The Studio doesn't save them either.
        data = self.root / "data"
        s = Studio(data, backend=ComfyClient(OFF), start_worker=False)
        s.settings.override({"comfy_dir": str(self.code), "comfy_url": OFF})
        real_pick = lc.pick_install
        with mock.patch.object(lc, "pick_install",
                               lambda d, u, **kw: real_pick(d, u, **{**kw, "stats": stats, "cwd": ""})):
            s.models(refresh=True)
        self.assertFalse((data / lc.LAUNCH_FILE).exists())
        # Matched by the folder it runs from, they are used (relative paths resolved against it).
        best, _, _ = lc.pick_install(str(self.code), OFF, stats=stats, cwd=str(self.code))
        self.assertEqual(Path(best["base_dir"]), self.base)

    def test_studio_remembers_and_uses_it_when_comfyui_is_off(self):
        data = self.root / "data"
        s = Studio(data, backend=ComfyClient(OFF), start_worker=False)
        s.settings.override({"comfy_dir": str(self.code), "comfy_url": OFF})
        real_pick = lc.pick_install
        with mock.patch.object(lc, "pick_install",
                               lambda d, u, **kw: real_pick(d, u, **{**kw, "stats": self.stats(), "cwd": ""})):
            s.models(refresh=True)
        self.assertEqual(lc.remembered_launch(data / lc.LAUNCH_FILE, self.code)["extra_model_paths_config"],
                         [str(self.yaml)])
        # Now ComfyUI is off: the studio still reads the shared folder it was started with.
        m = s.models(refresh=True)
        self.assertEqual(m["install"]["source"], "disk")
        ltx = next(x for x in m["video"] if x["id"] == "ltxv_2b")
        self.assertEqual([f["folder"] for f in ltx["missing_files"]], ["text_encoders"])  # checkpoint found
        self.assertEqual(ltx["substitutes"][0]["using"], "ltxv-2b-0.9.6-dev-04-25.safetensors")

    def test_start_sh_wont_start_comfyui_without_knowing_its_options(self):
        data_repo = self.root / "repo"
        (data_repo / "scripts").mkdir(parents=True)
        for name in ("start.sh",):
            (data_repo / "scripts" / name).write_text((REPO / "scripts" / name).read_text())
        os.symlink(REPO / "studio", data_repo / "studio")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root),
               "COMFY_DIR": str(self.code), "COMFY_PORT": str(free_port()), "STUDIO_PORT": str(free_port())}
        r = subprocess.run(["bash", str(data_repo / "scripts" / "start.sh")], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("haven't seen how you usually start it", r.stdout)
        self.assertNotIn("unbound variable", r.stderr)
        self.assertFalse((data_repo / "data" / "comfyui.log").exists())  # ComfyUI was not started


FAKE_COMFY_MAIN = r"""
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
port = int(sys.argv[sys.argv.index("--port") + 1])
open(os.environ["FAKE_COMFY_ARGV"], "w").write(json.dumps({"argv": sys.argv, "pid": os.getpid()}))
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"system": {"argv": sys.argv, "comfyui_version": "0.9.9"}, "devices": []}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", port), H).serve_forever()
"""

# A python that fakes "-m venv" / "-m pip" and the studio server, and runs everything else for real.
FAKE_PYTHON = """#!/bin/bash
if [[ "$1" == -m && "$2" == venv ]]; then
  mkdir -p "$3/bin"; cp "$0" "$3/bin/python"; chmod +x "$3/bin/python"; exit 0
fi
if [[ "$1" == -m && "$2" == pip ]]; then exit 0; fi
if [[ "$1" == -m && "$2" == studio.server ]]; then echo "STUDIO SERVER $*"; exit 0; fi
exec {real} "$@"
"""

FAKE_GIT = """#!/bin/bash
# git clone URL DIR -> a fake ComfyUI checkout
if [[ "$1" == clone ]]; then
  if [[ "$2" != */ComfyUI.git ]]; then mkdir -p "$3"; : > "$3/requirements.txt"; exit 0; fi  # a custom node
  mkdir -p "$3/comfy" "$3/models/checkpoints" "$3/custom_nodes"
  cp "$FAKE_COMFY_SRC" "$3/main.py"
  echo '__version__ = "0.9.9"' > "$3/comfyui_version.py"
  : > "$3/requirements.txt"
  exit 0
fi
exit 0
"""


class InstallThenStartTests(unittest.TestCase):
    """setup_mac.sh --install-comfyui, then start.sh starts the ComfyUI it just installed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "Ben Home"
        self.home.mkdir()
        self.repo = self.root / "video studio"
        (self.repo / "scripts").mkdir(parents=True)
        for name in ("setup_mac.sh", "start.sh", "models_status.py"):
            (self.repo / "scripts" / name).write_text((REPO / "scripts" / name).read_text())
        (self.repo / "requirements.txt").write_text("")
        os.symlink(REPO / "studio", self.repo / "studio")
        bin_ = self.root / "bin"
        brew_py = self.root / "brew python" / "bin"
        brew_py.mkdir(parents=True)
        bin_.mkdir()
        scripts = {
            bin_ / "uname": '#!/bin/bash\ncase "$1" in -m) echo arm64 ;; *) echo Darwin ;; esac\n',
            bin_ / "brew": f'#!/bin/bash\n[[ "$1" == --prefix ]] && echo "{self.root / "brew python"}"\nexit 0\n',
            bin_ / "git": FAKE_GIT,
            brew_py / "python3.12": FAKE_PYTHON.replace("{real}", json.dumps(sys.executable)),
        }
        for path, text in scripts.items():
            path.write_text(text)
            path.chmod(0o755)
        (self.root / "fake_main.py").write_text(FAKE_COMFY_MAIN)
        self.argv_file = self.root / "comfy argv.json"
        self.env = {"PATH": f"{bin_}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(self.home),
                    "FAKE_COMFY_SRC": str(self.root / "fake_main.py"), "FAKE_COMFY_ARGV": str(self.argv_file)}

    def tearDown(self):
        with contextlib.suppress(OSError, ValueError, ProcessLookupError):
            os.kill(json.loads(self.argv_file.read_text())["pid"], 15)  # never leave the fake ComfyUI running
        self.tmp.cleanup()

    def run_script(self, name, env=None):
        return subprocess.run(["bash", str(self.repo / "scripts" / name), *([] if env else ["--install-comfyui"])],
                              env={**self.env, **(env or {})}, capture_output=True, text=True, timeout=120)

    def test_install_then_start(self):
        r = self.run_script("setup_mac.sh")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        comfy = self.home / "ComfyUI"
        self.assertTrue((comfy / "main.py").is_file())
        entry = lc.remembered_launch(self.repo / "data" / lc.LAUNCH_FILE, comfy)
        self.assertIsNotNone(entry, "setup_mac.sh --install-comfyui must record a launch for the new ComfyUI")
        self.assertEqual(lc.launch_flags(entry), [])
        self.assertEqual(json.loads((self.repo / "data" / "settings.json").read_text())["comfy_dir"], str(comfy))

        port = free_port()
        r = self.run_script("start.sh", env={"COMFY_PORT": str(port), "STUDIO_PORT": str(free_port())})
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertNotIn("haven't seen how you usually start it", out)
        self.assertIn(f"Starting ComfyUI ({comfy}) on :{port}", out)
        self.assertIn("STUDIO SERVER", out)  # ComfyUI answered and the studio was started
        argv = json.loads(self.argv_file.read_text())["argv"]
        self.assertEqual(argv[1:], ["--listen", "127.0.0.1", "--port", str(port)])  # no extra options

    def test_fresh_install_entry_keeps_a_launch_already_seen(self):
        comfy = make_install(self.root / "Comfy", "0.9.9")
        path = self.root / "data" / lc.LAUNCH_FILE
        self.assertFalse(lc.remember_fresh_install(path, self.root / "nothing here"))
        self.assertFalse(path.exists())
        seen = {"code_dir": str(comfy), "base_directory": str(self.root / "Data"), "extra_model_paths_config": []}
        self.assertTrue(lc.remember_launch(path, seen))
        self.assertTrue(lc.remember_fresh_install(path, comfy))
        self.assertEqual(lc.remembered_launch(path, comfy)["base_directory"], str(self.root / "Data"))


class LaunchFileWriteTests(unittest.TestCase):
    """comfy_launch.json is written through a temporary file of its own."""

    def test_unique_temporary_file_and_nothing_left_behind(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / lc.LAUNCH_FILE
            (Path(d) / "comfy_launch.tmp").write_text("someone else's")  # the old fixed name is not touched
            names = []
            real_mkstemp = tempfile.mkstemp

            def spy(*a, **kw):
                fd, name = real_mkstemp(*a, **kw)
                names.append(name)
                return fd, name

            with mock.patch.object(lc.tempfile, "mkstemp", spy):
                for n in range(2):
                    lc.remember_launch(path, {"code_dir": f"{d}/c{n}", "base_directory": None,
                                              "extra_model_paths_config": []})
            self.assertEqual(len(set(names)), 2)
            self.assertTrue(all(Path(n).parent == Path(d) for n in names))  # same folder: an atomic rename
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["comfy_launch.json", "comfy_launch.tmp"])
            self.assertEqual(len(json.loads(path.read_text())), 2)
            with mock.patch.object(lc.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    lc.remember_launch(path, {"code_dir": f"{d}/c9", "extra_model_paths_config": []})
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["comfy_launch.json", "comfy_launch.tmp"])


class Bash32Tests(unittest.TestCase):
    """1. macOS's bash 3.2: "${A[@]}" with an empty array is "unbound variable" under set -u."""

    def test_every_array_expansion_is_guarded(self):
        for name in ("setup_mac.sh", "start.sh"):
            text = (REPO / "scripts" / name).read_text()
            code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
            bare = re.findall(r'(?<!\+)"\$\{[A-Za-z_]+\[@\]\}"', code)
            self.assertEqual(bare, [], f"{name}: use ${{A[@]+\"${{A[@]}}\"}} for arrays that may be empty")
            for bad in ("mapfile", "readarray", "declare -A", "local -n", ",,}", "^^}", "&>>", "|&"):
                self.assertNotIn(bad, code, f"{name} uses {bad!r}, which bash 3.2 can't run")

    def test_guarded_empty_array_under_set_u(self):
        r = subprocess.run(["bash", "-c", 'set -euo pipefail; A=(); printf "[%s]" x ${A[@]+"${A[@]}"} y'],
                           capture_output=True, text=True)
        self.assertEqual(r.stdout, "[x][y]")


class DownloadPlanTests(unittest.TestCase):
    """3. Files already on disk that ComfyUI hasn't loaded are not downloaded again."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mac = MacLayout(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_on_disk_but_not_loaded_is_skipped_and_installed_is_read_once(self):
        class ListsNothing(ComfyClient):  # running, but not restarted since the files arrived
            def installed_files(self, folders):
                return {f: set() for f in folders} | {"_nodes": set()}
        be = ListsNothing(OFF)
        s = Studio(Path(self.tmp.name) / "data", backend=be, start_worker=False)
        s.settings.override({"comfy_dir": str(self.mac.good)})
        calls = []
        real = s.installed
        s.installed = lambda refresh=False: calls.append(refresh) or real(refresh)
        models_dir = self.mac.shared / "models"
        todo, waiting = download_models.plan_downloads(s, ["ltxv_2b", "svd_xt", "ltxv_2b_distilled"], models_dir)
        self.assertEqual(calls, [True])
        names = {f["name"] for f in todo}
        self.assertIn("svd_xt.safetensors", names)
        self.assertNotIn("ltx-video-2b-v0.9.5.safetensors", names)
        self.assertIn(("ltx-video-2b-v0.9.5.safetensors", "LTX/ltx-video-2b-v0.9.1.safetensors"),
                      {(f["name"], where) for f, where in waiting})
        # The exact file already at its download path counts as well.
        touch(models_dir / "checkpoints" / "svd_xt.safetensors")
        todo, waiting = download_models.plan_downloads(s, ["svd_xt"], models_dir)
        self.assertEqual(todo, [])
        self.assertEqual([f["name"] for f, _ in waiting], ["svd_xt.safetensors"])


class NewestVersionTests(unittest.TestCase):
    """4. LTX-Video 2B: prefer the newest file, keep older ones usable, warn about the version."""

    def setUp(self):
        self.want = ModelRegistry().get("ltxv_2b")["files"][0]

    def test_newest_wins_but_older_still_used(self):
        inst = {"checkpoints": {"ltx-video-2b-v0.9.1.safetensors", "ltxv-2b-0.9.6-dev-04-25.safetensors",
                                "LTX/ltx-video-2b-v0.9.safetensors"}}
        self.assertEqual(lc.match_file(self.want, inst), "ltxv-2b-0.9.6-dev-04-25.safetensors")
        self.assertEqual(lc.match_file(self.want, {"checkpoints": {"ltx-video-2b-v0.9.1.safetensors"}}),
                         "ltx-video-2b-v0.9.1.safetensors")
        self.assertEqual(lc.version_of("LTX/ltx-video-2b-v0.9.1.safetensors"), (0, 9, 1))

    def test_other_versions_come_with_a_warning(self):
        s = Studio(tempfile.mkdtemp(), backend=RecordingComfy(
            {"checkpoints": {"ltx-video-2b-v0.9.1.safetensors"}, "text_encoders": {"t5xxl_fp16.safetensors"}}),
            start_worker=False)
        ltx = next(x for x in s.models()["video"] if x["id"] == "ltxv_2b")
        self.assertTrue(ltx["installed"])
        self.assertIn("made for version 0.9.5", ltx["substitutes"][0]["warning"])
        self.assertIn("version 0.9.1", ltx["substitutes"][0]["warning"])
        s = Studio(tempfile.mkdtemp(), backend=RecordingComfy(
            {"checkpoints": {"LTX/ltx-video-2b-v0.9.5.safetensors"}, "text_encoders": {"t5xxl_fp16.safetensors"}}),
            start_worker=False)
        ltx = next(x for x in s.models()["video"] if x["id"] == "ltxv_2b")
        self.assertTrue(ltx["installed"])
        self.assertEqual(ltx["substitutes"], [])  # the exact file, only in a subfolder: no warning


class QueueTimeoutTests(unittest.TestCase):
    """5. real_test.py gives up when no job is ever picked up."""

    def test_outer_loop_times_out(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        s = Studio(tmp.name, backend=RecordingComfy({}), start_worker=False)
        pid = s.projects.create({"brief": {"description": "x"}})["id"]
        p = s.select_concept(pid, s.add_custom_concept(pid, {"title": "T"})["concepts"][0]["id"])
        s.start_images(pid, p["shots"][0]["id"], {"models": ["juggernaut_xl"], "prompts": {"juggernaut_xl": {"prompt": "p"}}})
        s.process_next = lambda: False  # a job that nothing ever picks up
        c = real_test.run_queue(s, pid, "image", 0.3, "image")
        self.assertEqual(c["status"], "failed")
        self.assertIn("never picked up", c["error"])
        self.assertIn("timed out", real_test.plain(c["error"]))


class InstallCacheTests(unittest.TestCase):
    """6. The home folder is searched only when needed, and again only when the folders change."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mac = MacLayout(Path(self.tmp.name))
        self.s = Studio(Path(self.tmp.name) / "data", start_worker=False)
        self.s.settings.override({"comfy_url": OFF, "mock_mode": False})

    def tearDown(self):
        self.tmp.cleanup()

    def test_search_is_cached_across_refreshes(self):
        calls = []
        real = lc.find_installs
        with mock.patch.object(lc, "find_installs",
                               lambda **kw: calls.append(1) or real(home=self.mac.home)):
            self.s.settings.override({"comfy_dir": str(self.mac.good)})
            self.s.models(refresh=True)
            self.assertEqual(calls, [])  # a folder is set: no search at all
            self.s.settings.override({"comfy_dir": ""})
            for _ in range(3):
                self.s.models(refresh=True)
            self.assertEqual(len(calls), 1)
            self.s.settings.override({"models_dir": str(self.mac.shared)})
            self.s.models(refresh=True)
            self.assertEqual(len(calls), 2)  # models_dir changed: searched again
            self.s.models(refresh=True)
            self.assertEqual(len(calls), 2)


class RunOnlySettingsTests(unittest.TestCase):
    """7. Folders from the environment and the API key never end up in the wrong settings.json."""

    def test_env_folders_are_not_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"COMFY_DIR": tmp, "COMFY_MODELS_DIR": tmp}):
                st = Settings(tmp)
                self.assertEqual((st.get("comfy_dir"), st.get("models_dir")), (tmp, tmp))
                st.update({"clip_seconds": 4})
                saved = json.loads((Path(tmp) / "settings.json").read_text())
                self.assertEqual((saved["comfy_dir"], saved["models_dir"]), ("", ""))
                self.assertEqual(saved["clip_seconds"], 4.0)
                # Set in the Settings screen: that one is saved, and replaces the env value.
                st.update({"models_dir": tmp})
                self.assertEqual(json.loads((Path(tmp) / "settings.json").read_text())["models_dir"], tmp)
                self.assertEqual(st.get("comfy_dir"), tmp)

    def test_demo_mode_from_the_environment_is_not_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"VIDEO_STUDIO_MOCK": "1"}):
                st = Settings(tmp)
                self.assertTrue(st.get("mock_mode"))
                st.update({"clip_seconds": 4})
            self.assertFalse(json.loads((Path(tmp) / "settings.json").read_text())["mock_mode"])
            self.assertFalse(Settings(tmp).get("mock_mode"))

    def test_real_test_does_not_copy_the_api_key(self):
        from tests.test_local_comfy import FakeComfyHandler, RealTestScriptTests
        RealTestScriptTests.setUpClass()
        self.addCleanup(RealTestScriptTests.tearDownClass)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "settings.json").write_text(json.dumps({"comfy_url": RealTestScriptTests.url,
                                                             "anthropic_api_key": "sk-ant-secret-1234"}))
            FakeComfyHandler.files = {"checkpoints": ["DreamShaperXL_Lightning.safetensors", "svd_xt.safetensors"]}
            with contextlib.redirect_stdout(io.StringIO()):
                code = real_test.main(["--data-dir", str(data)])
            self.assertEqual(code, 0)
            for f in (data / "real_test").rglob("*.json"):
                self.assertNotIn("sk-ant-secret", f.read_text(), f)
            self.assertNotIn("anthropic_api_key", real_test.CARRY_OVER)


class HintsAndPortsTests(unittest.TestCase):
    """8. "Similar file" hints only name real variants; port 8000 is checked as well as 8188."""

    def test_similar_files_are_real_variants_only(self):
        reg = ModelRegistry()
        ltx = reg.get("ltxv_2b_distilled")["files"][0]
        inst = {"checkpoints": {"ltx-2.5-22b-distilled.safetensors", "ltxv-13b-0.9.7-dev.safetensors",
                                "ltxv-spatial-upscaler-0.9.7.safetensors", "ltx-video-2b-v0.9.1.safetensors"}}
        self.assertEqual(lc.near_misses(ltx, inst), [])
        vae = reg.get("wan22_ti2v_5b")["files"][-1] if reg.get("wan22_ti2v_5b") else None
        if vae and vae["name"] == "wan2.2_vae.safetensors":
            self.assertEqual(lc.near_misses(vae, {"vae": {"wan_2.1_vae.safetensors"}}), [])
        t5 = reg.get("ltxv_2b")["files"][1]
        self.assertEqual(lc.near_misses(t5, {"text_encoders": {"t5xxl_fp8_e4m3fn.safetensors", "umt5_xxl_fp16.safetensors"}}),
                         ["t5xxl_fp8_e4m3fn.safetensors"])

    def test_port_8000_is_tried_too(self):
        self.assertEqual(lc.candidate_urls("http://127.0.0.1:8188"), ["http://127.0.0.1:8188", "http://127.0.0.1:8000"])
        self.assertEqual(lc.candidate_urls("http://127.0.0.1:8000/"), ["http://127.0.0.1:8000", "http://127.0.0.1:8188"])
        self.assertEqual(lc.candidate_urls("http://10.0.0.5:8188"), ["http://10.0.0.5:8188"])
        answers = {"http://127.0.0.1:8000": {"system": {"comfyui_version": "0.42.5"}}}
        stats, url = lc.find_running("http://127.0.0.1:8188", fetch=answers.get)
        self.assertEqual(url, "http://127.0.0.1:8000")
        # Something else on 8000 (e.g. the studio itself) doesn't count as ComfyUI.
        self.assertEqual(lc.find_running("http://127.0.0.1:8188", fetch=lambda u: {"ok": True}), (None, None))


if __name__ == "__main__":
    unittest.main()
