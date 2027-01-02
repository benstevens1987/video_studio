"""Review of pull request 17 (head 38a495a).

1. A remembered or video model choice with a model no longer installed leaves it out (the usual quick ones
   when none is left); only a choice ticked now is refused, and the plan marks it "missing".
2. scripts/start.sh with the desktop app (fake `open`, fake ComfyUI servers): COMFY_PORT if passed, else
   the port remembered for the install or whichever of the usual ports answers as ComfyUI first; what to do
   when none answers; a note when another install answered; "ComfyUI" or "Comfy Desktop"; Terminal start
   when neither app is there.
3. A job during which ComfyUI stopped answering is put back once; the second time it fails plainly.
4. models_unchecked follows whether ComfyUI answered when the choice was made.
5. queue() lists a put-back job once; _mark_waiting calls don't overlap; comfy_launch.json is written
   atomically.
"""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from studio import local_comfy as lc
from studio.pipeline import Studio
from studio.projects import ProjectError, find_candidate
from tests.test_clip_rounds import offline_data_dir, wait_until
from tests.test_comfy_launch import FAKE_COMFY_MAIN, FAKE_PYTHON, free_port
from tests.test_fixes_06g import SwitchableComfy
from tests.test_local_comfy import REPO, make_install
from tests.test_things_06f import BEER, Base as ThingsBase
from studio.models import ModelRegistry

REG = ModelRegistry()


# -- 1 -------------------------------------------------------------------------------------------------
class RememberedChoiceTests(ThingsBase):
    models = ["juggernaut_xl", "flux2_klein_4b", "z_image_turbo"]

    def remember(self, pid, things=None, video=None):
        def fn(p):
            if things is not None:
                p["things"]["models"] = things
            if video is not None:
                p.setdefault("options", {})["image_models"] = video
        self.s.projects.mutate(pid, fn)

    def test_a_remembered_model_that_has_gone_is_left_out(self):
        pid, _ = self.planned()
        self.remember(pid, things=["flux_schnell", "juggernaut_xl"])
        plan = self.s.thing_plan(pid)
        self.assertEqual((plan["model_ids"], plan["chosen_by"], plan["missing"]),
                         (["juggernaut_xl"], "remembered", []))
        p = self.s.start_thing_pictures(pid)   # "Make pictures" isn't blocked
        self.assertEqual({c["model_id"] for c in p["things"]["images"]}, {"juggernaut_xl"})

    def test_make_more_isnt_blocked_either(self):
        pid, p = self.planned()
        self.remember(pid, things=["flux_schnell", "juggernaut_xl"])
        thing = p["things"]["items"][0]
        p = self.s.start_thing_pictures(pid, {"thing_id": thing["id"]})
        self.assertEqual([c["model_id"] for c in p["things"]["images"]], ["juggernaut_xl"])

    def test_none_left_is_the_usual_quick_ones(self):
        pid, _ = self.planned()
        self.remember(pid, things=["flux_schnell"])
        plan = self.s.thing_plan(pid)
        self.assertEqual(plan["chosen_by"], "default")
        self.assertEqual(len(plan["model_ids"]), 2)
        self.assertNotIn("flux_schnell", plan["model_ids"])
        p = self.s.start_thing_pictures(pid)
        self.assertEqual(sorted({c["model_id"] for c in p["things"]["images"]}), sorted(plan["model_ids"]))

    def test_the_videos_own_choice_the_same(self):
        pid, _ = self.planned()
        self.remember(pid, video=["flux_schnell", "z_image_turbo"])
        plan = self.s.thing_plan(pid)
        self.assertEqual((plan["model_ids"], plan["chosen_by"]), (["z_image_turbo"], "video"))
        self.remember(pid, video=["flux_schnell"])
        self.assertEqual(self.s.thing_plan(pid)["chosen_by"], "default")
        self.s.start_thing_pictures(pid)

    def test_ticked_now_is_still_refused_and_shown_missing(self):
        pid, _ = self.planned()
        with self.assertRaises(ProjectError):
            self.s.start_thing_pictures(pid, {"models": ["flux_schnell", "juggernaut_xl"]})
        plan = self.s.thing_plan(pid, ["flux_schnell", "juggernaut_xl"])
        self.assertEqual(plan["chosen_by"], "you")
        self.assertEqual([m["missing"] for m in plan["models"]], [True, False])


# -- 3, 4, 5 (queue) -----------------------------------------------------------------------------------
class ComfyBase(unittest.TestCase):
    installed = ["z_image_turbo", "flux2_klein_4b"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        offline_data_dir(self.tmp.name)
        self.comfy = SwitchableComfy(self.installed)
        self.s = Studio(self.tmp.name, backend=self.comfy, start_worker=False)
        self.s.settings.update({"auto_review": False, "variations_per_model": 1})
        self.addCleanup(self.s.stop)

    def one_picture(self, model="z_image_turbo"):
        pid = self.s.projects.create({"brief": {"description": "A red fox exploring a snowy town"}})["id"]
        sid = self.s._ensure_hero(pid)["shots"][0]["id"]
        self.s.start_images(pid, sid, {"models": [model]})
        wait_until(lambda: not self.s.projects.get(pid)["busy"] and self.s.projects.get(pid)["shots"][0]["images"])
        return pid, self.s.projects.get(pid)["shots"][0]["images"][0]

    def card(self, pid):
        return self.s.projects.get(pid)["shots"][0]["images"][0]


class ComfyCrashLimitTests(ComfyBase):
    def test_put_back_once_then_failed_plainly(self):
        self.comfy.up = True
        pid, c = self.one_picture()
        real_run = self.comfy.run

        def crash(graph, on_progress=None, cancelled=None):
            self.comfy.up = False           # ComfyUI falls over (out of memory) on this job
            return real_run(graph, on_progress, cancelled)
        self.comfy.run = crash
        self.assertTrue(self.s.process_next())
        self.assertEqual((self.card(pid)["status"], self.card(pid)["comfy_drops"]), ("queued", 1))
        self.comfy.up = True                # reopened: the same job crashes it again
        self.assertTrue(self.s.process_next())
        c = self.card(pid)
        self.assertEqual((c["status"], c["comfy_drops"]), ("failed", 2))
        self.assertIn("may have run out of memory", c["error"])
        self.assertIn("Try a smaller or quicker model", c["error"])
        self.assertFalse(self.s._queue, "not put back a third time")


class UncheckedTests(ComfyBase):
    def test_ticked_while_it_answered_is_checked_even_with_no_install_info(self):
        self.comfy.up = True
        self.s._install_info = {}           # not looked at yet (or a minute old)
        _, c = self.one_picture()
        self.assertFalse(c.get("models_unchecked"))

    def test_chosen_while_off_is_unchecked_even_with_old_install_info(self):
        self.s._install_info = {"source": "comfyui"}   # from when it last answered
        _, c = self.one_picture()
        self.assertTrue(c.get("models_unchecked"))
        self.assertTrue(c.get("waiting_for_comfy"))


class QueueOnceTests(ComfyBase):
    def test_a_put_back_job_is_listed_once(self):
        self.comfy.up = True
        pid, c = self.one_picture()
        with self.s._qcond:
            self.s._running = (pid, c["id"])      # the moment it is put back: running and queued
        self.assertEqual(len(self.s._queue), 1)
        self.assertEqual([x["candidate_id"] for x in self.s.queue()["items"]], [c["id"]])


class MarkWaitingTests(ComfyBase):
    def test_calls_dont_overlap(self):
        self.comfy.up = True
        for _ in range(3):
            self.one_picture()
        inside, most = [0], [0]
        lock = threading.Lock()
        real = self.s.projects.mutate

        def slow_mutate(pid, fn, persist=True):
            with lock:
                inside[0] += 1
                most[0] = max(most[0], inside[0])
            time.sleep(0.02)
            try:
                return real(pid, fn, persist)
            finally:
                with lock:
                    inside[0] -= 1
        self.s.projects.mutate = slow_mutate
        threads = [threading.Thread(target=self.s._mark_waiting, args=(i % 2 == 0,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(most[0], 1)

    def test_a_late_call_follows_the_latest_answer(self):
        self.comfy.up = True
        pid, c = self.one_picture()
        self.s.comfy_state(max_age=0)
        self.s._mark_waiting(True)          # a call for "off" that ran after ComfyUI answered again
        self.assertFalse(self.card(pid).get("waiting_for_comfy"))


class LaunchFileAtomicTests(unittest.TestCase):
    def test_many_writers_lose_nothing_and_it_is_always_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / lc.LAUNCH_FILE
            dirs = [str(Path(tmp) / f"Install {n}") for n in range(12)]
            bad, stop = [], threading.Event()

            def read_all():
                while not stop.is_set():
                    if path.exists():
                        try:
                            json.loads(path.read_text())
                        except ValueError:
                            bad.append(1)

            reader = threading.Thread(target=read_all)
            reader.start()
            writers = [threading.Thread(target=lc.remember_launch, args=(path, {"code_dir": d})) for d in dirs]
            for t in writers:
                t.start()
            for t in writers:
                t.join(10)
            stop.set()
            reader.join(10)
            data = json.loads(path.read_text())
            self.assertEqual(sorted(data), sorted(os.path.realpath(d) for d in dirs))
            self.assertFalse(bad)
            self.assertFalse([f for f in os.listdir(tmp) if f.endswith(".tmp")])


# -- 2 -------------------------------------------------------------------------------------------------
# A fake macOS `open`: "-Ra NAME" finds an app only if NAME is in $FAKE_APPS (|-separated); "-a NAME"
# notes NAME and starts the fake ComfyUI in $FAKE_APP_MAIN on $FAKE_APP_PORT (if set); a URL is ignored.
FAKE_OPEN = r"""#!/bin/bash
case "$1" in
  -Ra) [[ "|$FAKE_APPS|" == *"|$2|"* ]]; exit $?;;
  -a) echo "$2" >> "$FAKE_OPENED"
      if [[ -n "${FAKE_APP_PORT:-}" ]]; then
        nohup "$FAKE_APP_PY" "$FAKE_APP_MAIN" --port "$FAKE_APP_PORT" >/dev/null 2>&1 &
      fi
      exit 0;;
  *) exit 0;;
esac
"""


class NotComfy(BaseHTTPRequestHandler):
    """Some other app on a usual port: it answers, but isn't ComfyUI."""
    def do_GET(self):
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class StartShDesktopAppTests(unittest.TestCase):
    """start.sh when the install was last started by the desktop app (Ben's "Personal Video", 8188)."""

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
        self.bin = self.root / "fake bin"
        self.bin.mkdir()
        (self.bin / "open").write_text(FAKE_OPEN)
        (self.bin / "open").chmod(0o755)
        self.home = self.root / "home dir"
        self.installs = {}
        for name in ("ComfyUI", "Personal Video"):
            code = make_install(self.home / "ComfyUI-Installs" / name, "0.9.9")
            (code / "main.py").write_text(FAKE_COMFY_MAIN)
            (code / "venv" / "bin" / "python").unlink()
            os.symlink(sys.executable, code / "venv" / "bin" / "python")
            self.installs[name] = code
        self.argv_file = self.root / "comfy argv.json"
        self.opened = self.root / "opened.txt"
        self.launch = self.repo / "data" / lc.LAUNCH_FILE
        self.desktop_yaml = str(self.home / "Library" / "Application Support" / "ComfyUI" / "extra_models_config.yaml")
        self.usual = [free_port(), free_port()]
        self.remembered = free_port()
        # Another app (not ComfyUI) already answers on the first usual port.
        self.decoy = HTTPServer(("127.0.0.1", self.usual[0]), NotComfy)
        threading.Thread(target=self.decoy.serve_forever, daemon=True).start()
        self.addCleanup(self.decoy.server_close)
        self.addCleanup(self.decoy.shutdown)

    def tearDown(self):
        with contextlib.suppress(OSError, ValueError, ProcessLookupError):
            os.kill(json.loads(self.argv_file.read_text())["pid"], 15)   # never leave a fake ComfyUI running
        self.tmp.cleanup()

    def remember_desktop(self, port=None):
        """Personal Video was last seen running, started by the desktop app (on ``port``)."""
        entry = {"code_dir": str(self.installs["Personal Video"]), "extra_model_paths_config": [self.desktop_yaml]}
        if port:
            entry["url"] = f"http://127.0.0.1:{port}"
        lc.remember_launch(self.launch, entry)

    def run_start(self, apps="ComfyUI", app_port=None, app="Personal Video", wait=20, **env):
        e = {"PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(self.home),
             "STUDIO_PORT": str(free_port()), "FAKE_COMFY_ARGV": str(self.argv_file),
             "COMFY_USUAL_PORTS": " ".join(map(str, self.usual)), "COMFY_WAIT_SECONDS": str(wait),
             "FAKE_APPS": apps, "FAKE_OPENED": str(self.opened), "FAKE_APP_PY": sys.executable,
             "FAKE_APP_MAIN": str(self.installs[app] / "main.py"), **env}
        if app_port:
            e["FAKE_APP_PORT"] = str(app_port)
        r = subprocess.run(["bash", str(self.repo / "scripts" / "start.sh")], env=e, capture_output=True,
                           text=True, timeout=120)
        return r, r.stdout + r.stderr

    def opened_apps(self):
        return self.opened.read_text().split("\n")[:-1] if self.opened.exists() else []

    def test_waits_for_the_remembered_port(self):
        self.remember_desktop(self.remembered)
        r, out = self.run_start(app_port=self.remembered)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(self.opened_apps(), ["ComfyUI"])
        self.assertIn(f"--comfy-url http://127.0.0.1:{self.remembered}", out)
        self.assertNotIn("Note:", out)

    def test_accepts_whichever_usual_port_answers_as_comfyui(self):
        self.remember_desktop()             # no address remembered
        r, out = self.run_start(app_port=self.usual[1])
        self.assertEqual(r.returncode, 0, out)
        self.assertIn(f"--comfy-url http://127.0.0.1:{self.usual[1]}", out)
        self.assertNotIn(f":{self.usual[0]} -", out)
        self.assertNotIn(f"--comfy-url http://127.0.0.1:{self.usual[0]}", out, "the other app isn't ComfyUI")

    def test_comfy_port_passed_is_the_only_one_waited_for(self):
        self.remember_desktop(self.remembered)
        given = free_port()
        r, out = self.run_start(app_port=self.remembered, wait=3, COMFY_PORT=str(given))
        self.assertEqual(r.returncode, 0, out)
        self.assertIn(f"didn't answer on :{given} within 3 seconds", out)
        self.assertIn(f"--comfy-url http://127.0.0.1:{given}", out)
        with contextlib.suppress(OSError, ValueError, ProcessLookupError):
            os.kill(json.loads(self.argv_file.read_text())["pid"], 15)
        self.argv_file.unlink(missing_ok=True)
        r, out = self.run_start(app_port=given, COMFY_PORT=str(given))
        self.assertIn(f"ComfyUI is answering on :{given}.", out)

    def test_says_what_to_do_when_none_answers(self):
        self.remember_desktop(self.remembered)
        r, out = self.run_start(wait=2)
        self.assertEqual(r.returncode, 0, out)
        self.assertIn(f"didn't answer on :{self.remembered} :{self.usual[0]} :{self.usual[1]} within 2 seconds", out)
        self.assertIn("run ./scripts/start.sh again", out)
        self.assertIn("COMFY_PORT=<port> ./scripts/start.sh", out)

    def test_says_so_when_another_install_answers(self):
        self.remember_desktop(self.remembered)
        r, out = self.run_start(app_port=self.remembered, app="ComfyUI")
        self.assertEqual(r.returncode, 0, out)
        self.assertIn(f"Note: the ComfyUI answering on :{self.remembered} is {self.installs['ComfyUI']}", out)
        self.assertIn(f"not the one chosen ({self.installs['Personal Video']})", out)

    def test_the_app_may_be_called_comfy_desktop(self):
        self.remember_desktop(self.remembered)
        r, out = self.run_start(apps="Comfy Desktop", app_port=self.remembered)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(self.opened_apps(), ["Comfy Desktop"])
        self.assertIn("Opening the Comfy Desktop desktop app", out)

    def test_neither_app_starts_it_from_terminal(self):
        self.remember_desktop(self.remembered)
        port = free_port()
        r, out = self.run_start(apps="", COMFY_PORT=str(port))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(self.opened_apps(), [])
        self.assertIn(f"Starting ComfyUI ({self.installs['Personal Video']}) on :{port}", out)
        argv = json.loads(self.argv_file.read_text())["argv"]
        self.assertEqual(argv[1:5], ["--listen", "127.0.0.1", "--port", str(port)])


if __name__ == "__main__":
    unittest.main()
