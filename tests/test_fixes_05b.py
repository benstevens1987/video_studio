"""The fixes from the review of pull request 10 (task 05b, the Claude CLI director).

(a) A "busy" answer (429, overloaded) or a timeout pauses the whole-video build and keeps the
    finished shots, like "offline"; a timeout on the same shot twice in a row fails that shot.
(b) ``cli_status`` never holds its lock while it runs the program: a slow or hung CLI doesn't block
    /api/health, estimates or other programs. One check at a time per program; meanwhile the others
    get the last known status.
(c) The message when the CLI is about to use a pay-per-use key doesn't promise nothing was charged.
(d) With an API key set and the setting "auto", director_status and the start-up line say the key
    isn't used.
(e) "busy" is among the reasons listed for CliError.
"""
import json
import os
import threading
import time
import unittest
from unittest import mock

from studio import build as B
from studio import cli_director as cli
from studio.cli_director import ClaudeCliDirector, CliError
from studio.director import DirectorError, OfflineDirector
from tests.test_build import Base
from tests.test_claude_cli import BRIEF, CliBase, FakeCli


class BuildPausesWhenBusyOrSlow(Base):
    def tearDown(self):
        super().tearDown()
        cli.forget_status()

    def test_busy_pauses_the_build_and_keeps_finished_shots(self):
        s = self.studio
        pid = self.approved_theme()
        calls = {"n": 0}

        class Busy(OfflineDirector):
            def image_prompts(self, *a, **kw):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise CliError("Claude's servers are busy right now. Try again in a minute.", "busy")
                return super().image_prompts(*a, **kw)
        s._director_override = Busy()
        s.start_build(pid)
        p = self.run_build(pid)
        b = p["build"]
        self.assertEqual((b["status"], b["pause_reason"]), ("paused", "busy"), b["message"])
        self.assertIn("busy", b["message"])
        self.assertIn("Finished shots are kept", b["message"])
        self.assertIn("Resume", b["message"])
        self.assertEqual(b["counts"]["failed"], 0, "busy servers fail no shot")
        self.assertEqual(calls["n"], 2, "the build stopped asking: not every shot failed in turn")
        self.assertTrue([x for x in b["shots"] if x["image_id"] and not x["kept"]], "the shot made before is kept")
        s.resume_build(pid)
        p = self.run_build(pid)
        self.assertEqual(p["build"]["status"], "done", p["build"]["message"])

    def test_the_api_director_being_busy_pauses_too(self):
        s = self.studio
        pid = self.approved_theme()

        class Overloaded(OfflineDirector):
            def image_prompts(self, *a, **kw):
                raise DirectorError("Director API error (529): Overloaded", "busy")
        s._director_override = Overloaded()
        s.start_build(pid)
        b = self.run_build(pid)["build"]
        self.assertEqual((b["status"], b["pause_reason"]), ("paused", "busy"))

    def test_a_timeout_pauses_and_the_same_shot_timing_out_twice_in_a_row_fails_only_that_shot(self):
        s = self.studio
        pid = self.approved_theme()
        asked = []

        class SlowOnShot2(OfflineDirector):
            def image_prompts(self, brief, refs, concept, shot, *a, **kw):
                asked.append(shot["index"])
                if shot["index"] == 1:
                    raise CliError("Claude took longer than 300 seconds and was stopped.", "timeout")
                return super().image_prompts(brief, refs, concept, shot, *a, **kw)
        s._director_override = SlowOnShot2()
        s.start_build(pid)
        b = self.run_build(pid)["build"]
        self.assertEqual((b["status"], b["pause_reason"]), ("paused", "timeout"), b["message"])
        self.assertIn("took longer than", b["message"])
        self.assertEqual(b["counts"]["failed"], 0, "one timeout fails nothing")
        s.resume_build(pid)
        p = self.run_build(pid)
        b = p["build"]
        self.assertEqual(b["status"], "needs_retry", b["message"])
        failed = [x for x in b["shots"] if x["state"] == "failed"]
        self.assertEqual([x["index"] for x in failed], [1], "only the shot that timed out twice fails")
        self.assertIn("second time in a row", failed[0]["error"])
        self.assertEqual(b["counts"]["made"], len(b["shots"]) - 2, "the other shots were made")

    def test_timeouts_only_count_in_a_row(self):
        s = self.studio
        pid = self.approved_theme()
        plan = {"n": 0}

        class Flaky(OfflineDirector):
            # shot 2: timeout, then an answer (its motion prompt), ... never twice in a row
            def image_prompts(self, brief, refs, concept, shot, *a, **kw):
                if shot["index"] == 1:
                    plan["n"] += 1
                    if plan["n"] == 1:
                        raise CliError("Claude took longer than 300 seconds and was stopped.", "timeout")
                return super().image_prompts(brief, refs, concept, shot, *a, **kw)

            def video_prompts(self, brief, refs, concept, shot, *a, **kw):
                if shot["index"] == 1 and plan.get("v") is None:
                    plan["v"] = 1
                    raise CliError("Claude took longer than 300 seconds and was stopped.", "timeout")
                return super().video_prompts(brief, refs, concept, shot, *a, **kw)
        s._director_override = Flaky()
        s.start_build(pid)
        self.assertEqual(self.run_build(pid)["build"]["pause_reason"], "timeout")
        s.resume_build(pid)
        b = self.run_build(pid)["build"]
        self.assertEqual((b["status"], b["pause_reason"]), ("paused", "timeout"),
                         "an answer in between starts the count again: paused, not failed")
        s.resume_build(pid)
        self.assertEqual(self.run_build(pid)["build"]["status"], "done")

    def test_pause_on_lists_busy_and_timeout(self):
        for r in ("busy", "timeout", "offline", "not_signed_in"):
            self.assertIn(r, B.PAUSE_ON)


class StatusNeverBlocks(CliBase):
    def test_a_hung_status_check_doesnt_hold_up_anyone(self):
        self.fake.set("ok", auth_delay=4)
        t = threading.Thread(target=cli.cli_status, args=(str(self.fake.path),), daemon=True)
        t.start()
        deadline = time.monotonic() + 5
        while not self.fake.calls("auth") and time.monotonic() < deadline:
            time.sleep(0.05)
        start = time.monotonic()
        st = cli.cli_status(str(self.fake.path))
        self.assertLess(time.monotonic() - start, 1, "a second caller isn't held up by the running check")
        self.assertTrue(st["checking"])
        self.assertFalse(st["ready"])
        self.assertIn("Checking whether the Claude CLI", st["message"])
        # Another program (another path) is checked on its own, not behind the hung one.
        other = FakeCli()
        try:
            start = time.monotonic()
            self.assertTrue(cli.cli_status(str(other.path))["ready"])
            self.assertLess(time.monotonic() - start, 3)
        finally:
            other.cleanup()
        t.join(10)
        self.assertEqual(len(self.fake.calls("auth")), 1, "one check at a time per program")
        self.assertTrue(cli.cli_status(str(self.fake.path))["ready"])

    def test_while_checking_again_others_get_the_last_known_status(self):
        self.assertTrue(cli.cli_status(str(self.fake.path))["ready"])
        self.fake.set("ok", auth_delay=3)
        t = threading.Thread(target=cli.cli_status, args=(str(self.fake.path), True), daemon=True)
        t.start()
        time.sleep(0.5)
        start = time.monotonic()
        st = cli.cli_status(str(self.fake.path), refresh=True)
        self.assertLess(time.monotonic() - start, 1)
        self.assertTrue(st["ready"], "the last known status")
        self.assertTrue(st["checking"])
        t.join(10)
        self.assertEqual(len(self.fake.calls("auth")), 2)

    def test_a_real_call_waits_for_the_running_check_instead_of_going_offline(self):
        from studio.director import make_director
        self.fake.set("ok", auth_delay=2)
        t = threading.Thread(target=cli.cli_status, args=(str(self.fake.path),), daemon=True)
        t.start()
        time.sleep(0.5)
        settings = {"director_provider": "auto", "claude_cli_path": str(self.fake.path)}
        self.assertIsInstance(make_director(settings), OfflineDirector, "health: no waiting")
        self.assertIsInstance(make_director(settings, wait=True), ClaudeCliDirector)
        t.join(10)

    def test_health_answers_while_the_cli_hangs(self):
        from tests.test_build import offline_data_dir  # noqa: F401 - same set-up as the studio tests
        import tempfile
        from studio.pipeline import Studio
        with tempfile.TemporaryDirectory() as tmp:
            s = Studio(tmp, start_worker=False)
            try:
                s.settings.update({"director_provider": "claude_cli", "claude_cli_path": str(self.fake.path),
                                   "mock_mode": True})
                self.fake.set("ok", auth_delay=4)
                t = threading.Thread(target=s.health, daemon=True)
                t.start()
                time.sleep(0.5)
                start = time.monotonic()
                h = s.health()
                self.assertLess(time.monotonic() - start, 1.5)
                self.assertTrue(h["director"]["claude_cli"]["checking"])
                start = time.monotonic()
                s.director_estimate(None, {"step": "concepts", "brief": BRIEF})
                self.assertLess(time.monotonic() - start, 1.5, "estimates aren't held up either")
                t.join(10)
            finally:
                s.stop()


class Messages(CliBase):
    def test_a_pay_per_use_key_message_promises_nothing_about_charges(self):
        self.fake.set("api_key", api_key_source="ANTHROPIC_API_KEY")
        with self.assertRaises(CliError) as cm:
            self.d.concepts(BRIEF, [], [])
        msg = str(cm.exception)
        self.assertEqual(cm.exception.reason, "not_signed_in")
        self.assertNotIn("Nothing was charged", msg)
        self.assertNotIn("before it asked anything", msg)
        self.assertIn("pay-per-use key", msg)

    def test_busy_is_a_listed_reason(self):
        self.assertIn("busy", CliError.__doc__)

    def test_shared_messages_name_the_product(self):
        self.d.timeout = 0.5
        self.fake.set("sleep")
        with self.assertRaises(CliError) as cm:
            self.d.concepts(BRIEF, [], [])
        self.assertEqual(cm.exception.reason, "timeout")
        self.assertIn("Claude took longer than", str(cm.exception))
        with mock.patch.dict(os.environ, {cli.ENV_PATH: "none"}):
            d = ClaudeCliDirector("haiku")
            with self.assertRaises(CliError) as cm:
                d.concepts(BRIEF, [], [])
        self.assertIn("The Claude CLI isn't installed", str(cm.exception))


class ApiKeyNotUsedInAuto(Base):
    def test_director_status_says_the_key_isnt_used(self):
        s = self.studio
        s.settings.update({"director_provider": "auto", "anthropic_api_key": "sk-ant-test-1234567890"})
        d = s.director_status()
        self.assertTrue(d["api_key_unused"])
        self.assertIn("isn't used", d["summary"])
        self.assertIn("Claude API director", d["summary"])
        s.settings.update({"anthropic_api_key": ""})
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-env"}):
            self.assertTrue(s.director_status()["api_key_unused"])
        self.assertNotIn("api_key_unused", s.director_status())
        s.settings.update({"director_provider": "offline", "anthropic_api_key": "sk-ant-test-1234567890"})
        self.assertNotIn("api_key_unused", s.director_status(), "only auto says so")


class StartUpLine(unittest.TestCase):
    def test_the_start_up_line_says_the_key_isnt_used(self):
        import subprocess
        import sys
        import tempfile
        from pathlib import Path
        from tests.test_clip_rounds import free_port
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "settings.json").write_text(json.dumps({"director_provider": "auto",
                                                              "anthropic_api_key": "sk-ant-test-1234567890"}))
            env = {**{k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}, cli.ENV_PATH: "none"}
            proc = subprocess.Popen([sys.executable, "-m", "studio.server", "--mock", "--port", str(free_port()),
                                     "--data-dir", tmp], cwd=root, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
            try:
                lines = "".join(proc.stdout.readline() for _ in range(3))
            finally:
                proc.terminate()
                proc.wait(10)
                proc.stdout.close()
        self.assertIn("Director: the free offline templates", lines)
        self.assertIn("An Anthropic API key is set but isn't used", lines)


if __name__ == "__main__":
    unittest.main()
