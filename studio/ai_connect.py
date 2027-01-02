"""Connect your AI (task 06b): sign in to Claude or ChatGPT from the studio's own page.

The studio plans videos with Claude (the official ``claude`` program, Claude Code) or ChatGPT (the
official ``codex`` program, the Codex CLI), each signed in with the person's own plan: no API key.
This module is what the "Connect your AI" panel shows and does:

* ``status`` says, for each program: not installed, signed out, signing in, ready (with the plan
  name when the program gives it), or signed in a way the studio won't use. A program that isn't
  installed is looked for again on every status call (finding it is cheap: no program runs), so the
  panel notices an install by itself. The studio never downloads or runs an installer: the panel
  shows the official install command (from the current documentation) and a link to the official page.
* ``SignIns.start`` runs the official program's own sign-in, unmodified: ``claude auth login
  --claudeai`` or ``codex login``. That program opens the company's sign-in page in the browser and
  finishes the sign-in itself (Anthropic's or OpenAI's own flow). The studio only waits: it asks
  the program's own local status command (``claude auth status``, ``codex login status``) every few
  seconds and shows "ready" as soon as it says so. It never reads what the sign-in prints (that can
  hold the sign-in link), never writes to it, and never sees a password, code, token or email.
  One sign-in per program at a time, with a time limit (``SIGN_IN_SECONDS``); Cancel and closing
  the app stop it (its whole process group). It gets the cleaned environment of
  ``cli_director.clean_env`` (no API keys) and runs in a new, empty folder.
* If a program wants a code pasted back (or the browser can't come back to this Mac), the studio
  doesn't take it: ``open_terminal`` opens Terminal with that program's sign-in command, and the
  person finishes there.
* Signing out stays in the official programs: ``claude auth logout`` and ``codex logout``.

Nothing from a request reaches a command line: a request only names ``claude`` or ``chatgpt``, and
each command is fixed here. The program's path comes from the settings and the usual search
(``cli_director.find_cli``), never from a request.
"""
from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import cli_director as cli
from .codex_director import CODEX

SIGN_IN_SECONDS = 600       # a sign-in not finished after 10 minutes is stopped
POLL_SECONDS = 3            # how often the program's own status is asked while signing in
EXIT_GRACE = 5              # after "ready", how long the sign-in program may take to end by itself
PLAN_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,29}$")
PLAN_LABELS = {"pro": "Pro", "max": "Max", "team": "Team", "enterprise": "Enterprise", "ultra": "Ultra",
               "plus": "Plus", "business": "Business", "edu": "Edu", "free": "Free"}

# Each program: what the person sees, the fixed sign-in command, and the official install command
# (checked on 2 Jan 2027 against code.claude.com/docs/en/setup and learn.chatgpt.com/docs/cli).
PROGRAMS = {
    "claude": {
        "spec": cli.CLAUDE, "setting": "claude_cli_path", "provider": "claude_cli",
        "name": "Claude", "program": "Claude Code", "plan_of": "Claude",
        "sign_in_args": ("auth", "login", "--claudeai"),
        "sign_in_command": "claude auth login --claudeai",
        "sign_out_command": "claude auth logout",
        "install_command": "curl -fsSL https://claude.ai/install.sh | bash",
        "install_url": "https://code.claude.com/docs/en/setup",
        "install_other": "Homebrew: brew install --cask claude-code",
    },
    "chatgpt": {
        "spec": CODEX, "setting": "codex_cli_path", "provider": "codex_cli",
        "name": "ChatGPT", "program": "Codex", "plan_of": "ChatGPT",
        "sign_in_args": ("login",),
        "sign_in_command": "codex login",
        "sign_out_command": "codex logout",
        "install_command": "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
        "install_url": "https://learn.chatgpt.com/docs/cli",
        "install_other": "npm: npm install -g @openai/codex",
    },
}
PROVIDER_PROGRAM = {"claude_cli": "claude", "codex_cli": "chatgpt"}


class ConnectError(Exception):
    """A request the panel can't do (an unknown program, not installed...): a 400 with this message."""


def program_info(name: str) -> dict:
    if name not in PROGRAMS:
        raise ConnectError("program must be claude or chatgpt.")
    return PROGRAMS[name]


def plan_label(plan) -> str | None:
    """The plan's name for the card ("Pro"), only when it is a plain short word."""
    if not isinstance(plan, str) or not PLAN_NAME.match(plan.strip()):
        return None
    p = plan.strip()
    return PLAN_LABELS.get(p.lower(), p[:1].upper() + p[1:])


def _state(st: dict, signing_in: bool) -> str:
    if st.get("installed") is None:
        return "checking"
    if not st.get("installed"):
        return "not_installed"
    if signing_in:
        return "signing_in"
    if st.get("ready"):
        return "ready"
    if st.get("signed_in") is True:
        return "wrong_login"
    if st.get("signed_in") is False:
        return "signed_out"
    return "checking" if st.get("checking") else "unknown"


def can_open_terminal() -> bool:
    return sys.platform == "darwin"


class SignIns:
    """The sign-ins running now (at most one per program) and how the last one of each ended."""

    def __init__(self, settings_get, data_dir, seconds: float = SIGN_IN_SECONDS, poll: float = POLL_SECONDS):
        self._get = settings_get           # settings_get(key) -> value (Settings.get)
        self.data_dir = Path(data_dir)
        self.seconds = float(seconds)
        self.poll = float(poll)
        self._lock = threading.Lock()
        self._runs: dict[str, dict] = {}    # program -> the running or last sign-in
        self._terminal: dict[str, float] = {}   # program -> when Terminal was opened for its sign-in (under _lock)
        self._threads: list[threading.Thread] = []

    # -- status ----------------------------------------------------------------------------------
    def configured(self, name: str) -> str:
        return self._get(PROGRAMS[name]["setting"]) or ""

    def program_status(self, name: str, refresh: bool = False) -> dict:
        info = program_info(name)
        spec, configured = info["spec"], self.configured(name)
        st = cli.cli_status(configured, refresh=refresh, spec=spec)
        if not refresh and st.get("installed") is not None:
            # Installed or removed since the last check? Finding the program runs nothing, so it is
            # done on every call: the panel notices an install by itself, without waiting for the cache.
            found, _ = cli.find_cli(configured, spec=spec)
            if bool(found) != bool(st.get("installed")):
                st = cli.cli_status(configured, refresh=True, spec=spec)
        watching = self._terminal_watch(name)
        if watching and not refresh and not st.get("ready") and time.time() - (st.get("checked_at") or 0) >= self.poll:
            # Signing in in Terminal: ask the program's own status again, so the card turns ready soon after.
            st = cli.cli_status(configured, refresh=True, spec=spec)
        if st.get("ready"):
            with self._lock:
                self._terminal.pop(name, None)
            watching = False
        run = self.current(name)
        signing = bool(run and run["status"] == "running")
        state = _state(st, signing)
        return {
            "id": name, "name": info["name"], "program": info["program"], "provider": info["provider"],
            "state": state, "installed": st.get("installed"), "ready": bool(st.get("ready")),
            "plan": plan_label(st.get("plan")) if st.get("ready") else None,
            "version": st.get("version"), "checking": bool(st.get("checking")),
            "message": st.get("message"),
            "install": {"command": info["install_command"], "url": info["install_url"],
                        "other": info["install_other"]},
            "sign_in": {"command": info["sign_in_command"], "terminal": can_open_terminal()},
            "sign_out": {"command": info["sign_out_command"]},
            "signin": run, "terminal_watch": watching,
        }

    def status(self, settings: dict, refresh: bool = False) -> dict:
        progs = {n: self.program_status(n, refresh) for n in PROGRAMS}
        setting = settings.get("director_provider", "auto")
        if setting == "auto":
            in_use = next((PROGRAMS[n]["provider"] for n in PROGRAMS if progs[n]["ready"]), "offline")
        else:
            in_use = setting
        return {"programs": progs, "order": list(PROGRAMS),
                "director": {"setting": setting, "in_use": in_use,
                             "choices": ["auto", "claude_cli", "codex_cli"]},
                "own_plan": True, "api_key_needed": False}

    def current(self, name: str) -> dict | None:
        with self._lock:
            run = self._runs.get(name)
            return _public(run) if run else None

    # -- signing in -------------------------------------------------------------------------------
    def start(self, name: str) -> dict:
        """Start the official sign-in of ``name`` ("claude" | "chatgpt"). Returns the program's status.
        Already running: that sign-in is kept (never a second one). Already ready: nothing runs."""
        program_info(name)
        with self._lock:
            run = self._runs.get(name)
            busy = bool(run and run["status"] == "running")
            if not busy:
                # Claimed before anything slow happens, so a second request can't start another one.
                run = self._runs[name] = {"id": f"{name}-{int(time.time() * 1000)}", "program": name,
                                          "status": "running", "started_at": int(time.time()),
                                          "ends_at": int(time.time() + self.seconds), "message": None,
                                          "_cancel": threading.Event()}
                self._terminal.pop(name, None)      # this sign-in replaces one started in Terminal
        if busy:
            return self.program_status(name)
        try:
            proc, folder = self._launch(name, run)
        except BaseException:
            with self._lock:
                if self._runs.get(name) is run:
                    self._runs.pop(name, None)
            raise
        if proc is None:                      # already signed in: nothing runs
            return self.program_status(name)
        with cli._LIVE_LOCK:
            cli._LIVE.add(proc)        # cli_director.stop_all (the app closing) stops it too
        th = threading.Thread(target=self._watch, args=(name, run, proc, folder), daemon=True,
                              name=f"sign-in-{name}")
        self._threads.append(th)
        th.start()
        return self.program_status(name)

    def _launch(self, name: str, run: dict):
        """Start the sign-in program: (process, its folder), or (None, None) when already signed in."""
        info = PROGRAMS[name]
        spec, configured = info["spec"], self.configured(name)
        path, _ = cli.find_cli(configured, spec=spec)
        if not path:
            raise ConnectError(f"{info['program']} isn't installed on this Mac yet. Install it first with the "
                               f"command in the panel, then sign in.")
        if cli.cli_status(configured, spec=spec, fresh=True, cancelled=run["_cancel"].is_set).get("ready"):
            self._end(run, "done", f"{info['name']} is already signed in with your plan.")
            return None, None
        folder = tempfile.mkdtemp(prefix="video-studio-sign-in-")
        try:
            # The official program, unmodified, with a fixed command: nothing from the request. Its
            # output is never read (it can hold the sign-in link): it goes nowhere. Its input stays
            # open and empty, so it waits for the browser instead of giving up.
            proc = subprocess.Popen([path, *info["sign_in_args"]], cwd=folder, env=cli.clean_env(path, spec=spec),
                                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    close_fds=True, start_new_session=True)
        except OSError as e:
            shutil.rmtree(folder, ignore_errors=True)
            raise ConnectError(f"{info['program']} couldn't be started ({e.__class__.__name__}). Try again, or sign "
                               f"in in Terminal.") from e
        return proc, folder

    def cancel(self, name: str) -> dict:
        program_info(name)
        with self._lock:
            run = self._runs.get(name)
        if run and run["status"] == "running":
            run["_cancel"].set()
            _wait_for(lambda: run["status"] != "running", 8)
        return self.program_status(name)

    def stop_all(self, wait: float = 5.0) -> None:
        """The app is closing: stop every sign-in still running."""
        with self._lock:
            runs = [r for r in self._runs.values() if r["status"] == "running"]
        for r in runs:
            r["_cancel"].set()
        end = time.time() + wait
        for th in list(self._threads):
            if th.is_alive() and th is not threading.current_thread():
                th.join(max(0.0, end - time.time()))

    def _end(self, run: dict, status: str, message: str) -> None:
        with self._lock:
            if run["status"] == "running":
                run.update(status=status, message=message, ended_at=int(time.time()))

    def _watch(self, name: str, run: dict, proc: subprocess.Popen, folder: str) -> None:
        info = PROGRAMS[name]
        spec, configured = info["spec"], self.configured(name)
        start = time.monotonic()
        next_check = start + self.poll
        try:
            while True:
                if run["_cancel"].is_set():
                    self._end(run, "cancelled", "Sign-in cancelled. Nothing was changed.")
                    return
                if time.monotonic() - start > self.seconds:
                    self._end(run, "timed_out", f"The sign-in wasn't finished within {int(self.seconds // 60) or 1} "
                                                f"minutes, so it was stopped. Try again when you're ready.")
                    return
                code = proc.poll()
                if code is not None and proc in cli._STOPPED:     # cli_director.stop_all: the app is closing
                    self._end(run, "cancelled", "Sign-in stopped: the studio was closing.")
                    return
                if code is not None:
                    st = cli.cli_status(configured, spec=spec, fresh=True, cancelled=run["_cancel"].is_set)
                    if run["_cancel"].is_set():
                        continue                  # Cancel while it checked: the top of the loop ends it
                    if st.get("checking"):
                        # No fresh answer within the short limit: not an answer at all, so the sign-in is
                        # not ended as failed. Ask again shortly (Cancel and the time limit still hold).
                        run["_cancel"].wait(0.2)
                        continue
                    if st.get("ready"):
                        self._end(run, "done", f"Signed in to {info['name']} with your plan.")
                    elif st.get("signed_in"):
                        self._end(run, "failed", f"{info['program']} signed in, but not with a {info['plan_of']} "
                                                 f"plan the studio can use. " + (st.get("message") or ""))
                    else:
                        self._end(run, "failed", f"The sign-in didn't finish ({info['program']} stopped"
                                                 + (f" with code {code}" if code else "") + "). Try again, or "
                                                 "sign in in Terminal.")
                    return
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + self.poll
                    st = cli.cli_status(configured, refresh=True, spec=spec)
                    # "checking": another check is running and this is the answer from before it, so
                    # it's no answer yet: ask again at the next poll instead of trusting it.
                    if st.get("ready") and not st.get("checking"):
                        # Signed in. Let the program end by itself (it may still be saving), then stop it.
                        try:
                            proc.wait(timeout=EXIT_GRACE)
                        except subprocess.TimeoutExpired:
                            pass
                        self._end(run, "done", f"Signed in to {info['name']} with your plan.")
                        return
                run["_cancel"].wait(0.2)
        finally:
            cli._kill(proc)
            with cli._LIVE_LOCK:
                cli._LIVE.discard(proc)
                cli._STOPPED.discard(proc)
            try:
                proc.stdin.close()
            except (OSError, ValueError, AttributeError):
                pass
            if run["status"] == "running":      # ended some other way (a bug, the app closing)
                self._end(run, "cancelled", "Sign-in stopped.")
            shutil.rmtree(folder, ignore_errors=True)
            try:
                self._threads.remove(threading.current_thread())
            except ValueError:
                pass

    # -- Terminal, for a sign-in that needs a code pasted back --------------------------------------
    def terminal_script(self, name: str) -> Path:
        """Write the small script Terminal runs: the program's own sign-in, in the person's own
        Terminal window (so a code is pasted there, never into the studio). No secrets in it."""
        info = program_info(name)
        path, _ = cli.find_cli(self.configured(name), spec=info["spec"])
        if not path:
            raise ConnectError(f"{info['program']} isn't installed on this Mac yet. Install it first with the "
                               f"command in the panel.")
        folder = self.data_dir / "sign-in"
        folder.mkdir(parents=True, exist_ok=True)
        script = folder / f"sign-in-{name}.command"
        lines = [
            "#!/bin/sh",
            f"# Written by Video Studio: runs the official {info['name']} sign-in ({info['sign_in_command']}).",
            "# Keys in this window's environment would be used instead of your plan: leave them out here.",
            'for name in $(env | sed -n "s/^\\([A-Za-z_][A-Za-z0-9_]*\\)=.*/\\1/p"); do',
            '  case "$name" in',
            "    ANTHROPIC_*|CLAUDE_CODE_USE_*|CLAUDE_CODE_OAUTH*|OPENAI_*|CODEX_API_KEY|CODEX_ACCESS_TOKEN|"
            "*_API_KEY|*_AUTH_TOKEN) unset \"$name\" ;;",
            "  esac",
            "done",
            "clear",
            f"echo 'Video Studio: signing in to {info['name']} with {info['program']}.'",
            "echo 'Follow the steps below. If the browser shows a code, paste it here, in Terminal.'",
            "echo",
            f"{shlex.quote(path)} {' '.join(info['sign_in_args'])}",
            "echo",
            "echo 'You can close this window and go back to Video Studio: it notices the sign-in by itself.'",
            "",
        ]
        script.write_text("\n".join(lines))
        script.chmod(0o700)
        return script

    def _terminal_watch(self, name: str) -> bool:
        with self._lock:
            at = self._terminal.get(name)
        return bool(at and time.time() - at < self.seconds)

    def open_terminal(self, name: str, opener=None) -> dict:
        info = program_info(name)
        if not can_open_terminal():
            raise ConnectError(f"Open a terminal on this computer and run {info['sign_in_command']}.")
        script = self.terminal_script(name)
        self.cancel(name)          # one sign-in per program: the one in Terminal replaces the studio's
        with self._lock:
            self._terminal[name] = time.time()
        run = opener or _open_in_terminal
        try:
            run(script)
        except (OSError, subprocess.SubprocessError) as e:
            raise ConnectError(f"Terminal couldn't be opened ({e.__class__.__name__}). Open Terminal yourself and "
                               f"run {info['sign_in_command']}.") from e
        return {**self.program_status(name), "terminal_opened": True}


def _open_in_terminal(script: Path) -> None:
    subprocess.run(["/usr/bin/open", "-a", "Terminal", str(script)], check=True, timeout=20,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _public(run: dict) -> dict:
    return {k: v for k, v in run.items() if not k.startswith("_")}


def _wait_for(test, seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if test():
            return True
        time.sleep(0.05)
    return test()
