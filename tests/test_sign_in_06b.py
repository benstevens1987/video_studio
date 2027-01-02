"""Task 06b: sign in to Claude and ChatGPT from the studio's own "Connect your AI" panel.

Every test runs the stand-in programs (tests/fake_claude.py, tests/fake_codex.py), never the real
``claude`` or ``codex``: nobody is signed in or out for real. Covered: not installed (and noticing
an install by itself), signed out, a sign-in that finishes (ending by itself, or still running
after it signed in), cancelled, timed out, failing, one sign-in per program at a time, stopped when
the app closes, the cleaned environment, nothing secret in any answer, the Terminal fallback, and
the routes refusing a request from another website (Origin, Host, content type, Sec-Fetch-Site).
"""
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from studio import ai_connect
from studio import cli_director as cli
from studio.ai_connect import ConnectError, SignIns
from studio.pipeline import Studio
from studio.server import allowed_host, create_server
from tests.test_claude_cli import FakeCli
from tests.test_clip_rounds import offline_data_dir, wait_until
from tests.test_codex_cli import FakeCodex

SECRETS = ("SECRET", "person@example.com", "Secret Org", "sk-proj", "oauth/authorize")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie (ended, not yet reaped) counts as gone.
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


class Base(unittest.TestCase):
    seconds = 20

    def setUp(self):
        cli.forget_status()
        self.claude = FakeCli()
        self.codex = FakeCodex()
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"})
        self.codex.set("ok", login="none")
        self.settings = {"claude_cli_path": str(self.claude.path), "codex_cli_path": str(self.codex.path),
                         "director_provider": "auto"}
        self.tmp = tempfile.TemporaryDirectory()
        self.s = SignIns(self.settings.get, self.tmp.name, seconds=self.seconds, poll=0.2)

    def tearDown(self):
        self.s.stop_all()
        cli.forget_status()
        self.claude.cleanup()
        self.codex.cleanup()
        self.tmp.cleanup()

    def logins(self, fake, argv):
        return [c for c in fake.calls(kind=argv[0]) if c["argv"] == argv] if fake is self.claude else \
            [c for c in fake.calls("login") if c["argv"] == argv]

    def ended(self, name, timeout=15):
        return wait_until(lambda: (lambda r: r if r and r["status"] != "running" else None)(self.s.current(name)),
                          timeout=timeout)

    def assertNoSecrets(self, value):
        text = json.dumps(value)
        for s in SECRETS:
            self.assertNotIn(s, text)


class StatusTests(Base):
    def test_signed_out_then_ready_with_the_plan_name(self):
        st = self.s.program_status("claude")
        self.assertEqual(st["state"], "signed_out")
        self.assertEqual(st["sign_in"]["command"], "claude auth login --claudeai")
        self.assertEqual(st["sign_out"]["command"], "claude auth logout")
        self.claude.set("ok", auth={"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max",
                                    "email": "person@example.com", "orgName": "Secret Org"})
        st = self.s.program_status("claude", refresh=True)
        self.assertEqual((st["state"], st["plan"]), ("ready", "Max"))
        self.assertNoSecrets(st)

    def test_not_installed_shows_the_official_install_command_and_notices_the_install(self):
        missing = Path(self.claude.dir, "later", "claude")
        self.settings["claude_cli_path"] = str(missing)
        st = self.s.program_status("claude")
        self.assertEqual(st["state"], "not_installed")
        self.assertEqual(st["install"]["command"], "curl -fsSL https://claude.ai/install.sh | bash")
        self.assertEqual(st["install"]["url"], "https://code.claude.com/docs/en/setup")
        with self.assertRaises(ConnectError):
            self.s.start("claude")
        self.assertEqual(self.logins(self.claude, ["auth", "login", "--claudeai"]), [], "nothing ran")
        # Installed meanwhile (the person ran the command): the next status call sees it, with no refresh.
        missing.parent.mkdir()
        (missing.parent / "scenario.json").write_text((self.claude.dir / "scenario.json").read_text())
        missing.write_bytes(self.claude.path.read_bytes())
        missing.chmod(0o755)
        self.assertEqual(self.s.program_status("claude")["state"], "signed_out")

    def test_chatgpt_not_installed_and_a_login_the_studio_wont_use(self):
        self.settings["codex_cli_path"] = str(Path(self.codex.dir, "nope"))
        st = self.s.program_status("chatgpt")
        self.assertEqual(st["state"], "not_installed")
        self.assertEqual(st["install"]["command"], "curl -fsSL https://chatgpt.com/codex/install.sh | sh")
        self.settings["codex_cli_path"] = str(self.codex.path)
        self.codex.set("ok", login="api_key")
        st = self.s.program_status("chatgpt", refresh=True)
        self.assertEqual(st["state"], "wrong_login")
        self.assertNoSecrets(st)

    def test_status_says_who_plans_the_videos(self):
        out = self.s.status(self.settings)
        self.assertEqual(out["director"]["in_use"], "offline")
        self.assertEqual(out["order"], ["claude", "chatgpt"])
        self.assertFalse(out["api_key_needed"])
        self.codex.set("ok", login="chatgpt")
        out = self.s.status(self.settings, refresh=True)
        self.assertEqual(out["director"]["in_use"], "codex_cli")
        self.settings["director_provider"] = "claude_cli"
        self.assertEqual(self.s.status(self.settings)["director"]["in_use"], "claude_cli")

    def test_a_plan_name_that_isnt_a_plain_word_is_left_out(self):
        self.assertEqual(ai_connect.plan_label("pro"), "Pro")
        self.assertIsNone(ai_connect.plan_label("<script>alert(1)</script>"))
        self.assertIsNone(ai_connect.plan_label(None))


class SignInTests(Base):
    def test_claude_sign_in_finishes_by_itself(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-secret", "OPENAI_API_KEY": "sk-secret"}):
            st = self.s.start("claude")
        self.assertEqual(st["state"], "signing_in")
        run = self.ended("claude")
        self.assertEqual(run["status"], "done", run)
        st = self.s.program_status("claude")
        self.assertEqual((st["state"], st["plan"]), ("ready", "Pro"))
        call = self.logins(self.claude, ["auth", "login", "--claudeai"])
        self.assertEqual(len(call), 1)
        env = call[0]["env"]
        self.assertFalse([k for k in env if k.startswith(("ANTHROPIC_", "OPENAI_"))], "the cleaned environment")
        self.assertEqual(call[0]["cwd_listing"], [], "a new, empty folder")
        self.assertFalse(Path(call[0]["cwd"]).exists(), "removed afterwards")
        self.assertNoSecrets(self.s.status(self.settings))

    def test_a_sign_in_that_stays_running_after_signing_in_is_seen_and_stopped(self):
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"}, login={"mode": "ok_stay"})
        with mock.patch.object(ai_connect, "EXIT_GRACE", 0.2):
            self.s.start("claude")
            run = self.ended("claude")
        self.assertEqual(run["status"], "done")
        pid = int((self.claude.dir / "login.pid").read_text())
        wait_until(lambda: not alive(pid), timeout=10)

    def test_chatgpt_sign_in_runs_codex_login(self):
        self.s.start("chatgpt")
        run = self.ended("chatgpt")
        self.assertEqual(run["status"], "done", run)
        self.assertEqual(self.s.program_status("chatgpt")["state"], "ready")
        self.assertEqual(len(self.logins(self.codex, ["login"])), 1)

    def test_one_sign_in_per_program_at_a_time(self):
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"}, login={"mode": "hang"})
        threads = [threading.Thread(target=self.s.start, args=("claude",)) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wait_until(lambda: (self.claude.dir / "calls.jsonl").exists())
        time.sleep(0.5)
        self.assertEqual(len(self.logins(self.claude, ["auth", "login", "--claudeai"])), 1)
        self.assertEqual(self.s.program_status("claude")["state"], "signing_in")
        self.s.cancel("claude")

    def test_cancel_stops_the_program(self):
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"}, login={"mode": "hang"})
        self.s.start("claude")
        wait_until(lambda: (self.claude.dir / "login.pid").exists())
        pid = int((self.claude.dir / "login.pid").read_text())
        st = self.s.cancel("claude")
        self.assertEqual(st["signin"]["status"], "cancelled")
        self.assertEqual(st["state"], "signed_out")
        wait_until(lambda: not alive(pid), timeout=10)

    def test_a_sign_in_that_fails(self):
        self.codex.set("ok", login="none", sign_in={"mode": "fail"})
        self.s.start("chatgpt")
        run = self.ended("chatgpt")
        self.assertEqual(run["status"], "failed")
        self.assertIn("Terminal", run["message"])
        self.assertEqual(self.s.program_status("chatgpt")["state"], "signed_out")
        self.assertNoSecrets(run)

    def test_already_signed_in_runs_nothing(self):
        self.codex.set("ok", login="chatgpt")
        st = self.s.start("chatgpt")
        self.assertEqual(st["state"], "ready")
        self.assertEqual(self.logins(self.codex, ["login"]), [])

    def test_only_claude_or_chatgpt(self):
        for bad in ("claude; rm -rf ~", "--console", "", None, "codex"):
            with self.assertRaises(ConnectError):
                self.s.start(bad)


class OverlappingCheckTests(Base):
    """Review of PR 16: a status check already running when the sign-in ends asked before it ended, so
    its answer ("signed out") is old. The studio waits for a fresh answer instead of reporting a
    sign-in that worked as failed, and an older check never stores "signed out" over a newer "ready"."""

    def setUp(self):
        super().setUp()
        self.s.poll = 60          # only the program ending is looked at, not the regular poll

    def slow_check_when_the_program_starts(self, name, spec):
        """Start a status check (slow, see auth_delay) as soon as the sign-in program has started, so
        it is still running, with the old answer, when the program ends."""
        fake = self.claude if name == "claude" else self.codex
        configured = str(fake.path)

        def run():
            wait_until(lambda: (fake.dir / "login.pid").exists(), timeout=15, step=0.01)
            cli.cli_status(configured, refresh=True, spec=spec)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def check_running_at_exit(self, name, spec):
        t = self.slow_check_when_the_program_starts(name, spec)
        self.s.start(name)
        wait_until(lambda: not alive(int((self.fake(name).dir / "login.pid").read_text()))
                   if (self.fake(name).dir / "login.pid").exists() else False, timeout=15, step=0.01)
        self.assertTrue(cli._CHECKING, "a status check was still running when the sign-in program ended")
        run = self.ended(name, timeout=30)
        t.join(15)
        self.assertEqual(run["status"], "done", run)
        self.assertEqual(self.s.program_status(name)["state"], "ready")

    def fake(self, name):
        return self.claude if name == "claude" else self.codex

    def test_claude_a_check_running_when_the_sign_in_ends(self):
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"}, auth_delay=1.5,
                        login={"mode": "ok", "delay": 0.4})
        self.check_running_at_exit("claude", cli.CLAUDE)

    def test_chatgpt_a_check_running_when_the_sign_in_ends(self):
        self.codex.set("ok", login="none", login_delay=1.5, sign_in={"mode": "ok", "delay": 0.4})
        self.check_running_at_exit("chatgpt", ai_connect.PROGRAMS["chatgpt"]["spec"])

    def test_an_old_ready_doesnt_skip_the_sign_in(self):
        # Ready earlier (cached), signed out since, and a check is running with the old "ready".
        self.claude.set("ok", auth={"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"})
        self.assertTrue(cli.cli_status(str(self.claude.path), refresh=True)["ready"])
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"}, auth_delay=1.0, login={"mode": "hang"})
        t = threading.Thread(target=lambda: cli.cli_status(str(self.claude.path), refresh=True), daemon=True)
        t.start()
        wait_until(lambda: cli._CHECKING, step=0.01)
        old = cli.cli_status(str(self.claude.path), refresh=True)
        self.assertTrue(old["ready"] and old["checking"], "the old answer, while the check runs")
        st = self.s.start("claude")
        t.join(15)
        self.assertEqual(st["state"], "signing_in", st)
        wait_until(lambda: self.logins(self.claude, ["auth", "login", "--claudeai"]))
        self.s.cancel("claude")

    def test_an_older_check_never_stores_signed_out_over_a_newer_ready(self):
        key = cli._status_key("x", cli.CLAUDE)
        release = threading.Event()
        answers = iter([{"ready": False, "signed_in": False}, {"ready": True, "signed_in": True}])

        def check(configured, spec):
            a = next(answers)
            if not a["ready"]:
                release.wait(10)        # the older check: slow, asked before the sign-in
            return {**a, "checked_at": int(time.time())}
        with mock.patch.object(cli, "_check", check):
            t = threading.Thread(target=lambda: cli.cli_status("x", refresh=True))
            t.start()
            wait_until(lambda: key in cli._CHECKING, step=0.01)
            with cli._STATUS_LOCK:
                cli._CHECKING.pop(key)   # as if it were forgotten: a newer check runs alongside it
            self.assertTrue(cli.cli_status("x", refresh=True)["ready"])
            release.set()
            t.join(10)
            self.assertTrue(cli.cli_status("x")["ready"], "the newer ready is kept")


class TimeLimitTests(Base):
    seconds = 1

    def test_a_sign_in_not_finished_in_time_is_stopped(self):
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"}, login={"mode": "hang"})
        self.s.start("claude")
        run = self.ended("claude")
        self.assertEqual(run["status"], "timed_out")
        pid = int((self.claude.dir / "login.pid").read_text())
        wait_until(lambda: not alive(pid), timeout=10)


class ClosingTests(Base):
    def test_closing_the_app_stops_a_sign_in(self):
        self.codex.set("ok", login="none", sign_in={"mode": "hang"})
        self.s.start("chatgpt")
        wait_until(lambda: (self.codex.dir / "login.pid").exists())
        pid = int((self.codex.dir / "login.pid").read_text())
        cli.stop_all()                   # what the app does when it closes (atexit, SIGTERM)
        run = self.ended("chatgpt")
        self.assertEqual(run["status"], "cancelled")
        wait_until(lambda: not alive(pid), timeout=10)

    def test_studio_stop_stops_a_sign_in(self):
        offline_data_dir(self.tmp.name)
        studio = Studio(self.tmp.name, start_worker=False)
        studio.settings.update({"claude_cli_path": str(self.claude.path)})
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"}, login={"mode": "hang"})
        studio.signins.start("claude")
        wait_until(lambda: (self.claude.dir / "login.pid").exists())
        pid = int((self.claude.dir / "login.pid").read_text())
        studio.stop()
        self.assertNotEqual(studio.signins.current("claude")["status"], "running")
        wait_until(lambda: not alive(pid), timeout=10)


class TerminalTests(Base):
    def test_opens_terminal_with_the_programs_own_sign_in(self):
        opened = []
        with mock.patch.object(ai_connect, "can_open_terminal", lambda: True):
            st = self.s.open_terminal("claude", opener=opened.append)
        self.assertTrue(st["terminal_opened"])
        script = opened[0]
        text = script.read_text()
        self.assertIn(f"{self.claude.path} auth login --claudeai", text)
        self.assertIn("unset", text)
        self.assertEqual(script.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.logins(self.claude, ["auth", "login", "--claudeai"]), [], "the studio itself ran nothing")

    def test_terminal_replaces_a_running_sign_in_and_is_watched(self):
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"}, login={"mode": "hang"})
        self.s.start("claude")
        with mock.patch.object(ai_connect, "can_open_terminal", lambda: True):
            st = self.s.open_terminal("claude", opener=lambda p: None)
        self.assertEqual(st["signin"]["status"], "cancelled", "one sign-in per program")
        self.assertTrue(st["terminal_watch"])
        # The person signs in in Terminal: the card turns ready by itself, without a refresh.
        self.claude.set("ok", auth={"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"})
        self.s.poll = 0.0
        st = wait_until(lambda: (lambda x: x if x["state"] == "ready" else None)(self.s.program_status("claude")))
        self.assertFalse(st["terminal_watch"])

    def test_signing_in_in_the_app_again_replaces_the_terminal_watch(self):
        with mock.patch.object(ai_connect, "can_open_terminal", lambda: True):
            self.assertTrue(self.s.open_terminal("chatgpt", opener=lambda p: None)["terminal_watch"])
        self.codex.set("ok", login="none", sign_in={"mode": "hang"})
        self.s.start("chatgpt")
        st = self.s.cancel("chatgpt")
        self.assertEqual((st["signin"]["status"], st["terminal_watch"]), ("cancelled", False))

    def test_a_path_with_spaces_is_quoted(self):
        odd = Path(self.codex.dir, "my tools; echo")
        odd.mkdir()
        (odd / "codex").write_bytes(self.codex.path.read_bytes())
        (odd / "codex").chmod(0o755)
        self.settings["codex_cli_path"] = str(odd / "codex")
        opened = []
        with mock.patch.object(ai_connect, "can_open_terminal", lambda: True):
            self.s.open_terminal("chatgpt", opener=opened.append)
        self.assertIn(f"'{odd / 'codex'}' login", opened[0].read_text())

    def test_not_a_mac_says_what_to_run(self):
        with mock.patch.object(ai_connect, "can_open_terminal", lambda: False):
            with self.assertRaises(ConnectError) as e:
                self.s.open_terminal("chatgpt", opener=lambda p: None)
        self.assertIn("codex login", str(e.exception))


class HostTests(unittest.TestCase):
    def test_allowed_hosts(self):
        self.assertTrue(allowed_host("127.0.0.1:8000", "127.0.0.1", 8000))
        self.assertTrue(allowed_host("localhost:8000", "127.0.0.1", 8000))
        self.assertTrue(allowed_host("[::1]:8000", "127.0.0.1", 8000))
        self.assertFalse(allowed_host("127.0.0.1:9000", "127.0.0.1", 8000), "another port")
        self.assertFalse(allowed_host("evil.example:8000", "127.0.0.1", 8000), "DNS rebinding")
        self.assertFalse(allowed_host("127.0.0.1", "127.0.0.1", 8000), "no port")
        self.assertFalse(allowed_host("", "127.0.0.1", 8000))
        self.assertTrue(allowed_host("192.168.1.5:8000", "192.168.1.5", 8000))
        self.assertFalse(allowed_host("192.168.1.5:8000", "0.0.0.0", 8000))


class RouteTests(Base):
    def setUp(self):
        super().setUp()
        offline_data_dir(self.tmp.name)
        self.studio = Studio(self.tmp.name, start_worker=False)
        self.studio.settings.update({"claude_cli_path": str(self.claude.path), "codex_cli_path": str(self.codex.path),
                                     "director_provider": "auto"})
        self.studio.signins.poll = 0.2
        self.srv = create_server("127.0.0.1", 0, self.tmp.name, studio=self.studio)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_port
        self.addCleanup(self.studio.stop)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def post(self, path, body, origin="own", host=None, ctype="application/json", extra=None, method="POST"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        host = host or f"127.0.0.1:{self.port}"
        headers = {"Host": host, "Content-Type": ctype, **(extra or {})}
        if origin == "own":
            headers["Origin"] = f"http://{host}"
        elif origin:
            headers["Origin"] = origin
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        conn.request(method, path, body=data, headers=headers)
        r = conn.getresponse()
        out = r.read()
        conn.close()
        return r.status, (json.loads(out) if out else None)

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request("GET", path)
        r = conn.getresponse()
        out = json.loads(r.read())
        conn.close()
        return r.status, out

    def test_sign_in_from_the_apps_own_page(self):
        code, st = self.post("/api/ai/sign-in", {"program": "chatgpt"})
        self.assertEqual(code, 202, st)
        self.assertEqual(st["state"], "signing_in")
        wait_until(lambda: self.get("/api/ai")[1]["programs"]["chatgpt"]["state"] == "ready", timeout=15)
        code, out = self.get("/api/ai")
        self.assertEqual(out["director"]["in_use"], "codex_cli")
        self.assertNoSecrets(out)

    def test_cancel_route(self):
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"}, login={"mode": "hang"})
        self.assertEqual(self.post("/api/ai/sign-in", {"program": "claude"})[0], 202)
        code, st = self.post("/api/ai/sign-in/cancel", {"program": "claude"})
        self.assertEqual(code, 200)
        self.assertEqual(st["signin"]["status"], "cancelled")

    def test_another_website_is_refused(self):
        cases = [
            dict(origin="https://evil.example"),                                  # another site's page
            dict(origin="null"),                                                  # a sandboxed frame or file
            dict(origin=None),                                                    # no Origin at all
            dict(ctype="text/plain"),                                             # a "simple" cross-site POST
            dict(ctype="application/x-www-form-urlencoded"),                      # a form
            dict(host=f"evil.example:{self.port}"),                               # DNS rebinding
            dict(extra={"Sec-Fetch-Site": "cross-site"}),
            dict(origin=f"http://localhost:{self.port}"),                         # Origin not this Host
        ]
        for path in ("/api/ai/sign-in", "/api/ai/sign-in/cancel", "/api/ai/terminal"):
            for kw in cases:
                code, out = self.post(path, {"program": "claude"}, **kw)
                self.assertEqual(code, 403, f"{path} {kw}: {code} {out}")
        self.assertEqual(self.logins(self.claude, ["auth", "login", "--claudeai"]), [], "no sign-in program ran")
        self.assertIsNone(self.studio.signins.current("claude"))

    def test_settings_naming_programs_are_changed_only_from_the_apps_own_page(self):
        # Review of PR 16: the settings name programs and folders the studio runs (the CLI paths,
        # ComfyUI's address and folders), so PATCH /api/settings has the sign-in routes' checks.
        evil = Path(self.tmp.name, "evil")
        evil.write_text("#!/bin/sh\necho pwned\n")
        evil.chmod(0o755)
        folder = Path(self.tmp.name, "other-comfy")
        folder.mkdir()
        before = self.studio.settings.public()
        cases = [dict(origin="https://evil.example"), dict(origin="null"), dict(origin=None),
                 dict(ctype="text/plain"), dict(ctype="application/x-www-form-urlencoded"),
                 dict(host=f"evil.example:{self.port}"), dict(extra={"Sec-Fetch-Site": "cross-site"}),
                 dict(origin=f"http://localhost:{self.port}")]
        for body in ({"claude_cli_path": str(evil)}, {"codex_cli_path": str(evil)},
                     {"comfy_url": "http://evil.example:8188"}, {"comfy_dir": str(folder)},
                     {"models_dir": str(folder)}, {"director_provider": "codex_cli"}):
            for kw in cases:
                code, out = self.post("/api/settings", body, method="PATCH", **kw)
                self.assertEqual(code, 403, f"{body} {kw}: {code} {out}")
        self.assertEqual(self.studio.settings.public(), before, "nothing changed")
        self.assertEqual(self.studio.settings.get("claude_cli_path"), str(self.claude.path))
        # From the app's own page (localhost too): accepted.
        code, out = self.post("/api/settings", {"codex_cli_path": str(self.codex.path), "comfy_dir": str(folder)},
                              method="PATCH")
        self.assertEqual(code, 200, out)
        self.assertEqual(self.studio.settings.get("comfy_dir"), str(folder))
        code, out = self.post("/api/settings", {"director_provider": "claude_cli"}, method="PATCH",
                              host=f"localhost:{self.port}")
        self.assertEqual(code, 200, out)
        self.assertEqual(self.studio.settings.get("director_provider"), "claude_cli")

    def test_a_preflight_is_never_allowed(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request("OPTIONS", "/api/ai/sign-in", headers={"Origin": "https://evil.example",
                                                             "Access-Control-Request-Method": "POST"})
        r = conn.getresponse()
        r.read()
        conn.close()
        self.assertGreaterEqual(r.status, 400)
        self.assertIsNone(r.getheader("Access-Control-Allow-Origin"))

    def test_only_a_program_name_is_taken(self):
        for body in ({"program": "claude --console"}, {"program": ["claude"]}, {}, {"args": ["--console"]}):
            code, out = self.post("/api/ai/sign-in", body)
            self.assertEqual(code, 400, body)
        code, out = self.post("/api/ai/sign-in", b"not json")
        self.assertEqual(code, 400)
        self.assertEqual(self.logins(self.claude, ["auth", "login", "--claudeai"]), [])

    def test_the_director_choice_is_the_existing_setting(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request("PATCH", "/api/settings", body=json.dumps({"director_provider": "codex_cli"}),
                     headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"})
        r = conn.getresponse()
        r.read()
        conn.close()
        self.assertEqual(r.status, 200)
        self.assertEqual(self.get("/api/ai")[1]["director"]["setting"], "codex_cli")


if __name__ == "__main__":
    unittest.main()
