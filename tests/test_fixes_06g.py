"""Task 06g: choosing models, and ComfyUI being off or not starting.

1. ComfyUI off: nothing starts, the work waits (and says so), and when ComfyUI answers again it carries on by
   itself, never with a model whose files are missing (a stand-in, or a plain message).
2. scripts/start.sh with two installs and none running (spaces in the paths): the one last seen running is
   started; when that can't be told, the exact command to choose one, and the studio isn't opened.
3. things.add(): whole words ("the bar" next to "the bartender", "the pub" next to "the publican").
5. _body with a negative Content-Length; _WHERE with "golden bar" and "nutty".
6. A failed picture of a thing: the Terminal command is kept apart for "How to get this model".
7. Pictures of things: every ticked model, two quick ones by default, "Make more" for one thing with its
   own choice (stronger models too), remembered for this video.
8. cli_status(fresh=True) waits a short time and stops on Cancel; a "checking" answer never ends a sign-in
   as failed; lettering adds "..." only when words were dropped.
(4, the footer's retry, is in tests/js/app_logic.test.js.)
"""
import contextlib
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from studio import cli_director as cli
from studio import lettering
from studio import local_comfy as lc
from studio import things as T
from studio.comfy import ComfyClient, MockComfy
from studio.models import ModelRegistry
from studio.pipeline import COMFY_OFF_MESSAGE, Studio, missing_message, split_fix
from studio.projects import ProjectError, clean_brief, find_candidate
from studio.server import create_server
from tests.test_clip_rounds import offline_data_dir, wait_until
from tests.test_comfy_launch import FAKE_COMFY_MAIN, FAKE_PYTHON, free_port
from tests.test_local_comfy import REPO, make_install
from tests.test_things_06f import BEER, Base as ThingsBase

REG = ModelRegistry()


def files_for(models):
    out = {f["folder"]: set() for f in REG.all_files()}
    for f in REG.all_files(set(models)):
        out[f["folder"]].add(f["name"])
    out["_nodes"] = {"UnetLoaderGGUF"}
    return out


class SwitchableComfy(ComfyClient):
    """A ComfyUI that can be switched off and on. While off it answers nothing (like a closed app); on,
    it lists ``models`` as installed and makes placeholder pictures."""

    def __init__(self, models):
        super().__init__("http://127.0.0.1:9")
        self.up = False
        self.files = files_for(models)
        self.runs = []

    def health(self):
        return {"ok": True, "url": self.base} if self.up else {"ok": False, "error": "Can't reach ComfyUI."}

    def installed_files(self, folders):
        return {k: set(v) for k, v in self.files.items()} if self.up else None

    def nodes_missing(self, names):
        return []

    def upload_image(self, path):
        return Path(path).name

    def memory(self):
        return None

    def free(self):
        return True

    def run(self, graph, on_progress=None, cancelled=None):
        if not self.up:
            from studio.comfy import ComfyError
            raise ComfyError(f"Can't reach ComfyUI at {self.base} (refused). Is it running?")
        self.runs.append(graph)
        return MockComfy(delay=0).run(graph, on_progress, cancelled)


class ComfyOffTests(unittest.TestCase):
    """1. Ben's Mac, 2 January: ComfyUI was off, so the studio picked FLUX.1 schnell, which isn't there."""

    installed = ["z_image_turbo", "flux2_klein_4b"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        offline_data_dir(self.tmp.name)
        self.comfy = SwitchableComfy(self.installed)

    def studio(self, worker=False):
        s = Studio(self.tmp.name, backend=self.comfy, start_worker=worker)
        s.settings.update({"auto_review": False, "variations_per_model": 1})
        self.addCleanup(s.stop)
        return s

    def images_while_off(self, s, payload=None):
        pid = s.projects.create({"brief": {"description": "A red fox exploring a snowy town"}})["id"]
        p = s._ensure_hero(pid)
        sid = p["shots"][0]["id"]
        s.start_images(pid, sid, payload or {})
        wait_until(lambda: not s.projects.get(pid)["busy"] and s.projects.get(pid)["shots"][0]["images"])
        return pid, sid

    def images(self, s, pid):
        return s.projects.get(pid)["shots"][0]["images"]

    def test_nothing_starts_while_off_and_it_carries_on_with_installed_models(self):
        s = self.studio()
        self.assertFalse(s.comfy_state(max_age=0)["ok"])
        pid, sid = self.images_while_off(s)
        imgs = self.images(s, pid)
        self.assertTrue(imgs)
        self.assertIn("flux_schnell", {c["model_id"] for c in imgs}, "off: it can't tell, so the usual list is chosen")
        self.assertFalse(s.process_next(), "ComfyUI is off: nothing starts")
        imgs = self.images(s, pid)
        self.assertTrue(all(c["status"] == "queued" and c.get("waiting_for_comfy") for c in imgs))
        self.assertTrue(all(c.get("models_unchecked") for c in imgs), "chosen while it couldn't say what it has")
        q = s.queue()
        self.assertEqual(q["comfyui"], {"ok": False, "checked": True, "message": COMFY_OFF_MESSAGE, "waiting": len(imgs)})
        self.assertEqual(self.comfy.runs, [])
        # It comes back: nothing is left waiting, and no model whose files are missing is run.
        self.comfy.up = True
        while s.process_next():
            pass
        imgs = self.images(s, pid)
        self.assertFalse(any(c.get("waiting_for_comfy") for c in imgs))
        done = [c for c in imgs if c["status"] == "done"]
        self.assertEqual(sorted(c["model_id"] for c in done), sorted(self.installed), "each installed model once")
        self.assertTrue(all(c["status"] in ("done", "cancelled") for c in imgs), [c["status"] for c in imgs])
        flux = [c for c in imgs if c.get("swapped_from") == "flux_schnell" or
                (c["model_id"] == "flux_schnell" and c["status"] == "cancelled")]
        self.assertTrue(flux and f"{REG.get('flux_schnell')['name']} isn't installed" in flux[0]["model_note"])
        self.assertEqual(len(self.comfy.runs), len(done))
        self.assertTrue(s.queue()["comfyui"]["ok"])

    def test_the_worker_waits_and_starts_by_itself_when_comfyui_answers(self):
        s = self.studio(worker=True)
        pid, sid = self.images_while_off(s, {"models": ["z_image_turbo"]})
        wait_until(lambda: all(c.get("waiting_for_comfy") for c in self.images(s, pid)), timeout=10)
        time.sleep(0.5)
        self.assertEqual([c["status"] for c in self.images(s, pid)], ["queued"])
        self.comfy.up = True
        wait_until(lambda: all(c["status"] == "done" for c in self.images(s, pid)), timeout=20)
        self.assertEqual(self.images(s, pid)[0]["model_id"], "z_image_turbo")

    def test_check_again_starts_it_at_once(self):
        s = self.studio()
        pid, _ = self.images_while_off(s, {"models": ["z_image_turbo"]})
        s.comfy_state(max_age=0)
        self.comfy.up = True
        q = s.check_comfy()
        self.assertTrue(q["comfyui"]["ok"])
        self.assertFalse(self.images(s, pid)[0].get("waiting_for_comfy"))

    def test_a_model_chosen_while_it_answered_is_never_swapped_and_says_what_is_missing(self):
        self.comfy.up = True
        s = self.studio()
        s.installed(refresh=True)
        s.settings.update({"only_installed_models": False})
        pid, _ = self.images_while_off(s, {"models": ["flux_schnell"]})
        self.assertFalse(self.images(s, pid)[0].get("models_unchecked"))
        while s.process_next():
            pass
        c = self.images(s, pid)[0]
        self.assertEqual((c["status"], c["model_id"]), ("failed", "flux_schnell"))
        self.assertIn(f"{REG.get('flux_schnell')['name']} isn't installed", c["error"])
        self.assertEqual(c["fix_command"], "python3 scripts/download_models.py --models flux_schnell")
        self.assertNotIn("python3", c["error_short"])

    def test_comfyui_going_away_mid_job_puts_it_back_in_the_queue(self):
        self.comfy.up = True
        s = self.studio()
        pid, _ = self.images_while_off(s, {"models": ["z_image_turbo"]})
        real_run = self.comfy.run

        def run_and_close(graph, on_progress=None, cancelled=None):
            self.comfy.up = False     # closed while the picture was being made
            return real_run(graph, on_progress, cancelled)
        self.comfy.run = run_and_close
        self.assertTrue(s.process_next())
        c = self.images(s, pid)[0]
        self.assertEqual((c["status"], c.get("waiting_for_comfy"), c.get("error")), ("queued", True, None))
        self.assertEqual(len(s._queue), 1)
        self.comfy.run = real_run
        self.comfy.up = True
        self.assertTrue(s.process_next())
        self.assertEqual(self.images(s, pid)[0]["status"], "done")

    def test_pictures_of_things_wait_too(self):
        s = self.studio()
        pid = s.projects.create({"brief": BEER})["id"]
        s.plan_things(pid)
        wait_until(lambda: not s.projects.get(pid)["busy"])
        s.comfy_state(max_age=0)
        p = s.start_thing_pictures(pid, {"models": ["z_image_turbo"]})
        self.assertTrue(all(c.get("waiting_for_comfy") for c in p["things"]["images"]))
        self.assertFalse(s.process_next())
        self.comfy.up = True
        while s.process_next():
            pass
        self.assertTrue(all(c["status"] == "done" for c in s.projects.get(pid)["things"]["images"]))

    def test_demo_mode_can_pretend_comfyui_is_off(self):
        flag = Path(self.tmp.name) / "comfy off"
        flag.write_text("")
        with mock.patch.dict(os.environ, {"VIDEO_STUDIO_DEMO_COMFY_OFF": str(flag)}):
            s = Studio(self.tmp.name, backend=MockComfy(delay=0), start_worker=False)
            self.addCleanup(s.stop)
            self.assertFalse(s.comfy_state(max_age=0)["ok"])
            flag.unlink()
            self.assertTrue(s.comfy_state(max_age=0)["ok"])

    def test_the_api_check_route(self):
        s = self.studio()
        srv = create_server("127.0.0.1", 0, self.tmp.name, studio=s)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/comfyui/check", body=b"{}", headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        out = json.loads(r.read())
        self.assertEqual(r.status, 200)
        self.assertIn("comfyui", out)


class SplitFixTests(unittest.TestCase):
    """6. The card shows the words; the command goes behind "How to get this model"."""

    def test_split(self):
        msg = missing_message({"id": "flux_schnell", "name": "FLUX.1 schnell"},
                              [{"folder": "unet", "name": "flux1-schnell.safetensors", "size_gb": 23.8}])
        short, cmd = split_fix(msg)
        self.assertEqual(cmd, "python3 scripts/download_models.py --models flux_schnell")
        self.assertEqual(short, "FLUX.1 schnell isn't installed. Missing in ComfyUI: unet/flux1-schnell.safetensors "
                                "(~23.8 GB). Nothing was downloaded.")
        self.assertEqual(split_fix("Out of memory."), ("Out of memory.", None))

    def test_thing_card_has_remove_and_the_help(self):
        js = (REPO / "studio" / "static" / "app.js").read_text()
        card = js[js.index("function thingCard("):js.index("function uploadTile(")]
        self.assertIn('"Remove"', card)
        self.assertIn("rejectCandidate(p, c", card)
        self.assertIn("How to get this model", card)
        self.assertIn("failedCardText", card)


class FailedThingPictureTests(ThingsBase):
    def test_a_failed_picture_of_a_thing_can_be_removed(self):
        pid, p = self.planned()
        p = self.s.start_thing_pictures(pid, {"models": ["juggernaut_xl"]})
        c = p["things"]["images"][0]
        self.s._update(pid, c["id"], status="failed", error="ComfyUI stopped.")
        self.s.reject(pid, c["id"])
        _, got = find_candidate(self.s.projects.get(pid), c["id"])
        self.assertTrue(got is None or got.get("approval") == "rejected" or got["status"] == "cancelled", got)


class LastRunningInstallTests(unittest.TestCase):
    """2. Two installs in ~/ComfyUI-Installs ("ComfyUI" and "Personal Video") and none running."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home dir"
        installs = self.home / "ComfyUI-Installs"
        self.plain = make_install(installs / "ComfyUI", "0.9.9")
        self.personal = make_install(installs / "Personal Video", "0.9.9")
        self.launch = self.root / "video studio" / "data" / lc.LAUNCH_FILE
        self.shared = self.root / "AI Drive" / "Shared Models"
        (self.shared / "checkpoints").mkdir(parents=True)

    def remember(self, code, when, **launch):
        lc.remember_launch(self.launch, {"code_dir": str(code), **launch})
        data = json.loads(self.launch.read_text())
        data[os.path.realpath(str(code))]["last_seen"] = when
        self.launch.write_text(json.dumps(data))

    def test_the_last_one_seen_running_is_chosen(self):
        installs = [lc.install_at(self.plain), lc.install_at(self.personal)]
        self.assertEqual(lc.last_running(installs, self.launch)[0], None)
        self.remember(self.personal, 100.0, models_directory=str(self.shared))
        self.remember(self.plain, 50.0)
        best, why = lc.last_running(installs, self.launch)
        self.assertEqual(Path(best["code_dir"]), self.personal)
        self.assertIn("last one seen running", why)
        self.remember(self.plain, 200.0)
        self.assertEqual(Path(lc.last_running(installs, self.launch)[0]["code_dir"]), self.plain)
        # pick_install with the launch file: that one, as it was started.
        self.remember(self.personal, 300.0, models_directory=str(self.shared))
        chosen, found, why = lc.pick_install(None, "http://127.0.0.1:9", installs=installs, launch_file=self.launch)
        self.assertEqual(Path(chosen["code_dir"]), self.personal)
        self.assertEqual(chosen["models_dir"], str(self.shared))
        self.assertIsNone(chosen["matched_by"], "not running: its options are never saved again from this")
        with self.assertRaises(lc.AmbiguousInstall):
            lc.pick_install(None, "http://127.0.0.1:9", installs=installs)

    def test_entries_from_before_have_no_time(self):
        installs = [lc.install_at(self.plain), lc.install_at(self.personal)]
        self.launch.parent.mkdir(parents=True)
        self.launch.write_text(json.dumps({os.path.realpath(str(self.personal)): {
            "base_directory": None, "models_directory": str(self.shared), "extra_model_paths_config": []}}))
        self.assertEqual(Path(lc.last_running(installs, self.launch)[0]["code_dir"]), self.personal,
                         "the only one ever seen running")
        data = json.loads(self.launch.read_text())
        data[os.path.realpath(str(self.plain))] = {"base_directory": None, "extra_model_paths_config": []}
        self.launch.write_text(json.dumps(data))
        best, why = lc.last_running(installs, self.launch)
        self.assertIsNone(best)
        self.assertIn("not when", why)
        # A fresh install (setup_mac.sh) was never seen running.
        data[os.path.realpath(str(self.plain))] = {"fresh_install": True}
        self.launch.write_text(json.dumps(data))
        self.assertEqual(Path(lc.last_running(installs, self.launch)[0]["code_dir"]), self.personal)

    def test_desktop_app_and_terminal_launches_of_the_same_install(self):
        # The ComfyUI desktop app: a relative main.py, run from the install, with its own yaml.
        yaml = str(self.home / "Library" / "Application Support" / "ComfyUI" / "extra_models_config.yaml")
        stats = {"system": {"argv": ["main.py", "--extra-model-paths-config", yaml, "--port", "8000"]}}
        launch = lc.running_launch("http://127.0.0.1:9", stats=stats, cwd=str(self.personal))
        self.assertEqual(Path(launch["code_dir"]), self.personal)
        self.assertTrue(lc.remember_launch(self.launch, launch))
        got = lc.remembered_launch(self.launch, self.personal)
        self.assertEqual((got["started_by"], got["extra_model_paths_config"]), ("desktop", [yaml]))
        self.assertGreater(got["last_seen"], 0)
        # From Terminal with --models-directory: the same entry, now started from Terminal.
        stats = {"system": {"argv": [str(self.personal / "main.py"), "--models-directory", str(self.shared)]}}
        lc.remember_launch(self.launch, lc.running_launch("http://127.0.0.1:9", stats=stats, cwd=""))
        got = lc.remembered_launch(self.launch, self.personal)
        self.assertEqual((got["started_by"], got["models_directory"]), ("terminal", str(self.shared)))
        self.assertEqual(len(json.loads(self.launch.read_text())), 1, "one install, one entry")
        out = subprocess.run([sys.executable, "-m", "studio.local_comfy", "--launch-flags", str(self.launch),
                              "--comfy-dir", str(self.personal)], cwd=REPO, capture_output=True, text=True)
        self.assertIn("LAUNCH_BY=terminal", out.stdout)

    def test_seen_again_soon_after_is_not_written_again(self):
        lc.remember_launch(self.launch, {"code_dir": str(self.plain)})
        first = json.loads(self.launch.read_text())
        with mock.patch.object(lc, "_write_launches") as write:
            lc.remember_launch(self.launch, {"code_dir": str(self.plain)})
        write.assert_not_called()
        with mock.patch.object(lc.time, "time", return_value=time.time() + 120):
            lc.remember_launch(self.launch, {"code_dir": str(self.plain)})
        self.assertGreater(json.loads(self.launch.read_text())[os.path.realpath(str(self.plain))]["last_seen"],
                           first[os.path.realpath(str(self.plain))]["last_seen"])


class StartShTwoInstallsTests(unittest.TestCase):
    """2. start.sh for real (with a fake ComfyUI): two installs, spaces in every path, none running."""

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
        self.home = self.root / "home dir"
        self.installs = {}
        for name in ("ComfyUI", "Personal Video"):
            code = make_install(self.home / "ComfyUI-Installs" / name, "0.9.9")
            # The fake ComfyUI also notes the folder it runs from (start.sh runs "main.py" from the install).
            (code / "main.py").write_text(FAKE_COMFY_MAIN.replace('{"argv": sys.argv,', '{"argv": sys.argv, "cwd": os.getcwd(),'))
            (code / "venv" / "bin" / "python").unlink()
            os.symlink(sys.executable, code / "venv" / "bin" / "python")
            self.installs[name] = code
        self.shared = self.root / "AI Drive" / "Shared Models"
        (self.shared / "checkpoints").mkdir(parents=True)
        self.argv_file = self.root / "comfy argv.json"
        self.launch = self.repo / "data" / lc.LAUNCH_FILE

    def tearDown(self):
        with contextlib.suppress(OSError, ValueError, ProcessLookupError):
            os.kill(json.loads(self.argv_file.read_text())["pid"], 15)   # never leave the fake ComfyUI running
        self.tmp.cleanup()

    def run_start(self):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home),
               "COMFY_PORT": str(free_port()), "STUDIO_PORT": str(free_port()), "FAKE_COMFY_ARGV": str(self.argv_file)}
        r = subprocess.run(["bash", str(self.repo / "scripts" / "start.sh")], env=env, capture_output=True,
                           text=True, timeout=120)
        return r, r.stdout + r.stderr, int(env["COMFY_PORT"])

    def test_starts_the_one_last_seen_running(self):
        lc.remember_launch(self.launch, {"code_dir": str(self.installs["ComfyUI"])})
        data = json.loads(self.launch.read_text())
        next(iter(data.values()))["last_seen"] = 1.0
        self.launch.write_text(json.dumps(data))
        lc.remember_launch(self.launch, {"code_dir": str(self.installs["Personal Video"]),
                                         "models_directory": str(self.shared)})
        r, out, port = self.run_start()
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("STUDIO SERVER", out)
        self.assertNotIn("unbound variable", out)
        argv = json.loads(self.argv_file.read_text())["argv"]
        self.assertEqual(Path(json.loads(self.argv_file.read_text())["cwd"]).name, "Personal Video")
        self.assertEqual(argv[1:], ["--listen", "127.0.0.1", "--port", str(port), "--models-directory", str(self.shared)])

    def test_says_how_to_choose_when_it_cant_tell(self):
        r, out, _ = self.run_start()
        self.assertEqual(r.returncode, 1, out)
        self.assertIn("none of them has been seen running yet", out)
        for code in self.installs.values():
            self.assertIn(f'COMFY_DIR="{code}" ./scripts/start.sh', out)
        self.assertNotIn("STUDIO SERVER", out, "the studio isn't opened without ComfyUI")
        self.assertFalse(self.argv_file.exists(), "no ComfyUI was started")
        # The command it gives works (spaces and all).
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home), "COMFY_START": "plain",
               "COMFY_DIR": str(self.installs["Personal Video"]), "COMFY_PORT": str(free_port()),
               "STUDIO_PORT": str(free_port()), "FAKE_COMFY_ARGV": str(self.argv_file)}
        r = subprocess.run(["bash", str(self.repo / "scripts" / "start.sh")], env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(Path(json.loads(self.argv_file.read_text())["cwd"]).name, "Personal Video")


class WholeWordTests(unittest.TestCase):
    """3 and 5."""

    def names(self, text, **brief):
        return [x["name"] for x in T.offline_plan(clean_brief({"description": text, **brief}))["things"]]

    def test_the_bar_next_to_the_bartender(self):
        names = self.names("A bartender pours a bottle of beer at the bar")
        self.assertIn("The bartender", names)
        self.assertIn("The bar", names)

    def test_the_pub_next_to_the_publican(self):
        names = self.names("The publican pours a bottle of beer in the pub")
        self.assertIn("The publican", names)
        self.assertIn("The pub", names)

    def test_the_same_thing_is_still_dropped(self):
        self.assertTrue(T._within("beer", "bottle of beer"))
        self.assertFalse(T._within("the bar", "the bartender"))
        self.assertFalse(T._within("the pub", "the publican"))
        names = self.names("someone drinking a bottle of beer", must_show=["bottle of beer", "beer"])
        self.assertEqual(len([n for n in names if "beer" in n.lower()]), 1)

    def test_adjectives_end_at_a_word_boundary(self):
        self.assertEqual(T._WHERE.search("a man drinks at the golden bar").group(1), "golden bar")
        self.assertEqual(T._WHERE.search("a squirrel naps in the nutty cafe").group(1), "nutty cafe")
        self.assertIsNone(T._WHERE.search("he eats at the chocolate bar"))
        self.assertIsNone(T._WHERE.search("he holds on the gold bar"))
        self.assertIsNone(T._WHERE.search("a nut bar snack in the nut bar"))


class NegativeLengthTests(unittest.TestCase):
    """5. A negative Content-Length reads nothing (it used to read until the connection closed)."""

    def test_negative_content_length(self):
        with tempfile.TemporaryDirectory() as d:
            offline_data_dir(d)
            s = Studio(d, backend=MockComfy(delay=0), start_worker=False)
            srv = create_server("127.0.0.1", 0, d, studio=s)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with socket.create_connection(("127.0.0.1", srv.server_port), timeout=10) as sock:
                    sock.sendall(b"POST /api/projects HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: -5\r\nConnection: close\r\n\r\n")
                    sock.settimeout(10)
                    head = sock.recv(4096).decode("latin-1")
                self.assertRegex(head, r"^HTTP/1\.[01] (2|4)\d\d ")
            finally:
                srv.shutdown()
                srv.server_close()
                s.stop()


class ThingModelChoiceTests(ThingsBase):
    """7. "Why do we only get those two options in the UI too?" """

    models = ["juggernaut_xl", "flux2_klein_4b", "dreamshaper_xl_lightning", "z_image_turbo", "qwen_image_2512"]

    def test_without_a_choice_two_quick_ones(self):
        pid, p = self.planned()
        plan = self.s.thing_plan(pid)
        self.assertEqual(plan["chosen_by"], "default")
        self.assertEqual(len(plan["model_ids"]), 2)
        self.assertFalse(any(m["heavy"] for m in plan["models"]))
        self.assertEqual(plan["picture_count"], 2 * plan["to_make"])
        ids = [r["id"] for r in plan["choices"]]
        self.assertIn("qwen_image_2512", ids, "the stronger models are offered, with their time")
        qwen = next(r for r in plan["choices"] if r["id"] == "qwen_image_2512")
        self.assertTrue(qwen["heavy"] and qwen["eta_seconds"] > 0)
        self.assertEqual(ids[-1], "qwen_image_2512", "quick ones first")

    def test_every_ticked_model_is_used_with_count_and_time(self):
        pid, p = self.planned()
        ticked = ["juggernaut_xl", "dreamshaper_xl_lightning", "z_image_turbo", "qwen_image_2512"]
        plan = self.s.thing_plan(pid, ticked)
        self.assertEqual(plan["model_ids"], ticked)
        self.assertEqual(plan["chosen_by"], "you")
        self.assertEqual(plan["picture_count"], 4 * plan["to_make"])
        self.assertEqual(plan["estimate_seconds"], round(self.s.round_seconds(
            [REG.get(i) for i in ticked], plan["to_make"])))
        p = self.s.start_thing_pictures(pid, {"models": ticked})
        self.assertEqual(sorted({c["model_id"] for c in p["things"]["images"]}), sorted(ticked))
        self.assertEqual(len(p["things"]["images"]), plan["picture_count"])
        self.assertEqual(p["things"]["models"], ticked, "remembered for this video")

    def test_make_more_for_one_thing_with_a_stronger_model_is_remembered(self):
        pid, p = self.planned()
        self.s.start_thing_pictures(pid)
        self.drain()
        thing = self.s.projects.get(pid)["things"]["items"][0]
        plan = self.s.thing_plan(pid, ["qwen_image_2512"], thing_id=thing["id"])
        self.assertEqual((plan["to_make"], plan["picture_count"], plan["thing_id"]), (1, 1, thing["id"]))
        self.assertEqual(plan["models"][0]["name"], REG.get("qwen_image_2512")["name"])
        self.assertTrue(plan["models"][0]["heavy"])
        p = self.s.start_thing_pictures(pid, {"thing_id": thing["id"], "models": ["qwen_image_2512"]})
        new = [c for c in p["things"]["images"] if c["status"] == "queued"]
        self.assertEqual([(c["thing_id"], c["model_id"]) for c in new], [(thing["id"], "qwen_image_2512")])
        again = self.s.thing_plan(pid)
        self.assertEqual((again["model_ids"], again["chosen_by"]), (["qwen_image_2512"], "remembered"))
        # Another video starts from two quick ones again.
        pid2, _ = self.planned()
        self.assertEqual(self.s.thing_plan(pid2)["chosen_by"], "default")

    def test_a_ticked_model_that_isnt_installed_is_refused_plainly(self):
        pid, p = self.planned()
        with self.assertRaises(ProjectError) as e:
            self.s.start_thing_pictures(pid, {"models": ["flux_schnell", "juggernaut_xl"]})
        self.assertIn(f"{REG.get('flux_schnell')['name']} isn’t installed in your ComfyUI, so no pictures were started",
                      str(e.exception))
        self.assertFalse(self.s.projects.get(pid)["things"]["images"], "nothing was started")
        self.assertEqual(self.s.thing_plan(pid, ["flux_schnell"])["missing"], [REG.get("flux_schnell")["name"]])
        with self.assertRaises(ProjectError):
            self.s.start_thing_pictures(pid, {"models": "juggernaut_xl"})

    def test_the_route_passes_the_thing(self):
        pid, p = self.planned()
        thing = p["things"]["items"][0]
        srv = create_server("127.0.0.1", 0, self.tmp.name, studio=self.s)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", f"/api/projects/{pid}/things/pictures?models=z_image_turbo,qwen_image_2512&thing_id={thing['id']}")
        r = conn.getresponse()
        out = json.loads(r.read())
        self.assertEqual(r.status, 200, out)
        self.assertEqual((out["picture_count"], out["thing_id"]), (2, thing["id"]))

    def test_the_list_shows_the_choice_openly(self):
        js = (REPO / "studio" / "static" / "app.js").read_text()
        self.assertNotIn('h("details", { class: "thing-models" })', js)
        self.assertIn("thingModelsPanel(t)", js)
        self.assertIn("function morePanel(", js)


class FreshStatusTests(unittest.TestCase):
    """8. A sign-in's fresh status check: a short limit, and Cancel stops the wait."""

    def setUp(self):
        cli.forget_status()
        self.addCleanup(cli.forget_status)
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def slow_check(self):
        def check(configured, spec):
            self.release.wait(30)
            return {"installed": True, "ready": False, "signed_in": False, "checked_at": int(time.time())}
        return mock.patch.object(cli, "_check", check)

    def test_short_limit_then_checking(self):
        with self.slow_check():
            t = threading.Thread(target=lambda: cli.cli_status("x", refresh=True), daemon=True)
            t.start()
            wait_until(lambda: cli._CHECKING, step=0.01)
            began = time.monotonic()
            st = cli.cli_status("x", fresh=True, limit=0.6)
            self.assertLess(time.monotonic() - began, 3)
            self.assertTrue(st["checking"], "no fresh answer yet")
            self.assertLessEqual(cli.FRESH_WAIT, 15)
            began = time.monotonic()
            st = cli.cli_status("x", fresh=True, limit=30, cancelled=lambda: True)
            self.assertLess(time.monotonic() - began, 2, "Cancel ends the wait")
            self.assertTrue(st["checking"])
            self.release.set()
            t.join(5)

    def test_a_checking_answer_never_ends_the_sign_in_as_failed(self):
        from studio.ai_connect import SignIns
        from tests.test_claude_cli import FakeCli
        fake = FakeCli()
        self.addCleanup(fake.cleanup)
        fake.set("ok", auth={"loggedIn": False, "authMethod": "none"}, login={"mode": "ok", "delay": 0.3})
        with tempfile.TemporaryDirectory() as d:
            signins = SignIns({"claude_cli_path": str(fake.path)}.get, d, seconds=20, poll=60)
            self.addCleanup(signins.stop_all)
            answers = []
            real = cli.cli_status

            def status(configured="", refresh=False, spec=None, wait=False, fresh=False, limit=cli.FRESH_WAIT,
                       cancelled=None):
                st = real(configured, refresh, spec, wait, fresh, limit, cancelled)
                if fresh and len(answers) < 3 and signins.current("claude"):
                    answers.append(1)   # the first answers after the program ended: still checking
                    return {**st, "ready": False, "signed_in": False, "checking": True}
                return st
            with mock.patch.object(cli, "cli_status", status):
                signins.start("claude")
                run = wait_until(lambda: (lambda r: r if r and r["status"] != "running" else None)(signins.current("claude")),
                                 timeout=30)
            self.assertEqual(run["status"], "done", run)
            self.assertGreaterEqual(len(answers), 2)


class LetteringDotsTests(unittest.TestCase):
    """8. "..." only when words were dropped."""

    def test_a_long_word_that_fits_once_cut_gets_no_dots(self):
        lines, dropped = lettering._shorten("SUPERCALIFRAGILISTIC", 8, 3)
        self.assertEqual(lines, ["SUPERCAL", "IFRAGILI", "STIC"])
        self.assertFalse(dropped)
        s, lines, short = lettering._layout("A" * 20, 320, 4, 3)
        self.assertFalse(any(line.endswith("...") for line in lines) and not short)
        self.assertEqual("".join(lines), "A" * 20)

    def test_dropped_words_still_get_dots(self):
        lines, dropped = lettering._shorten("ONE TWO THREE FOUR FIVE SIX", 9, 1)
        self.assertTrue(dropped and lines[-1].endswith("..."))


if __name__ == "__main__":
    unittest.main()
