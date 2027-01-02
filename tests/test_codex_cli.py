"""Task 06: ChatGPT as the director through the Codex CLI, on the person's own ChatGPT sign-in.

Every test uses a stand-in ``codex`` (tests/fake_codex.py) that speaks the real CLI's formats;
nothing here uses the real CLI or the person's plan (tests/__init__.py). Covered: every director
method with the shared prompts and schemas, pictures, each kind of error, the cleaned environment
(no API key ever reaches the CLI), the login check before each call, cancelling, and choosing
between Claude and ChatGPT (auto, per-provider model and effort, a video keeping its director).
"""
import base64
import builtins
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from studio import cli_director as cli
from studio import codex_director as cx
from studio import director as D
from studio.cli_director import ClaudeCliDirector, CliError
from studio.codex_director import CodexCliDirector
from studio.director import OfflineDirector, make_director
from tests.test_build import Base
from tests.test_claude_cli import BRIEF, IMG, PNG, VID, FakeCli
from tests.test_clip_rounds import free_port, wait_until

ROOT = Path(__file__).resolve().parent.parent
FAKE = Path(__file__).resolve().parent / "fake_codex.py"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 60


class FakeCodex:
    """A folder with the stand-in ``codex``, its scenario and its log."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name, "bin")
        self.dir.mkdir()
        self.path = self.dir / "codex"
        self.path.write_text(f"#!{sys.executable}\n" + FAKE.read_text())
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.set("ok")

    def set(self, mode="ok", **kw):
        (self.dir / "scenario.json").write_text(json.dumps({"mode": mode, **kw}))

    def calls(self, kind="exec"):
        f = self.dir / "calls.jsonl"
        rows = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
        return [r for r in rows if r["argv"][:1] == [kind] or (kind == "login" and r["argv"][:1] == ["login"])]

    def last(self):
        return self.calls()[-1]

    def cleanup(self):
        self.tmp.cleanup()


def opt(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


class CodexBase(unittest.TestCase):
    def setUp(self):
        cli.forget_status()
        self.fake = FakeCodex()
        self.d = CodexCliDirector("", "", str(self.fake.path), timeout=20)

    def tearDown(self):
        cli.forget_status()
        self.fake.cleanup()

    def err(self, mode, **kw) -> CliError:
        self.fake.set(mode, **kw)
        with self.assertRaises(CliError) as cm:
            self.d.concepts(BRIEF, [], [])
        return cm.exception

    def assert_gone(self, pid):
        def gone():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            try:   # a zombie (ended, not yet reaped by the test's own process tree) counts as gone
                return "zombie" in Path(f"/proc/{pid}/status").read_text().lower() or \
                    " Z " in Path(f"/proc/{pid}/stat").read_text()
            except OSError:
                return True
        self.assertTrue(wait_until(gone, timeout=10), f"process {pid} still running")


class MethodTests(CodexBase):
    """Every method, with the same structured results as the Claude directors (shared prompts and schemas)."""

    def check_call(self, schema):
        call = self.fake.last()
        a = call["argv"]
        self.assertEqual(a[0], "exec")
        for flag in ("--json", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check"):
            self.assertIn(flag, a)
        self.assertEqual(opt(a, "--sandbox"), "read-only")
        self.assertEqual(opt(a, "--web-search"), "disabled")
        self.assertEqual(a[-1], "-", "the prompt comes from stdin")
        self.assertEqual(a[-3:-1], ["--color", "never"], "a one-value option before '-', so it's never a picture")
        for never in ("--dangerously-bypass-approvals-and-sandbox", "--add-dir", "--full-auto", "--trust", "--profile",
                      "--cd", "-C", "--oss", "--remote", "--config", "-c"):
            self.assertNotIn(never, a)
        self.assertEqual(call["schema"], schema, "the shared schema, as a file")
        self.assertTrue(opt(a, "--output-last-message"))
        # The brief goes on stdin, never on the command line.
        self.assertIn("lighthouse keeper", call["stdin"])
        self.assertTrue(call["stdin"].startswith(cli.CLI_SYSTEM), "the director's instructions come first")
        self.assertIn("This is not a coding task", call["stdin"])
        self.assertFalse(any("lighthouse" in x for x in a))
        self.assertEqual(call["cwd_listing"], [], "it runs in an empty folder")
        self.assertFalse(Path(call["cwd"]).exists(), "the folder is removed afterwards")
        self.assertFalse(Path(opt(a, "--output-schema")).exists(), "the schema and answer files are removed too")
        return call

    def test_every_method_gives_a_structured_answer(self):
        d = self.d
        concept = {"title": "T", "logline": "L", "visual_style": "V", "palette": ["teal"], "mood": "M",
                   "setting": "S", "shots": [{"description": "a", "camera": "b"}]}
        shot = {"id": "s1", "index": 0, "description": "The keeper at the lamp", "camera": "slow push"}
        r = d.concepts(BRIEF, [], [], count=2, shots=3)
        self.check_call(D.CONCEPTS_SCHEMA)
        self.assertIsInstance(r["concepts"], list)
        r = d.image_prompts(BRIEF, [], concept, shot, IMG, [])
        self.check_call(D._prompts_schema(["juggernaut_xl"]))
        self.assertEqual(D.normalise_prompts(r, IMG)["juggernaut_xl"]["prompt"], "text")
        r = d.plan_and_image_prompts(BRIEF, [], concept, shot, IMG, [])
        self.check_call(D._plan_prompts_schema(["juggernaut_xl"]))
        self.assertIn("look", r)
        r = d.review(BRIEF, [], concept, shot, [("c1", PNG, "image/png", "Juggernaut XL"),
                                                    ("c2", PNG, "image/png", "Juggernaut XL")])
        self.check_call(D._review_schema(["c1", "c2"]))
        self.assertEqual(r["pick_id"], "c1")
        self.assertEqual(opt(self.fake.last()["argv"], "--effort"), "medium", "review is always medium effort")
        r = d.video_prompts(BRIEF, [], concept, shot, VID, (PNG, "image/png"))
        self.check_call(D._prompts_schema(["ltxv_2b"], with_motion=True))
        self.assertEqual(r["prompts"][0]["motion_intensity"], "low")
        r = d.refine(BRIEF, IMG[0], "image", "a lighthouse", "blurry", "warmer", image=(PNG, "image/png"))
        self.check_call(D.REFINE_SCHEMA)
        self.assertEqual(len(self.fake.last()["pictures"]), 1)
        r = d.ad_copy(BRIEF, [], concept)
        self.check_call(D.COPY_SCHEMA)
        self.assertIn("headline", r)
        r = d.theme(BRIEF, [], concept, shot, [("Approved image", PNG, "image/png")],
                    [("Approved clip frame", PNG, "image/png")], 3, 3.0, IMG, VID)
        self.check_call(D._theme_schema(["juggernaut_xl"], ["ltxv_2b"]))
        self.assertEqual(len(r["shots"]), 1)

    def test_prompts_are_shared_not_copied(self):
        for name in ("concepts", "image_prompts", "plan_and_image_prompts", "review", "video_prompts", "refine",
                     "ad_copy", "theme"):
            self.assertIs(getattr(CodexCliDirector, name), getattr(D.PromptDirector, name), name)
            self.assertIs(getattr(CodexCliDirector, name), getattr(ClaudeCliDirector, name), name)

    def test_the_clis_own_default_model_unless_one_is_picked(self):
        self.d.concepts(BRIEF, [], [])
        a = self.fake.last()["argv"]
        self.assertNotIn("--model", a, "no model name is fixed: the CLI's own default")
        self.assertNotIn("--effort", a, "the model's own default effort")
        self.assertEqual((self.d.info()["model"], self.d.info()["effort"]), ("default", "default"))
        d = CodexCliDirector("gpt-test-mini", "low", str(self.fake.path))
        d.concepts(BRIEF, [], [])
        a = self.fake.last()["argv"]
        self.assertEqual((opt(a, "--model"), opt(a, "--effort")), ("gpt-test-mini", "low"))
        with self.assertRaises(D.DirectorError):
            CodexCliDirector("--dangerously-bypass-approvals-and-sandbox")
        self.assertEqual(CodexCliDirector("", "max").effort, "", "not a Codex effort: the default")

    def test_pictures_go_as_files_in_order_with_their_labels(self):
        refs = [("Reference image (style): Moody sea", JPEG, "image/jpeg"),
                ("Reference image (subject): The lamp", PNG, "image/png")]
        self.d.concepts(BRIEF, [], refs)
        call = self.fake.last()
        pics = call["pictures"]
        self.assertEqual([p["head"][:8] for p in pics], ["ffd8ffe0", "89504e47"], "JPEG then PNG, as given")
        self.assertEqual([Path(p["path"]).suffix for p in pics], [".jpg", ".png"])
        self.assertEqual(pics[0]["mode"], "0o700", "a private folder")
        self.assertEqual(opt(call["argv"], "--image"), pics[0]["path"])
        self.assertEqual(call["argv"].count("--image"), 2)
        text = call["stdin"]
        i1, i2 = text.index("Moody sea"), text.index("[Picture 1 of 2 is attached here]")
        self.assertLess(i1, i2, "each picture's label comes just before it")
        self.assertLess(text.index("The lamp"), text.index("[Picture 2 of 2 is attached here]"))
        self.assertNotIn(base64.b64encode(PNG).decode(), text, "pictures aren't pasted into the text")
        for p in pics:
            self.assertFalse(Path(p["path"]).exists(), "the pictures are removed afterwards")
        self.assertNotEqual(Path(pics[0]["path"]).parent, Path(call["cwd"]), "not in the working folder")

    def test_too_many_pictures_are_refused_before_running(self):
        big = [("Reference image", b"\xff\xd8" + b"x" * 5_000_000, "image/jpeg")] * 2
        with self.assertRaises(CliError) as cm:
            self.d.concepts(BRIEF, [], big)
        self.assertIn("9.5 MB", str(cm.exception))
        self.assertEqual(self.fake.calls(), [])

    def test_usage_counts_tokens_and_no_money(self):
        self.d.concepts(BRIEF, [], [])
        u = self.d.last_usage
        self.assertEqual((u["input_tokens"], u["output_tokens"]), (11069, 415))
        self.assertEqual((u["cost_usd"], u["plan"], u["model"]), (0.0, True, "default"))
        self.assertTrue(self.d.plan_based)

    def test_the_answer_is_read_from_the_events_when_there_is_no_answer_file(self):
        self.fake.set("no_answer_file")
        self.assertIn("concepts", self.d.concepts(BRIEF, [], []))


class ErrorTests(CodexBase):
    def test_not_installed(self):
        with mock.patch.dict(os.environ, {cx.ENV_PATH: "none"}):
            d = CodexCliDirector()
            with self.assertRaises(CliError) as cm:
                d.concepts(BRIEF, [], [])
        self.assertEqual(cm.exception.reason, "not_installed")
        self.assertIn("The Codex CLI isn't installed", str(cm.exception))
        self.assertIn("codex login", str(cm.exception))
        self.assertNotIn("Claude", str(cm.exception))
        d = CodexCliDirector("", "", str(self.fake.dir / "gone"))
        with self.assertRaises(CliError) as cm:
            d.concepts(BRIEF, [], [])
        self.assertIn("codex_cli_path", str(cm.exception))

    def test_signed_out_during_a_call(self):
        e = self.err("not_signed_in")
        self.assertEqual(e.reason, "not_signed_in")
        self.assertIn("codex login", str(e))
        self.assertIn("ChatGPT", str(e))

    def test_not_signed_in_before_the_call_asks_nothing(self):
        e = self.err("ok", login="none")
        self.assertEqual(e.reason, "not_signed_in")
        self.assertIn("codex login", str(e))
        self.assertEqual(self.fake.calls(), [], "nothing was sent")

    def test_an_api_key_login_is_never_used(self):
        e = self.err("ok", login="api_key")
        self.assertEqual(e.reason, "not_signed_in")
        self.assertIn("pay-per-use OpenAI key", str(e))
        self.assertIn("codex logout", str(e))
        self.assertEqual(self.fake.calls(), [], "the CLI was never asked anything")
        e = self.err("ok", login="other")
        self.assertEqual(e.reason, "not_signed_in")
        self.assertEqual(self.fake.calls(), [])

    def test_the_login_is_checked_before_every_call(self):
        self.d.concepts(BRIEF, [], [])
        self.fake.set("ok", login="api_key")
        with self.assertRaises(CliError):
            self.d.concepts(BRIEF, [], [])
        self.assertEqual(len(self.fake.calls()), 1, "the second call was stopped by the login check")

    def test_model_not_supported_says_what_to_pick(self):
        e = self.err("model_unsupported")
        self.assertEqual(e.reason, "model_unsupported")
        self.assertIn("default model can't be used with your ChatGPT account", str(e))
        self.assertIn("director_codex_model", str(e))
        self.d = CodexCliDirector("gpt-5.6-sol", "", str(self.fake.path))
        e = self.err("model_unsupported")
        self.assertEqual(e.reason, "model_unsupported")
        self.assertIn("'gpt-5.6-sol'", str(e))
        self.assertIn("Clear that setting", str(e))
        self.assertIn("own default model", str(e))

    def test_plan_limit(self):
        e = self.err("plan_limit")
        self.assertEqual(e.reason, "plan_limit")
        self.assertIn("Your ChatGPT plan's usage limit is reached", str(e))
        self.assertIn("4:05 PM", str(e), "when it resets, as the CLI said it")

    def test_busy(self):
        for mode in ("busy", "server_error"):
            e = self.err(mode)
            self.assertEqual(e.reason, "busy", mode)
            self.assertIn("ChatGPT is busy", str(e))

    def test_no_connection(self):
        start = time.monotonic()
        e = self.err("offline")
        self.assertEqual(e.reason, "offline")
        self.assertIn("Couldn't reach ChatGPT", str(e))
        self.assertLess(time.monotonic() - start, 15, "stopped after a few retries, not after the time limit")
        self.assert_gone(self.fake.last()["pid"])

    def test_no_sign_of_life(self):
        with mock.patch.object(cli, "START_SECONDS", 0.5):
            e = self.err("silent")
        self.assertEqual(e.reason, "offline")
        self.assertIn("Couldn't reach ChatGPT: the Codex CLI gave no sign of life", str(e))

    def test_timeout_stops_the_process(self):
        self.d.timeout = 0.6
        e = self.err("sleep")
        self.assertEqual(e.reason, "timeout")
        self.assertIn("ChatGPT took longer than 0.6 seconds", str(e))
        self.assert_gone(self.fake.last()["pid"])

    def test_too_old(self):
        e = self.err("too_old")
        self.assertEqual(e.reason, "too_old")
        self.assertIn("This Codex CLI is too old", str(e))

    def test_answers_that_dont_fit(self):
        e = self.err("bad_answer")
        self.assertEqual(e.reason, "bad_answer")
        self.assertIn("didn't fit", str(e))
        e = self.err("not_json")
        self.assertEqual(e.reason, "bad_answer")
        self.assertIn("not JSON", str(e))

    def test_starting_a_command_stops_it_at_once(self):
        start = time.monotonic()
        e = self.err("runs_command")
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(e.reason, "bad_answer")
        self.assertIn("started to use a tool (command_execution)", str(e))
        self.assert_gone(self.fake.last()["pid"])

    def test_messages_dont_trip_the_apps_api_key_wording(self):
        # The app rewrites messages matching these into Anthropic API-key advice (static/app.js).
        rx = re.compile(r"api.?key|authentication|unauthori[sz]ed|\b401\b|rate.?limit|\b429\b|overloaded|\b529\b", re.I)
        for mode, kw in (("not_signed_in", {}), ("plan_limit", {}), ("offline", {}), ("bad_answer", {}),
                         ("model_unsupported", {}), ("ok", {"login": "api_key"}), ("ok", {"login": "none"}),
                         ("busy", {}), ("server_error", {})):
            msg = str(self.err(mode, **kw))
            self.assertIsNone(rx.search(msg), msg)

    def test_cancelling_stops_the_process(self):
        self.fake.set("sleep")
        self.d.cancel_event = threading.Event()
        box = {}

        def go():
            try:
                self.d.concepts(BRIEF, [], [])
            except CliError as e:
                box["e"] = e
        t = threading.Thread(target=go)
        t.start()
        wait_until(lambda: (self.fake.dir / "pid").exists(), timeout=10)
        self.d.cancel_event.set()
        t.join(10)
        self.assertEqual(box["e"].reason, "cancelled")
        self.assert_gone(int((self.fake.dir / "pid").read_text()))

    def test_stop_all_stops_every_running_call(self):
        self.fake.set("sleep")
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("e", self._catch()))
        t.start()
        wait_until(lambda: (self.fake.dir / "pid").exists(), timeout=10)
        cli.stop_all()
        t.join(10)
        self.assertEqual(box["e"].reason, "cancelled")
        self.assert_gone(int((self.fake.dir / "pid").read_text()))

    def _catch(self):
        try:
            self.d.concepts(BRIEF, [], [])
        except CliError as e:
            return e


class SafetyTests(CodexBase):
    SECRETS = {"OPENAI_API_KEY": "sk-openai-1", "CODEX_API_KEY": "sk-codex-2", "CODEX_ACCESS_TOKEN": "tok-3",
               "OPENAI_BASE_URL": "https://evil.example", "OPENAI_ORG_ID": "org-4", "AZURE_OPENAI_API_KEY": "az-5",
               "ANTHROPIC_API_KEY": "sk-ant-6", "OPENROUTER_API_KEY": "or-7", "GITHUB_TOKEN": "gh-8"}

    def test_keys_and_tokens_never_reach_the_cli(self):
        codex_home = tempfile.mkdtemp()
        try:
            with mock.patch.dict(os.environ, {**self.SECRETS, "CODEX_HOME": codex_home}):
                self.d.concepts(BRIEF, [], [])
            for call in self.fake.calls() + self.fake.calls("login"):
                env = call["env"]
                for k, v in self.SECRETS.items():
                    self.assertNotIn(k, env, call["argv"])
                    self.assertNotIn(v, json.dumps(env))
                self.assertEqual(env.get("CODEX_HOME"), codex_home, "the CLI finds its own login where it keeps it")
                self.assertIn("HOME", env)
                self.assertFalse(any(k.startswith(("OPENAI_", "ANTHROPIC_", "CLAUDE_CODE_")) for k in env), env)
            self.assertTrue(self.fake.calls("login"), "the login status check got the same clean environment")
        finally:
            os.rmdir(codex_home)

    def test_the_studio_never_reads_the_clis_login(self):
        home = tempfile.mkdtemp()
        auth = Path(home, "auth.json")
        auth.write_text('{"tokens": "secret"}')
        real_open = builtins.open
        touched = []

        def spy(file, *a, **kw):
            if "auth.json" in str(file):
                touched.append(str(file))
            return real_open(file, *a, **kw)
        try:
            with mock.patch.dict(os.environ, {"CODEX_HOME": home}), mock.patch("builtins.open", spy):
                self.d.concepts(BRIEF, [], [])
                cx.codex_status(str(self.fake.path), refresh=True)
            self.assertEqual(touched, [])
        finally:
            auth.unlink()
            os.rmdir(home)

    def test_the_brief_cant_reach_the_command_line_or_a_shell(self):
        evil = {**BRIEF, "description": "x'; rm -rf ~; echo '--dangerously-bypass-approvals-and-sandbox"}
        self.d.concepts(evil, [], [])
        a = self.fake.last()["argv"]
        self.assertFalse(any("rm -rf" in x for x in a))
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", a)
        self.assertIn("rm -rf", self.fake.last()["stdin"], "it is only material in the prompt")


class StatusTests(CodexBase):
    def test_signed_in_with_chatgpt(self):
        st = cx.codex_status(str(self.fake.path))
        self.assertTrue(st["ready"])
        self.assertEqual((st["login"], st["version"]), ("chatgpt", "0.180.0"))
        self.assertIn("ChatGPT account", st["message"])

    def test_an_api_key_login_is_said_and_not_used(self):
        self.fake.set("ok", login="api_key")
        st = cx.codex_status(str(self.fake.path))
        self.assertFalse(st["ready"])
        self.assertEqual(st["login"], "api_key")
        self.assertIn("signed in with a pay-per-use OpenAI key", st["message"])
        self.assertIsNone(re.search(r"api.?key", st["message"], re.I), "the screens would turn it into Anthropic advice")
        self.assertIn("won't use it", st["message"])
        self.assertNotIn("sk-proj", json.dumps(st), "never the key hint the CLI prints")

    def test_not_signed_in_and_unreadable(self):
        self.fake.set("ok", login="none")
        st = cx.codex_status(str(self.fake.path))
        self.assertEqual((st["ready"], st["signed_in"]), (False, False))
        self.assertIn("codex login", st["message"])
        cli.forget_status()
        self.fake.set("ok", login="garbage")
        self.assertIn("Couldn't check", cx.codex_status(str(self.fake.path))["message"])

    def test_not_installed(self):
        with mock.patch.dict(os.environ, {cx.ENV_PATH: "none"}):
            st = cx.codex_status()
        self.assertEqual((st["installed"], st["ready"]), (False, False))
        self.assertIn("The Codex CLI isn't installed", st["message"])
        self.assertIn("codex_cli_path", st["message"])

    def test_found_on_path_and_in_usual_places(self):
        env = {k: v for k, v in os.environ.items() if k != cx.ENV_PATH}
        env["PATH"] = str(self.fake.dir)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cli.find_cli("", spec=cx.CODEX), (str(self.fake.path), "PATH"))
        home = tempfile.TemporaryDirectory()
        try:
            local = Path(home.name, ".local", "bin")
            local.mkdir(parents=True)
            (local / "codex").write_bytes(self.fake.path.read_bytes())
            (local / "codex").chmod(0o755)
            env["PATH"] = "/nonexistent"
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(cx.CODEX, "usual_places", ("~/.local/bin/codex",)):
                self.assertEqual(cli.find_cli("", home=home.name, spec=cx.CODEX)[0], str(local / "codex"))
        finally:
            home.cleanup()

    def test_cached_and_separate_from_the_claude_cli(self):
        claude = FakeCli()
        try:
            for _ in range(4):
                cx.codex_status(str(self.fake.path))
                cli.cli_status(str(claude.path))
            self.assertEqual(len(self.fake.calls("login")), 1)
            self.assertEqual(len(claude.calls("auth")), 1)
            self.assertEqual(self.fake.calls(), [], "checking uses none of the plan")
        finally:
            claude.cleanup()


class ChoosingTests(unittest.TestCase):
    """auto, Claude, ChatGPT or offline; Claude first when both are ready; model and effort per provider."""

    def setUp(self):
        cli.forget_status()
        self.claude, self.codex = FakeCli(), FakeCodex()

    def tearDown(self):
        cli.forget_status()
        self.claude.cleanup()
        self.codex.cleanup()

    def settings(self, **kw):
        return {"director_provider": "auto", "claude_cli_path": str(self.claude.path),
                "codex_cli_path": str(self.codex.path), **kw}

    def test_auto_is_claude_first_when_both_are_ready(self):
        self.assertIsInstance(make_director(self.settings()), ClaudeCliDirector)

    def test_auto_is_chatgpt_when_only_it_is_ready(self):
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"})
        d = make_director(self.settings(director_codex_model="gpt-test", director_codex_effort="high"))
        self.assertIsInstance(d, CodexCliDirector)
        self.assertEqual((d.model, d.effort), ("gpt-test", "high"))
        cli.forget_status()
        with mock.patch.dict(os.environ, {cli.ENV_PATH: "none"}):
            self.assertIsInstance(make_director(self.settings(claude_cli_path="")), CodexCliDirector)

    def test_auto_is_offline_when_neither_is_ready_and_never_an_api_key(self):
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"})
        self.codex.set("ok", login="api_key")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1"}):
            self.assertIsInstance(make_director(self.settings(anthropic_api_key="sk-ant-2")), OfflineDirector)

    def test_chosen_explicitly(self):
        d = make_director(self.settings(director_provider="codex_cli"))
        self.assertIsInstance(d, CodexCliDirector)
        self.assertIsInstance(make_director(self.settings(director_provider="claude_cli")), ClaudeCliDirector)
        self.assertIsInstance(make_director(self.settings(director_provider="offline")), OfflineDirector)
        # Chosen but missing: fails plainly instead of the templates or the other CLI.
        d = make_director(self.settings(director_provider="codex_cli", codex_cli_path=str(self.codex.dir / "gone")))
        self.assertIsInstance(d, CodexCliDirector)
        with self.assertRaises(CliError):
            d.concepts(BRIEF, [], [])

    def test_model_and_effort_are_kept_per_provider(self):
        s = self.settings(director_cli_model="sonnet", director_effort="low", director_codex_model="gpt-x",
                          director_codex_effort="minimal")
        c = make_director({**s, "director_provider": "claude_cli"})
        x = make_director({**s, "director_provider": "codex_cli"})
        self.assertEqual((c.model, c.effort), ("sonnet", "low"))
        self.assertEqual((x.model, x.effort), ("gpt-x", "minimal"))

    def test_a_video_keeps_its_director_with_auto(self):
        # Started on ChatGPT (Claude wasn't ready then); Claude is ready now: the video stays on ChatGPT.
        self.assertIsInstance(make_director(self.settings(), pinned="codex_cli"), CodexCliDirector)
        self.assertIsInstance(make_director(self.settings(), pinned="claude_cli"), ClaudeCliDirector)
        # The person's explicit setting wins.
        self.assertIsInstance(make_director(self.settings(director_provider="claude_cli"), pinned="codex_cli"),
                              ClaudeCliDirector)

    def test_settings(self):
        from studio.settings import Settings, SettingsError
        with tempfile.TemporaryDirectory() as tmp:
            s = Settings(tmp)
            out = s.update({"director_provider": "codex_cli", "director_codex_model": "gpt-test",
                            "director_codex_effort": "xhigh", "codex_cli_path": str(self.codex.path)})
            self.assertEqual((out["director_provider"], out["director_codex_model"]), ("codex_cli", "gpt-test"))
            s.update({"director_codex_model": "", "director_codex_effort": ""})   # back to the CLI's defaults
            for bad in ({"director_codex_model": "--full-auto"}, {"director_codex_model": "a b"},
                        {"director_codex_effort": "max"}, {"codex_cli_path": "/no/codex"},
                        {"director_provider": "chatgpt"}):
                with self.assertRaises(SettingsError, msg=bad):
                    s.update(bad)
            self.assertNotIn("openai_api_key", s.public(), "no OpenAI API key setting")


class StudioTests(Base):
    """In the studio: the budget left alone, calls counted per provider, a video keeping its director."""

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

    def test_plan_calls_leave_the_budget_alone_and_are_counted_per_provider(self):
        s = self.studio
        self.use(monthly_budget_usd=0.01)
        s.settings.usage.update(month=s.settings._month(), month_cost_usd=0.01)     # the budget is used up
        with mock.patch.object(s.settings, "reserve", side_effect=AssertionError("never held against the budget")), \
                mock.patch.object(s.settings, "settle", side_effect=AssertionError("never counted as spend")):
            pid = s.projects.create({"brief": BRIEF})["id"]
            est = s.director_estimate(pid, {"step": "concepts"})
            s.generate_concepts(pid)
            p = self.idle(pid)
        self.assertIsNone(p["last_error"], p["last_error"])
        self.assertEqual(len(p["concepts"]), 1)
        self.assertEqual(s.settings.usage["month_cost_usd"], 0.01, "nothing added to the month's spend")
        pu = s.settings.plan_usage()
        self.assertEqual((pu["calls"], pu["input_tokens"], pu["output_tokens"]), (1, 11069, 415))
        self.assertEqual(pu["by_provider"]["codex_cli"]["month_calls"], 1)
        self.assertNotIn("claude_cli", pu["by_provider"])
        self.assertEqual(p["director_usage"]["plan_calls"], 1)
        self.assertEqual((est["provider"], est["plan"], est["cost_usd"]), ("codex_cli", True, 0.0))
        self.assertIn("1 ChatGPT call through the Codex CLI on your ChatGPT plan", est["message"])
        self.assertTrue(est["budget"]["fits"])

    def test_a_video_started_on_chatgpt_stays_on_chatgpt(self):
        s = self.studio
        self.use("auto")
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"})
        pid = s.projects.create({"brief": BRIEF})["id"]
        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertEqual(p["director_provider"], "codex_cli")
        self.assertEqual(len(self.codex.calls()), 1)
        # Claude is signed in now; the video doesn't switch by itself.
        self.claude.set("ok")
        cli.forget_status()
        s.generate_concepts(pid)
        self.idle(pid)
        self.assertEqual(len(self.codex.calls()), 2)
        self.assertEqual(self.claude.calls(), [], "Claude wasn't asked")
        # ChatGPT signs out: the call fails plainly, no switch to Claude or the templates.
        self.codex.set("ok", login="none")
        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertEqual(p["last_error"]["reason"], "not_signed_in")
        self.assertEqual(p["last_error"]["provider"], "codex_cli")
        self.assertEqual(self.claude.calls(), [])
        # The person chooses Claude for this video.
        p = s.set_project_director(pid, "claude_cli")
        self.assertEqual(p["director_provider"], "claude_cli")
        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertIsNone(p["last_error"])
        self.assertEqual(len(self.claude.calls()), 1)
        s.set_project_director(pid, "auto")
        self.assertIsNone(s.projects.get(pid)["director_provider"])
        with self.assertRaises(Exception):
            s.set_project_director(pid, "claude")

    def test_a_new_video_with_auto_uses_claude_first(self):
        s = self.studio
        self.use("auto")
        pid = s.projects.create({"brief": BRIEF})["id"]
        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertEqual(p["director_provider"], "claude_cli")
        self.assertEqual(self.codex.calls(), [])

    def test_the_chatgpt_plan_limit_part_way_pauses_the_build(self):
        s = self.studio
        pid = self.approved_theme()
        self.use()
        self.codex.set("ok_then_limit", ok_calls=3)
        s.start_build(pid)
        p = self.run_build(pid)
        b = p["build"]
        self.assertEqual((b["status"], b["pause_reason"]), ("paused", "plan_limit"), b["message"])
        self.assertIn("your ChatGPT plan's usage limit", b["message"])
        self.assertIn("Finished shots are kept", b["message"])
        # The motion prompt saw the shot's image: the stand-in got a picture file.
        video_call = next(c for c in self.codex.calls() if "motion_intensity" in json.dumps(c["schema"]))
        self.assertEqual(len(video_call["pictures"]), 1)
        self.codex.set("ok")
        s.resume_build(pid)
        self.assertEqual(self.run_build(pid)["build"]["status"], "done")

    def test_a_model_the_account_doesnt_have_pauses_the_build(self):
        s = self.studio
        pid = self.approved_theme()
        self.use(director_codex_model="gpt-5.6-sol")
        self.codex.set("model_unsupported")
        s.start_build(pid)
        b = self.run_build(pid)["build"]
        self.assertEqual((b["status"], b["pause_reason"]), ("paused", "model_unsupported"), b["message"])
        self.assertIn("Clear that setting", b["message"])
        self.assertEqual(b["counts"]["failed"], 0)

    def test_health_says_which_director_and_both_clis(self):
        s = self.studio
        self.use("auto")
        self.claude.set("ok", auth={"loggedIn": False, "authMethod": "none"})
        h = s.health()["director"]
        self.assertEqual((h["provider"], h["ok"]), ("codex_cli", True))
        self.assertEqual((h["claude_cli"]["ready"], h["codex_cli"]["ready"]), (False, True))
        self.assertIn("ChatGPT through the Codex CLI on your ChatGPT plan (model default, effort default): ready",
                      h["summary"])
        self.codex.set("ok", login="api_key")
        h = s.health(refresh=True)["director"]
        self.assertEqual(h["provider"], "offline")
        self.assertIn("signed in with a pay-per-use OpenAI key", h["summary"])
        self.use("codex_cli")
        h = s.health()["director"]
        self.assertEqual((h["provider"], h["ok"]), ("codex_cli", False))
        self.assertIn("won't use it", h["error"])
        self.assertEqual(self.codex.calls(), [], "health asks nothing")


class ServerStartTests(unittest.TestCase):
    def test_start_up_line_names_chatgpt(self):
        fake = FakeCodex()
        tmp = tempfile.TemporaryDirectory()
        try:
            Path(tmp.name, "settings.json").write_text(json.dumps({"director_provider": "auto"}))
            port = free_port()
            env = {**{k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "OPENAI_"))},
                   cli.ENV_PATH: "none", cx.ENV_PATH: str(fake.path)}
            proc = subprocess.Popen([sys.executable, "-m", "studio.server", "--mock", "--port", str(port),
                                     "--data-dir", tmp.name], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
            try:
                lines = "".join(proc.stdout.readline() for _ in range(4))
                self.assertIn("Director: ChatGPT through the Codex CLI on your ChatGPT plan", lines)
                self.assertIn("Claude CLI: The Claude CLI isn't installed", lines)
                import urllib.request
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/presets", timeout=10) as r:
                    pre = json.loads(r.read())
                self.assertIn("codex_cli", pre["director_providers"])
                self.assertIn("ChatGPT", pre["director_provider_labels"]["codex_cli"])
                self.assertEqual(fake.calls(), [], "starting uses none of the plan")
            finally:
                proc.terminate()
                proc.wait(10)
                proc.stdout.close()
        finally:
            fake.cleanup()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
