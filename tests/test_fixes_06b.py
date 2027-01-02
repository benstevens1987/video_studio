"""Fixes from the review of pull request 11 (ChatGPT as the director through the Codex CLI).

(a) ChatGPT estimates use the measured figures (the effort is looked up as "default", as recorded);
(b) a status check still running is "checking" (try again in a moment), never "not installed";
(c) a video's director is recorded only while the setting is "auto";
(d) a damaged picture is a plain CliError, not binascii.Error;
(e) --no-subagents and --no-read-memories are passed when the installed Codex CLI has them;
(f) no date in the comment in ClaudeDirector._call.
Every test uses the stand-in CLIs (tests/fake_codex.py, tests/fake_claude.py); nothing uses a real plan.
"""
import inspect
import threading
import unittest
from unittest import mock

from studio import cli_director as cli
from studio import codex_director as cx
from studio import director as D
from studio.cli_director import ClaudeCliDirector, CliError
from studio.codex_director import CodexCliDirector
from tests.test_claude_cli import BRIEF, FakeCli
from tests.test_build import Base
from tests.test_codex_cli import CodexBase, FakeCodex


class EstimateTests(CodexBase):
    def test_chatgpt_estimates_use_the_measured_figures(self):
        self.d.concepts(BRIEF, [], [])
        usage = self.d.last_usage
        self.assertEqual(usage["effort"], "default")
        self.assertEqual(self.d.stats_effort("concepts"), usage["effort"], "looked up under the word it records")
        asked = []

        def stats(model, action, effort):
            asked.append((model, action, effort))
            return {"calls": 3, "avg_text_input": 1234, "avg_output": 567}
        self.d.stats = stats
        est = self.d.estimate_call("concepts", [{"type": "text", "text": "x" * 100}])
        self.assertEqual(est["basis"], "measured")
        self.assertEqual(est["output_tokens"], 567)
        self.assertEqual(asked[-1], ("codex-default", "concepts", "default"))
        # A fixed effort (review is always medium) is recorded and looked up as "medium".
        self.d.estimate_call("review", [])
        self.assertEqual(asked[-1][2], "medium")
        self.d.effort = "high"
        self.d.estimate_call("concepts", [])
        self.assertEqual(asked[-1][2], "high")

    def test_claude_cli_estimates_still_use_its_effort(self):
        d = ClaudeCliDirector("haiku", "low")
        seen = []
        d.stats = lambda m, a, e: seen.append((m, a, e)) or None
        d.estimate_call("concepts", [])
        self.assertEqual(seen[-1], ("haiku", "concepts", "low"))


class CheckingTests(CodexBase):
    def test_a_check_still_running_is_not_not_installed(self):
        running = {"installed": None, "ready": False, "checking": True, "message": "Checking..."}
        with mock.patch.object(cli, "cli_status", return_value=running):
            with self.assertRaises(CliError) as cm:
                self.d.concepts(BRIEF, [], [])
        self.assertEqual(cm.exception.reason, "checking")
        self.assertIn("Try again in a moment", str(cm.exception))
        self.assertNotIn("install", str(cm.exception).lower())
        self.assertEqual(self.fake.calls(), [], "nothing was asked")

    def test_a_slow_check_elsewhere_makes_the_call_say_checking(self):
        self.fake.set("ok", login_delay=3)
        with mock.patch.object(cli, "CHECK_WAIT", 0.2):
            t = threading.Thread(target=lambda: cli.cli_status(str(self.fake.path), refresh=True, spec=cx.CODEX))
            t.start()
            try:
                for _ in range(100):           # wait until that check is under way
                    if cli._CHECKING:
                        break
                    threading.Event().wait(0.02)
                with self.assertRaises(CliError) as cm:
                    self.d.concepts(BRIEF, [], [])
            finally:
                t.join()
        self.assertEqual(cm.exception.reason, "checking")


class StudioFixTests(Base):
    def setUp(self):
        super().setUp()
        cli.forget_status()
        self.codex, self.claude = FakeCodex(), FakeCli()

    def tearDown(self):
        super().tearDown()
        cli.forget_status()
        self.codex.cleanup()
        self.claude.cleanup()

    def use(self, provider="codex_cli", **kw):
        self.studio.settings.update({"director_provider": provider, "codex_cli_path": str(self.codex.path),
                                     "claude_cli_path": str(self.claude.path), "director_cli_model": "haiku", **kw})

    def test_a_check_still_running_pauses_the_build_with_try_again(self):
        s = self.studio
        pid = self.approved_theme()
        self.use()
        running = {"installed": None, "ready": False, "checking": True, "message": "Checking..."}
        with mock.patch.object(cli, "cli_status", return_value=running):
            s.start_build(pid)
            b = self.run_build(pid)["build"]
        self.assertEqual((b["status"], b["pause_reason"]), ("paused", "checking"), b["message"])
        self.assertIn("Try again in a moment", b["message"])
        self.assertIn("Press Resume in a minute", b["message"])
        self.assertNotIn("not installed", b["message"].lower())

    def test_the_video_keeps_its_director_only_with_auto(self):
        s = self.studio
        self.use("codex_cli")
        pid = s.projects.create({"brief": BRIEF})["id"]
        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertIsNone(p["last_error"], p["last_error"])
        self.assertIsNone(p["director_provider"], "a setting that names a provider isn't copied onto the video")
        # The video's own choice stays as it is while the setting names a provider.
        s.set_project_director(pid, "claude_cli")
        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertEqual(p["director_provider"], "claude_cli")
        self.assertEqual(len(self.codex.calls()), 2, "the setting wins for every video")
        # With auto, the first answer is recorded.
        self.use("auto")
        pid2 = s.projects.create({"brief": BRIEF})["id"]
        s.generate_concepts(pid2)
        self.assertEqual(self.idle(pid2)["director_provider"], "claude_cli")

    def test_the_plan_estimate_finds_chatgpts_measured_figures(self):
        s = self.studio
        self.use("codex_cli")
        pid = s.projects.create({"brief": BRIEF})["id"]
        self.assertEqual(s.director_estimate(pid, {"step": "concepts"})["calls"][0]["basis"], "typical")
        s.generate_concepts(pid)
        self.idle(pid)
        line = s.director_estimate(pid, {"step": "concepts"})["calls"][0]
        self.assertEqual(line["basis"], "measured")
        self.assertEqual(line["output_tokens"], 415)


class PictureTests(CodexBase):
    def test_a_damaged_picture_is_a_plain_cli_error(self):
        content = [{"type": "text", "text": "Brief"},
                   {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "abc"}}]
        with self.assertRaises(CliError) as cm:
            CodexCliDirector.prompt(content)
        self.assertEqual(cm.exception.reason, "cli_error")
        self.assertIn("couldn't be read", str(cm.exception))
        content[1]["source"]["data"] = "not base64 at all!!"
        with self.assertRaises(CliError):
            CodexCliDirector.prompt(content)
        self.assertEqual(self.fake.calls(), [])


class FlagTests(CodexBase):
    def test_flags_passed_when_the_cli_has_them(self):
        self.d.concepts(BRIEF, [], [])
        a = self.fake.last()["argv"]
        self.assertIn("--no-subagents", a)
        self.assertIn("--no-read-memories", a)
        self.assertEqual(a[-1], "-")
        self.assertEqual(a[-3:-1], ["--color", "never"])

    def test_no_flags_for_an_older_cli(self):
        self.fake.set("ok", help="old")
        self.d.concepts(BRIEF, [], [])
        a = self.fake.last()["argv"]
        self.assertNotIn("--no-subagents", a)
        self.assertNotIn("--no-read-memories", a)

    def test_status_keeps_the_flags(self):
        st = cx.codex_status(str(self.fake.path), refresh=True)
        self.assertEqual(st["exec_flags"], ["--no-subagents", "--no-read-memories"])


class CommentTests(unittest.TestCase):
    def test_no_date_in_the_comment(self):
        src = inspect.getsource(D.ClaudeDirector._call)
        comments = "\n".join(line for line in src.splitlines() if line.strip().startswith("#"))
        self.assertNotRegex(comments.replace("server-side-fallback-2026-07-01", ""), r"20\d\d-\d\d-\d\d")


if __name__ == "__main__":
    unittest.main()
