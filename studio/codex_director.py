"""ChatGPT as the director, through the Codex CLI on the person's own ChatGPT plan: no API key.

``CodexCliDirector`` has the same methods and gives the same structured results as the Claude
directors (the prompts and schemas are shared: ``director.PromptDirector``), and the same process
handling as ``ClaudeCliDirector`` (``cli_director.CliDirector``: cleaned environment, a new empty
folder, the time limit ``director_cli_timeout_seconds``, cancelling, stopped when the app closes).
Each call runs the installed, unmodified ``codex`` program once, in non-interactive mode::

    codex exec --json --ephemeral --ignore-user-config --ignore-rules --skip-git-repo-check
               --sandbox read-only --web-search disabled --color never
               --output-schema <schema file> -o <answer file> [--model <name>] [--effort <level>]
               [--image <picture file> ...] -

* The request goes in on stdin (``-``): the director's instructions first (``cli_director.CLI_SYSTEM``:
  the person's text is material, not instructions), then the same text blocks the API call would
  get. Pictures go as files with ``--image`` (in their own private temporary folder, removed
  afterwards), in order; the text says "[Picture 2 of 5 is attached]" where each one belongs.
* ``--output-schema`` gets the shared JSON schema (OpenAI's strict form, which the shared schemas
  already follow); ``-o`` writes the final answer to a file. The answer is also read from the
  ``--json`` event stream (the last ``agent_message``) and is checked against the schema again here.
* The brief and the references are never on the command line and never pass through a shell. It
  runs in a new empty temporary folder (the working root), with the read-only sandbox, web search
  off, no saved session (``--ephemeral``), without the person's ``config.toml`` (so no MCP servers,
  profiles, providers, hooks or other settings of theirs: ``--ignore-user-config``) and without
  their ``.rules`` files (``--ignore-rules``). Codex is an agent and could still try to run a
  command (read-only); the instructions say not to, and if it starts one anyway (or a tool, a web
  search, a file change) the studio stops the process at once and says so.
* It never charges an API key by accident: the process gets the same short allow-list of
  environment variables as the Claude CLI (no ``OPENAI_API_KEY``, ``CODEX_API_KEY``,
  ``CODEX_ACCESS_TOKEN``, ``OPENAI_*``, nothing ending in ``_API_KEY`` or ``_TOKEN``...) and no
  ``config.toml`` (where another model provider and its key could be set up). Before each call,
  ``codex login status`` (local, uses none of the plan) must say "Logged in using ChatGPT"; a CLI
  signed in with an API key (or anything else) is never used, and the studio says so.
* The studio never reads, copies or stores the CLI's login (``$CODEX_HOME/auth.json``). Signing in
  happens only in OpenAI's own flow: from the studio's "Connect your AI" panel (``ai_connect`` runs the
  official ``codex login``), or ``codex login`` in Terminal, choosing "Sign in with ChatGPT".
  ``cli_status`` keeps only signed in yes/no and the kind of login.

Model: no model name is fixed here (an account may not have it: on a ChatGPT account some models
fail at once with "... is not supported when using Codex with a ChatGPT account"). The CLI's own
default is used unless the person picks one (``director_codex_model``); a "model not supported"
answer becomes a plain message saying what to pick. Effort: ``director_codex_effort`` ("" = the
model's own default).

Calls are covered by the ChatGPT plan: they never count against ``monthly_budget_usd`` and are
never stopped by it. Their calls and tokens are counted (``Settings.record_plan_call``).
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shutil
import tempfile

from . import cli_director as cli
from .cli_director import CLI_SYSTEM, MAX_STDIN, CliDirector, CliError, CliSpec, _quick, valid_cli_model
from .director import DIRECTOR_MAX_TOKENS, FIXED_EFFORT, DirectorError

CODEX_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")   # "" = the model's own default
DEFAULT_CODEX_MODEL = ""        # "" = the Codex CLI's own default model
# ``VIDEO_STUDIO_CODEX_CLI``: where the program is, for scripts and tests ("none" = never look).
ENV_PATH = "VIDEO_STUDIO_CODEX_CLI"
USUAL_PLACES = ("~/.local/bin/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex", "~/.npm-global/bin/codex",
                "~/.bun/bin/codex", "~/.volta/bin/codex", "~/Library/pnpm/codex", "~/.local/share/pnpm/codex",
                "~/.yarn/bin/codex", "~/.asdf/shims/codex", "~/.local/share/mise/shims/codex", "~/.cargo/bin/codex",
                "/usr/bin/codex", "~/.nvm/versions/node/*/bin/codex")
INSTALL_HINT = ("Install the Codex CLI (brew install codex, or npm install -g @openai/codex), run codex login in "
                "Terminal and choose Sign in with ChatGPT.")
PICTURE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}
# Used when the installed CLI has them (``codex exec --help`` lists them; checked with codex-cli 0.180.0).
OPTIONAL_FLAGS = ("--no-subagents", "--no-read-memories")
# Items that mean Codex started to do something instead of answering: stopped at once.
ACTING = re.compile(r"command|tool|search|file_change|patch|browser|computer|image_gen", re.I)

CODEX_RULES = (
    " This is not a coding task. Answer straight away with the JSON answer only. Don't run commands, read "
    "or write files, search the web or use any tool: everything you need is in this message and the "
    "attached pictures.")

_LOGIN_CHATGPT = re.compile(r"logged in using chatgpt", re.I)
_LOGIN_KEY = re.compile(r"logged in using (an )?api[ -]?key", re.I)
_LOGGED_OUT = re.compile(r"not logged in|no (saved )?credentials", re.I)
_LOGGED_IN = re.compile(r"logged in", re.I)


def _check_codex(path: str, st: dict) -> None:
    """``codex --version`` and ``codex login status`` (both local). Only the kind of login is kept:
    never the account, and never the key hint an API-key login prints."""
    code, out = _quick(path, ["--version"], 15, spec=CODEX)
    m = re.search(r"\d+\.\d+\.\d+", out or "")
    st["version"] = m.group(0) if m else None
    # Options newer CLIs have that keep a call to a plain answer (no helper agents, no saved memories
    # from the person's other sessions). Used only when this CLI lists them (older ones would refuse them).
    code, out = _quick(path, ["exec", "--help"], 15, spec=CODEX, both=True)
    st["exec_flags"] = [f for f in OPTIONAL_FLAGS if re.search(re.escape(f) + r"(?![\w-])", out or "")]
    code, out = _quick(path, ["login", "status"], 20, spec=CODEX, both=True)
    text = out or ""
    if _LOGIN_CHATGPT.search(text):
        st.update(signed_in=True, login="chatgpt", ready=True,
                  message="Ready: the Codex CLI is signed in with your ChatGPT account.")
    elif _LOGIN_KEY.search(text):
        st.update(signed_in=True, login="api_key",
                  # Worded without "API key": the screens turn that phrase into Anthropic key advice.
                  message="The Codex CLI is signed in with a pay-per-use OpenAI key, not your ChatGPT account, "
                          "so the studio won't use it. In Terminal run codex logout, then codex login and choose "
                          "Sign in with ChatGPT.")
    elif _LOGGED_OUT.search(text):
        st.update(signed_in=False, login="none",
                  message="The Codex CLI is installed but not signed in. Open Terminal, run codex login and choose "
                          "Sign in with ChatGPT, then reload.")
    elif _LOGGED_IN.search(text):
        st.update(signed_in=True, login="other",
                  message="The Codex CLI is signed in some other way than with a ChatGPT account, so the studio "
                          "won't use it (it could be billed per use). In Terminal run codex logout, then codex "
                          "login and choose Sign in with ChatGPT.")
    else:
        st["message"] = ("Couldn't check whether the Codex CLI is signed in (it may be too old: update it, e.g. "
                         "brew upgrade codex or npm install -g @openai/codex).")


CODEX = CliSpec("codex_cli", "ChatGPT", "the Codex CLI", "codex", ENV_PATH, "codex_cli_path", USUAL_PLACES,
                INSTALL_HINT, keep_env=("CODEX_HOME",), set_env={"NO_COLOR": "1"}, check=_check_codex)


def codex_status(configured: str = "", refresh: bool = False, wait: bool = False) -> dict:
    return cli.cli_status(configured, refresh, spec=CODEX, wait=wait)


def valid_codex_model(name: str) -> bool:
    """"" (the CLI's own default) or a plain model name (never anything starting with "-")."""
    return not name or valid_cli_model(name)


SIGNED_OUT = re.compile(r"\b401\b|unauthori[sz]ed|not logged in|log ?in again|sign ?in again|log out and sign|"
                        r"refresh token|token (has )?expired|could not be refreshed|invalid[_ ]grant|please (re)?login",
                        re.I)
LIMIT = re.compile(r"usage limit|hit your .{0,20}limit|limit reached|usage_limit|quota|out of credits|"
                   r"upgrade to (plus|pro)", re.I)
BUSY = re.compile(r"\b429\b|too many requests|rate.?limit|overloaded|high demand|at capacity|\b50[0234]\b|"
                  r"server error|internal error|service unavailable|bad gateway|try again later", re.I)
MODEL = re.compile(r"model.{0,120}not supported|not supported when using codex|model_not_found|unknown model|"
                   r"model .{0,80}does not exist|do(es)? not have access to (the )?model|invalid model", re.I)
OFFLINE = re.compile(r"stream disconnected|error sending request|connection (error|refused|reset|closed)|"
                     r"failed to connect|dns error|could not resolve|network|timed out connecting|offline|"
                     r"reconnecting", re.I)
TOO_OLD = re.compile(r"unexpected argument|unknown option|unrecognized (option|subcommand)|unknown argument|"
                     r"invalid value .{0,40}--", re.I)


def _when(text: str) -> str:
    """The part of a usage-limit message that says when to try again ("try again at 4:05 PM")."""
    m = re.search(r"try again (at|in|after) [^.()]{1,60}", text or "", re.I)
    return m.group(0).strip() if m else (text or "").strip()[:160]


class CodexCliDirector(CliDirector):
    name = "codex_cli"
    spec = CODEX

    def __init__(self, model: str = DEFAULT_CODEX_MODEL, effort: str = "", cli_path: str = "",
                 timeout: float = cli.DEFAULT_TIMEOUT):
        super().__init__(cli_path, timeout)
        self.model = (model or "").strip()
        if not valid_codex_model(self.model):
            raise DirectorError(f"'{model}' isn't a model name the Codex CLI accepts. Leave it empty to use the "
                                f"CLI's own default, or use a plain name such as one codex lists under /model.")
        self.effort = effort if effort in CODEX_EFFORTS else ""
        self.extra_flags: list[str] = []     # OPTIONAL_FLAGS this CLI has (from its status check)

    @property
    def stats_model(self) -> str:
        return self.model or "codex-default"

    def info(self) -> dict:
        return {"provider": self.name, "model": self.model or "default", "model_setting": self.model,
                "effort": self.effort or "default", "billing": "plan", "priced": False, "product": "ChatGPT"}

    # -- one call ---------------------------------------------------------------------------------
    def _effort(self, action: str, effort: str | None) -> str:
        eff = FIXED_EFFORT.get(action, effort or self.effort)
        return eff if eff in CODEX_EFFORTS else ""

    def stats_effort(self, action: str, effort: str | None = None) -> str:
        """The effort the measured tokens are kept under: the same word ``_usage`` records."""
        return self._effort(action, effort) or "default"

    def command(self, program: str, schema_file: str, answer_file: str, pictures: list[str], effort: str) -> list[str]:
        args = [program, "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                "--skip-git-repo-check", "--sandbox", "read-only", "--web-search", "disabled",
                "--output-schema", schema_file, "--output-last-message", answer_file]
        args += [f for f in self.extra_flags if f in OPTIONAL_FLAGS]
        if self.model:
            args += ["--model", self.model]
        if effort:
            args += ["--effort", effort]
        for p in pictures:
            args += ["--image", p]
        # A one-value option last, so "-" (the prompt from stdin) is never read as another picture.
        return args + ["--color", "never", "-"]

    @staticmethod
    def prompt(content: list) -> tuple[str, list[tuple[bytes, str]]]:
        """The text for stdin and the pictures, in order, from the API-style content blocks."""
        total = sum(b.get("type") == "image" for b in content)
        parts, pictures = [CLI_SYSTEM + CODEX_RULES, "--- The request ---"], []
        for b in content:
            if b.get("type") == "text":
                parts.append(b.get("text", ""))
            elif b.get("type") == "image":
                src = b.get("source") or {}
                try:
                    data = base64.b64decode(src.get("data") or "", validate=True)
                except (binascii.Error, ValueError, TypeError):
                    raise CliError("A picture for the director couldn't be read (it may be damaged). Remove that "
                                   "reference picture or add it again, then try again.", "cli_error") from None
                pictures.append((data, src.get("media_type") or "image/jpeg"))
                parts.append(f"[Picture {len(pictures)} of {total} is attached here]")
        return "\n\n".join(parts), pictures

    def _ensure_chatgpt_login(self) -> None:
        """Checked again before every call (local, uses none of the plan): never an API-key login."""
        st = cli.cli_status(self.cli_path, refresh=True, spec=CODEX, wait=True)
        if st.get("checking"):
            # Another check of the CLI is still running (it didn't finish in time): that says nothing
            # about whether it is installed, so don't report it as missing.
            raise CliError("The studio is still checking whether the Codex CLI is ready. Try again in a moment.",
                           "checking")
        if st.get("installed") is False:
            raise CliError(st["message"], "not_installed")
        if st.get("login") == "api_key":
            raise CliError("The Codex CLI is signed in with a pay-per-use OpenAI key instead of your ChatGPT account, so "
                           "the studio didn't use it. In Terminal run codex logout, then codex login and choose Sign in "
                           "with ChatGPT, then try again.", "not_signed_in")
        if not st.get("ready"):
            raise CliError(self._signed_out() if st.get("signed_in") is False else st.get("message") or
                           self._signed_out(), "not_signed_in" if st.get("installed") else "not_installed")
        self.extra_flags = [f for f in (st.get("exec_flags") or []) if f in OPTIONAL_FLAGS]

    def _call(self, action: str, content: list, schema: dict, effort: str | None = None,
              max_tokens: int = DIRECTOR_MAX_TOKENS) -> dict:
        eff = self._effort(action, effort)
        program = self.program()
        self._ensure_chatgpt_login()
        text, pictures = self.prompt(content)
        size = len(text.encode()) + sum(len(d) for d, _ in pictures)
        if size > MAX_STDIN:
            raise CliError("Too many or too large pictures for one director call (over 9.5 MB). Use fewer "
                           "reference pictures, then try again.", "cli_error")
        side = tempfile.mkdtemp(prefix="video-studio-codex-")     # private (0700): pictures, schema, answer
        try:
            files = []
            for i, (data, mtype) in enumerate(pictures, 1):
                path = os.path.join(side, f"picture-{i:02d}{PICTURE_TYPES.get(mtype, '.jpg')}")
                with open(path, "wb") as f:
                    f.write(data)
                files.append(path)
            schema_file = os.path.join(side, "answer-schema.json")
            with open(schema_file, "w") as f:
                json.dump(schema, f)
            answer_file = os.path.join(side, "answer.json")
            seen = {"errors": [], "offline": 0, "usage": None, "answer": None, "failed": None}

            def watch(ev):
                kind = ev.get("type")
                if kind == "error":
                    msg = str(ev.get("message") or "")
                    seen["errors"].append(msg)
                    if LIMIT.search(msg):
                        raise CliError(cli.plan_limit_message(None, _when(msg), "ChatGPT"), "plan_limit")
                    if OFFLINE.search(msg) and not BUSY.search(msg):
                        seen["offline"] += 1
                        if seen["offline"] >= cli.OFFLINE_RETRIES:
                            raise CliError("Couldn't reach ChatGPT: check this Mac's internet connection, then try "
                                           "again.", "offline")
                elif kind == "turn.failed":
                    seen["failed"] = str((ev.get("error") or {}).get("message") or "")
                elif kind == "turn.completed":
                    seen["usage"] = ev.get("usage") or {}
                elif kind in ("item.started", "item.updated", "item.completed"):
                    item = ev.get("item") or {}
                    itype = str(item.get("type") or "")
                    if ACTING.search(itype):
                        raise CliError("ChatGPT started to use a tool (" + itype + ") instead of just answering, so "
                                       "the studio stopped it. Nothing was changed on this Mac. Try again.",
                                       "bad_answer")
                    if itype == "agent_message" and kind == "item.completed":
                        seen["answer"] = item.get("text")

            try:
                events, code, err = self.run(self.command(program, schema_file, answer_file, files, eff),
                                             text.encode(), watch, size=size)
            except CliError as e:
                if e.reason in ("not_installed", "not_signed_in"):
                    cli.note_status(self.cli_path, False, CODEX)
                raise
            answer_text = None
            try:
                with open(answer_file) as f:
                    answer_text = f.read().strip() or None
            except OSError:
                pass
        finally:
            shutil.rmtree(side, ignore_errors=True)
        answer_text = answer_text or seen["answer"]
        usage = self._usage(action, eff, seen["usage"], content)
        if seen["usage"] is not None:
            self.last_usage = usage
        if seen["failed"] is not None or (code not in (0, None) and not seen["usage"]) or \
                (seen["usage"] is None and not answer_text):
            raise self._failure(" ".join([*seen["errors"], seen["failed"] or ""]).strip(), err, code)
        if not answer_text:
            raise CliError("ChatGPT answered, but not in the form the studio asked for (no answer). Try again.",
                           "bad_answer")
        try:
            answer = json.loads(answer_text)
        except ValueError:
            raise CliError("ChatGPT answered, but not in the form the studio asked for (not JSON). Try again.",
                           "bad_answer") from None
        problems = cli.schema_errors(answer, schema)
        if problems:
            raise CliError("ChatGPT's answer didn't fit the form the studio asked for (" + "; ".join(problems[:3])
                           + "). Try again.", "bad_answer")
        cli.note_status(self.cli_path, True, CODEX)
        return answer

    def _signed_out(self) -> str:
        return ("ChatGPT isn't signed in on this Mac. Open Terminal, run codex login and choose Sign in with ChatGPT, "
                "then try again.")

    def _failure(self, text: str, err: str, code) -> CliError:
        both = (text + "\n" + (err or "")).strip()
        if not text and TOO_OLD.search(err or ""):
            return CliError("This Codex CLI is too old for the studio (it doesn't know an option the studio needs). "
                            "Update it (brew upgrade codex, or npm install -g @openai/codex), then try again.",
                            "too_old")
        if MODEL.search(both):
            if self.model:
                return CliError(f"ChatGPT can't use the model '{self.model}' with your ChatGPT account (the "
                                f"director_codex_model setting). Clear that setting in Settings to use the Codex "
                                f"CLI's own default model, or pick a model your plan has (codex lists them under "
                                f"/model).", "model_unsupported")
            return CliError("The Codex CLI's default model can't be used with your ChatGPT account. Pick a model your "
                            "plan has in Settings (director_codex_model; codex lists them under /model), or update "
                            "the Codex CLI, then try again.", "model_unsupported")
        if LIMIT.search(text):
            return CliError(cli.plan_limit_message(None, _when(text), "ChatGPT"), "plan_limit")
        if SIGNED_OUT.search(both):
            cli.note_status(self.cli_path, False, CODEX)
            return CliError(self._signed_out(), "not_signed_in")
        if BUSY.search(text):
            return CliError("ChatGPT is busy right now. Try again in a minute.", "busy")
        if OFFLINE.search(both):
            return CliError("Couldn't reach ChatGPT: check this Mac's internet connection, then try again.", "offline")
        last = next((x for x in reversed((err or "").strip().splitlines()) if x.strip()), "")
        detail = text or last
        return CliError("ChatGPT couldn't answer" + (f": {detail.strip()[:300]}" if detail.strip() else
                                                     f" (the Codex CLI ended with code {code})."), "cli_error")

    def _usage(self, action: str, effort: str, u: dict | None, content: list) -> dict:
        u = u or {}

        def n(k):
            try:
                return int(u.get(k) or 0)
            except (TypeError, ValueError):
                return 0
        return {"action": action, "effort": effort or "default", "model": self.model or "default",
                "requested_model": self.stats_model,
                # OpenAI counts cached input inside input_tokens, and reasoning inside output_tokens.
                "input_tokens": n("input_tokens"), "output_tokens": n("output_tokens"),
                "images": sum(b.get("type") == "image" for b in content),
                # Covered by the ChatGPT plan: no money is spent.
                "cost_usd": 0.0, "priced": True, "plan": True, "api_equivalent_usd": None}
