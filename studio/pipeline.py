"""The studio pipeline: director calls (API) + a serial GPU queue (local ComfyUI).

Flow per shot:
  1. ``start_images``  director writes a prompt per image model -> one candidate per model (x variations)
  2. user picks a still (or uploads their own)    ``select``
  3. ``start_videos``  director writes motion prompts from the chosen still -> one ~3 s clip per video model
  4. user picks a clip                            ``select``
Then ``ad_copy`` and ``export`` stitch the chosen clips (+ end card) with ffmpeg.

GPU jobs run one at a time: on an M1 Max the models share unified memory, so
running two diffusion models at once only makes both slower (or swap).
Director calls run in their own threads and mark the project ``busy``.
"""
from __future__ import annotations

from .errors import NotFound

import copy
import os
import re
import threading
import time
import traceback
from pathlib import Path

from . import local_comfy, media, motion, tiers, workflows
from .comfy import DEFAULT_TIME_LIMIT, ComfyClient, ComfyError, ComfyValidationError, MockComfy, plain_duration
from . import ai_connect, cli_director, codex_director
from .director import (CLI_PROVIDERS, DIRECTOR_MAX_TOKENS, FIXED_EFFORT, BudgetError, DirectorError, OfflineDirector,
                       call_cost, estimate_tokens, fill_look, first_takes, make_director, model_price, needs_look,
                       normalise_prompts, normalise_video_prompts)
from .models import ModelRegistry
from .projects import (ACTIVE, END_CARD_SECONDS, LOOK_FIELDS, end_card_choice, THEME_EDITABLE, ProjectError, ProjectStore, apply_look,
                       clean_brief, find_candidate, hero_clips_approved, hero_shot, is_rejected, new_candidate, new_id, new_shot,
                       now, theme_approved, theme_status, wants_end_card)
from .build import BuildMixin
from .image_rounds import ImageRoundsMixin
from .thing_rounds import ThingsMixin
from .things import shot_things
from .references import ReferenceStore
from .settings import Settings

PROVIDER_LABELS = {"claude_cli": "the Claude CLI", "codex_cli": "ChatGPT (the Codex CLI)", "claude": "the Claude API",
                   "offline": "the offline templates", "auto": "auto"}

MOTION_BUCKETS = {"low": 60, "medium": 127, "high": 200}
# When a video model makes several clips from one image (e.g. only LTX-Video 2B installed), one
# director call writes every take of that image: a clearly different movement each, each a complete
# prompt (``director.video_prompts(takes=...)``), with a few words on what it does (``motion_summary``).
# "Try again with more movement" on a clip that barely moves asks the director for this change:
MORE_MOVEMENT = ("This clip barely moves. Rewrite the motion so the main action of the idea is clearly under way "
                 "within the first second and carries on through the whole clip, in the order it happens, with a "
                 "camera move that follows it. The subject must not stand, hold still, pause or only breathe, and "
                 "take anything that bans movement (fast motion, camera shake...) out of the negative prompt.")
MAX_CLIPS_PER_IMAGE = 4
MAX_CHANGE_TEXT = 500
REVIEW_CLIPS = 8      # clips one review sees (each as REVIEW_FRAMES frames); images: 12
REVIEW_IMAGES = 12
MEMORY_WAIT_SECONDS = 20   # after asking ComfyUI to free memory, how long to wait for it to show
MOTION_CACHE = 200          # finished clips whose motion samples are kept in memory (the "looks alike" check)
THEME_IMAGES = 4   # approved stills shown to the director for the theme (and as many clip frames)
MAX_RECURRING = 12
EXT_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
             ".gif": "image/gif", ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime"}


MAX_SHOTS = 30
# ComfyUI can't be reached: nothing is started; queued pictures and clips wait and start by themselves once
# it answers (checked every COMFY_RECHECK_SECONDS while work waits).
COMFY_OFF_MESSAGE = "ComfyUI isn't running. Open it, and this carries on by itself."
COMFY_RECHECK_SECONDS = 3.0
# A job during which ComfyUI stopped answering is put back once; the second time it fails (it may be what
# makes ComfyUI crash, e.g. by running out of memory).
COMFY_DROPS_LIMIT = 2


def comfy_crashed_message(model: dict | None) -> str:
    name = (model or {}).get("name") or "this model"
    return (f"ComfyUI stopped answering twice while making this with {name}, so it wasn't tried again. It may "
            f"have run out of memory. Try a smaller or quicker model.")


def plan_shot_count(brief: dict, clip_seconds: float) -> int:
    """How many shots fill ``brief['duration_seconds']`` at ``clip_seconds`` each (the end card counts)."""
    total = float((brief or {}).get("duration_seconds") or 15)
    if wants_end_card(brief):
        total -= END_CARD_SECONDS
    return max(1, min(MAX_SHOTS, round(total / max(0.5, float(clip_seconds or 3.0)))))


OVER_ESTIMATE_SHARE = 0.1   # of its estimate, counted towards the queue's total for a job past its estimate


def remaining_seconds(eta: float, progress: float | None, elapsed: float | None) -> tuple[float, bool]:
    """``(seconds left, over the estimate)`` for a job that should take ``eta`` seconds. The progress
    bar alone can't be trusted for long jobs: a decode that runs for 40 minutes sends no progress, so the
    time already spent counts too. Once a job runs past its estimate, the time left is unknown: 0 and
    ``True`` (the screens say "taking longer than expected" with the time so far)."""
    eta = float(eta or 0)
    frac = max(0.0, min(1.0, float(progress or 0)))
    left = eta * (1 - frac)
    if elapsed:
        left = max(left, eta - float(elapsed)) if frac < 0.98 else left
        if float(elapsed) >= eta and frac < 0.98:
            return 0.0, True
    return max(0.0, left), False


def low_memory_message(model: dict, mem: dict, need: float) -> str:
    name = model.get("short_name") or model.get("name") or model.get("id")
    return (f"Not enough free memory for {name}: ComfyUI reports {mem['free_gb']:g} GB free of "
            f"{mem['total_gb']:g} GB, and {name} needs about {need:g} GB. The studio asked ComfyUI to free its "
            f"memory and that wasn't enough. Close apps that use a lot of memory, or quit ComfyUI and start it "
            f"again yourself (the studio never restarts it), then press Try again. ComfyUI often keeps "
            f"{name}'s memory after a clip, so a restart between clips may be needed.")


def out_of_memory_message(model: dict, seconds: float) -> str:
    name = model.get("short_name") or model.get("name") or model.get("id")
    tip = " Make a preview instead, or a shorter clip." if model.get("qualities") else " Try a shorter clip."
    return (f"The Mac ran out of memory while making this {seconds:g}-second {name} clip.{tip} Then quit ComfyUI "
            f"and start it again yourself (the studio never restarts it) so it starts with all its memory free.")


_FIX = re.compile(r"\s*To get it: (python3 scripts/download_models\.py --models [\w.,-]+)"
                  r"(?: \(or map a file you already have with the file_overrides setting\))?\.?")


def split_fix(message: str) -> tuple[str, str | None]:
    """``(message without the Terminal command, the command)`` for a card: the command goes behind
    "How to get this model". ``(message, None)`` when there is none."""
    m = _FIX.search(message or "")
    if not m:
        return message, None
    return (message[:m.start()] + message[m.end():]).strip(), m.group(1)


OOM_WORDS = ("out of memory", "mps backend out of memory", "outofmemory", "not enough memory")


def missing_message(model: dict, missing: list[dict]) -> str:
    """Plain-words reason a model can't run, and what to do about it (nothing is downloaded)."""
    parts = []
    for f in missing:
        text = f"{f['folder']}/{f['name']} (~{f.get('size_gb', '?')} GB)"
        if f.get("on_disk"):
            text += f": it is in the models folder as {f['on_disk']}, but ComfyUI doesn't list it, so restart ComfyUI"
        elif f.get("similar_installed"):
            text += f": found {', '.join(f['similar_installed'])}, but that's a different variant (fp8, or e.g. distilled/Lightning with other settings), so it isn't used automatically"
        parts.append(text)
    return (f"{model.get('name', model.get('id'))} isn't installed. Missing in ComfyUI: " + "; ".join(parts)
            + f". Nothing was downloaded. To get it: python3 scripts/download_models.py --models {model['id']}"
            + " (or map a file you already have with the file_overrides setting).")


class Studio(BuildMixin, ImageRoundsMixin, ThingsMixin):
    def __init__(self, data_dir, refs: ReferenceStore | None = None, backend=None, director=None,
                 start_worker: bool = True):
        self.data_dir = Path(data_dir)
        self.refs = refs or ReferenceStore(data_dir)
        self.settings = Settings(data_dir)
        self.registry = ModelRegistry(data_dir)
        self.projects = ProjectStore(data_dir)
        self._backend_override = backend
        self._director_override = director
        self._director_live: dict[str, dict] = {}     # pid -> the director call running now (to stop it)
        # Signing in to Claude or ChatGPT from the "Connect your AI" panel (task 06b): one per program.
        self.signins = ai_connect.SignIns(self.settings.get, self.data_dir)
        self._queue: list[tuple[str, str]] = []      # (project_id, candidate_id)
        self._cancel: set[str] = set()
        self._running: tuple[str, str] | None = None
        self._last_kind: str | None = None
        self._warm_model: str | None = None   # loaded by the last job, nothing freed since (warm)
        self._qcond = threading.Condition()
        # Is ComfyUI answering? {"ok", "error", "checked_at", "since"}; None until first asked (comfy_state).
        self._comfy_seen: dict | None = None
        self._comfy_lock = threading.Lock()
        self._installed_cache: tuple[float, dict | None] = (0.0, None)
        self._install_info: dict = {}
        self._local_cache: tuple[float, dict | None] = (0.0, None)
        # ComfyUI installs found by searching the home folder: searched only when needed (no
        # comfy_dir setting), once, and again only when comfy_dir or models_dir changes.
        self._installs_key: tuple | None = None
        self._installs: list[dict] | None = None
        # Motion samples of finished clips, so the "looks alike" check doesn't decode every other take
        # again after each clip: (project, clip) -> (file size and time, samples). Bounded (MOTION_CACHE).
        self._motion_samples: dict[tuple[str, str], tuple[tuple, list]] = {}
        self.memory_wait_seconds = MEMORY_WAIT_SECONDS
        self._stop = False
        self._threads: set[threading.Thread] = set()   # director calls still running (stop waits for them)
        self._recover()
        self._worker = None
        if start_worker:
            self._worker = threading.Thread(target=self._work_loop, daemon=True, name="gpu-worker")
            self._worker.start()
        # Director work that was waiting its turn (clip rounds, change requests) carries on.
        for pid in [pid for pid, p in list(self.projects._projects.items()) if p.get("pending")]:
            self._advance(pid)
        # A whole-video build that was running carries on where it was (build.py).
        for pid in [pid for pid, p in list(self.projects._projects.items())
                    if (p.get("build") or {}).get("status") == "running"]:
            self._build_tick(pid)
            self._advance(pid)

    # -- plumbing ------------------------------------------------------------
    @property
    def backend(self):
        if self._backend_override is not None:
            return self._backend_override
        if self.settings.get("mock_mode"):
            return MockComfy(installed=self._demo_installed())
        return ComfyClient(self.settings.get("comfy_url"))

    def _demo_offline(self) -> bool:
        """Demo mode pretending ComfyUI is off while the file named by ``VIDEO_STUDIO_DEMO_COMFY_OFF`` exists
        (to try the "ComfyUI isn't running" notice, and it coming back, without a Mac)."""
        flag = (os.environ.get("VIDEO_STUDIO_DEMO_COMFY_OFF") or "").strip()
        return bool(flag) and Path(flag).exists()

    # -- is ComfyUI answering? ------------------------------------------------
    def comfy_state(self, max_age: float = COMFY_RECHECK_SECONDS) -> dict:
        """``{"ok", "error", "checked_at", "since"}``: whether ComfyUI answers now (asked at most every
        ``max_age`` seconds). When it stops or starts answering, the queued work is marked (or no longer
        marked) as waiting for it, and once it answers again the installed models are looked at afresh."""
        st = self._comfy_seen
        if st is not None and time.time() - st["checked_at"] < max_age:
            return st
        with self._comfy_lock:
            st = self._comfy_seen
            if st is not None and time.time() - st["checked_at"] < max_age:
                return st
            try:
                h = self.backend.health()
            except Exception as e:  # noqa: BLE001 - a health check never breaks the worker
                h = {"ok": False, "error": str(e)}
            if isinstance(self.backend, MockComfy) and self._demo_offline():
                h = {"ok": False, "error": "Demo mode: ComfyUI is pretending to be off."}
            ok = bool(h.get("ok"))
            was = st["ok"] if st else None
            now_ = time.time()
            self._comfy_seen = st = {"ok": ok, "error": None if ok else h.get("error"), "checked_at": now_,
                                     "since": st["since"] if st and was == ok else now_}
        if was != ok:
            if ok:   # back (or first seen): what it has installed may differ from what was assumed
                self._installed_cache = (0.0, None)
                self._local_cache = (0.0, None)
            self._mark_waiting(not ok)
            with self._qcond:
                self._qcond.notify_all()
        return st

    def comfy_ready(self) -> bool:
        return self.comfy_state()["ok"]

    def check_comfy(self) -> dict:
        """Ask ComfyUI now ("Check again"); queued work starts at once when it answers. Returns the queue."""
        self.comfy_state(max_age=0)
        return self.queue()

    def _mark_waiting(self, waiting: bool, items=None) -> None:
        """Queued pictures and clips say "Waiting for ComfyUI" while it is off (in memory: not saved).

        One call at a time (under the projects lock, which every caller may already hold, so the lock
        order stays projects → queue), and it marks what ComfyUI's latest answer says: a call for an older
        change that runs late can't undo a newer one."""
        with self.projects.lock:
            st = self._comfy_seen
            if items is None and st is not None:
                waiting = not st["ok"]
            with self._qcond:
                items = list(items if items is not None else self._queue)
            by_pid: dict[str, list[str]] = {}
            for pid, cid in items:
                by_pid.setdefault(pid, []).append(cid)
            for pid, cids in by_pid.items():
                def fn(p, cids=cids):
                    changed = False
                    for cid in cids:
                        _, c = find_candidate(p, cid)
                        if c and c["status"] == "queued" and bool(c.get("waiting_for_comfy")) != waiting:
                            if waiting:
                                c["waiting_for_comfy"] = True
                            else:
                                c.pop("waiting_for_comfy", None)
                            changed = True
                    return changed
                try:
                    if any(find_candidate(self.projects.raw(pid), cid)[1] is not None for cid in cids):
                        self.projects.mutate(pid, fn, persist=False)
                except KeyError:
                    continue

    def _demo_installed(self) -> dict | None:
        """Demo mode with ``VIDEO_STUDIO_DEMO_MODELS=id,id`` set: pretend only those models are installed
        (to try the model chooser and "Try the stronger model" without a Mac). Unset: None (all known)."""
        ids = {i.strip() for i in (os.environ.get("VIDEO_STUDIO_DEMO_MODELS") or "").split(",") if i.strip()}
        if not ids:
            return None
        out: dict = {f["folder"]: set() for f in self.registry.all_files()}
        for f in self.registry.all_files(ids):
            out[f["folder"]].add(f["name"])
        out["_nodes"] = {"UnetLoaderGGUF"}
        return out

    def director(self, pid: str | None = None, wait: bool = False):
        """The director to use now, for the video ``pid`` when given: with the setting "auto", a video
        keeps the CLI director it already uses (``director_provider``; see ``make_director``).
        ``wait``: for a real call (see ``make_director``)."""
        pinned = None
        if pid is not None and self._director_override is None:
            p = self.projects.get(pid)
            pinned = (p or {}).get("director_provider")
        d = self._director_override if self._director_override is not None else \
            make_director(self.settings.all(), wait=wait, pinned=pinned)
        # Paid calls are checked against the monthly budget before they are sent, and counted after.
        # Calls on the person's plan (the Claude CLI, the Codex CLI) are never held against the budget.
        if hasattr(d, "budget"):
            d.budget = None if getattr(d, "plan_based", False) else self.settings
            d.stats = self.settings.director_stat
        return d

    def stop(self, wait: float = 5.0):
        """Stop the studio: the GPU worker, and any director call still running (its CLI process).

        Then wait up to ``wait`` seconds for the worker's current job and the director threads to end, so
        nothing writes into the data folder after ``stop`` returns (a test's temporary folder was removed
        while the worker still saved a picture: "Directory not empty" in rmtree). A long ComfyUI job isn't
        waited for past ``wait``: it is cut off with the process, as before."""
        self._stop = True
        with self._qcond:
            self._qcond.notify_all()
        for live in list(self._director_live.values()):
            live["event"].set()
        self.signins.stop_all(wait=min(3.0, max(0.0, float(wait or 0))))   # a sign-in still running stops too
        cli_director.stop_all()
        end = time.time() + max(0.0, float(wait or 0))
        for th in [self._worker, *list(self._threads)]:
            if th is not None and th is not threading.current_thread() and th.is_alive():
                th.join(max(0.0, end - time.time()))

    def stop_director(self, pid: str, test=None) -> bool:
        """Stop the project's running director call (its CLI process) when ``test(call)`` says so.
        ``call``: {"action", "pending_id", "build_id", ...}. Returns True when one was stopped."""
        live = self._director_live.get(pid)
        if live and (test is None or test(live)):
            live["event"].set()
            return True
        return False

    def _recover(self):
        """After a restart, put interrupted work back in the queue."""
        with self.projects.lock:
            for pid in list(self.projects._projects):
                p = self.projects.raw(pid)
                changed = False
                if p.get("busy"):
                    p["busy"], changed = None, True
                if ThingsMixin.reset_planning(p):   # the plan call was cut off (task 06f)
                    changed = True
                for item in p.get("pending", []):
                    if item.get("running"):  # its director call was cut off: run it again
                        item["running"], changed = False, True
                b = p.get("build") or {}
                if b.get("status") == "joining":   # the join was cut off: join again
                    b["status"], changed = "running", True
                groups = list(p["shots"]) + ([p["things"]] if isinstance(p.get("things"), dict) else [])
                for s in groups:
                    for c in s.get("images", []) + s.get("videos", []):
                        if c["status"] in ACTIVE:
                            c.update(status="queued", progress=0.0, stage="queued")
                            # Work of a paused whole-video build waits for Resume (see build.py).
                            if not (c.get("build_id") and c["build_id"] == b.get("id") and b.get("status") != "running"):
                                self._queue.append((pid, c["id"]))
                            changed = True
                if changed:
                    self.projects._save(p)

    def cli_status(self, refresh: bool = False) -> dict:
        """Is the Claude CLI installed and signed in with a Claude plan? Cached (see cli_director):
        checking uses none of the plan, and page loads don't start a process every time."""
        return cli_director.cli_status(self.settings.get("claude_cli_path") or "", refresh=refresh)

    def codex_status(self, refresh: bool = False) -> dict:
        """Is the Codex CLI installed and signed in with a ChatGPT account? Cached the same way."""
        return codex_director.codex_status(self.settings.get("codex_cli_path") or "", refresh=refresh)

    def set_project_director(self, pid: str, provider) -> dict:
        """The person chooses which director this video uses from now on, with the setting "auto":
        ``claude_cli`` or ``codex_cli``, or None to let "auto" choose again at the next call. (A
        video otherwise keeps the one it started with.) An explicit setting other than auto wins."""
        if provider in ("", "auto"):
            provider = None
        if provider is not None and provider not in CLI_PROVIDERS:
            raise ProjectError("provider must be claude_cli, codex_cli or auto.")

        def fn(p):
            old = p.get("director_provider")
            p["director_provider"] = provider
            if old != provider:
                self.projects.log(p, "This video's director is now " + (
                    PROVIDER_LABELS[provider] if provider else "chosen again by auto at the next step") + ".")
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def director_status(self, refresh: bool = False) -> dict:
        """Which director is in use and whether it can work, for /api/health and the start-up line.
        ``claude_cli`` / ``codex_cli``: each CLI's status (cached; ``refresh`` checks again now)."""
        provider = self.settings.get("director_provider", "auto")
        statuses = {}
        if self._director_override is None:
            if provider in ("auto", "claude_cli") or refresh:
                statuses["claude_cli"] = self.cli_status(refresh)
            if provider in ("auto", "codex_cli") or refresh:
                statuses["codex_cli"] = self.codex_status(refresh)
        try:
            d = self.director()
            out = {**d.info(), "ok": True, "setting": provider}
        except DirectorError as e:
            out = {"provider": provider, "ok": False, "error": str(e), "setting": provider}
        out.update(statuses)
        name = out.get("provider")
        st = statuses.get(name)
        if st is not None and not st["ready"]:
            out.update(ok=False, error=st["message"])
        if name == "claude_cli":
            out["summary"] = (f"Claude CLI on your Claude plan ({out.get('model')}, effort {out.get('effort')}): "
                              + ("ready" if out["ok"] else "not ready. " + (st or {}).get("message", out.get("error", ""))))
        elif name == "codex_cli":
            out["summary"] = (f"ChatGPT through the Codex CLI on your ChatGPT plan (model {out.get('model')}, effort "
                              f"{out.get('effort')}): "
                              + ("ready" if out["ok"] else "not ready. " + (st or {}).get("message", out.get("error", ""))))
        elif name == "claude":
            out["summary"] = f"Claude API with your API key ({out.get('model')}), billed per use"
        elif name == "offline":
            why = [f"{PROVIDER_LABELS[k]} isn't ready: {v['message']}" for k, v in statuses.items() if not v["ready"]]
            out["summary"] = "the free offline templates" + (
                " (" + "; ".join(why) + ")" if why and provider == "auto" else "")
        else:
            out["summary"] = str(name)
        if provider == "auto" and name in CLI_PROVIDERS:
            other = [k for k in CLI_PROVIDERS if k != name and (statuses.get(k) or {}).get("ready")]
            if other:
                out["also_ready"] = other
        if provider == "auto" and (self.settings.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY")):
            # "auto" never uses an API key; say so, so nobody thinks the key is being used (or charged).
            out["api_key_unused"] = True
            out["summary"] += (". An Anthropic API key is set but isn't used: auto never uses it. To use it "
                               "(billed per use), choose the Claude API director in Settings")
        return out

    def health(self, refresh: bool = False) -> dict:
        h = {"comfyui": self.backend.health(), "ffmpeg": bool(media.which("ffmpeg")),
             "sips": bool(media.which("sips")), "mock_mode": bool(self.settings.get("mock_mode"))}
        h["director"] = self.director_status(refresh)
        return h

    # -- models --------------------------------------------------------------
    def local_install(self) -> dict:
        """Which ComfyUI install on this Mac the studio reads model files from (cached for a minute).

        ``{"install": {...} | None, "folders": {folder: [dirs]}, "why": str, "ambiguous": [...]}``.
        The models folder setting wins; then the ComfyUI folder setting; then the install that's
        running; then the only one found. With several installs and none running it picks none.
        """
        ts, cached = self._local_cache
        key = (self.settings.get("comfy_dir"), self.settings.get("models_dir"), self.settings.get("comfy_url"))
        if cached is not None and cached["key"] == key and time.time() - ts < 60:
            return cached
        comfy_dir = (key[0] or "").strip() or None
        models_dir = (key[1] or "").strip() or None
        out = {"key": key, "install": None, "folders": {}, "why": "", "ambiguous": []}
        if comfy_dir or not (self._backend_override is not None or self.settings.get("mock_mode")):
            try:
                # Several installs and none running: the one last seen running (data/comfy_launch.json).
                out["install"], _, out["why"] = local_comfy.pick_install(
                    comfy_dir, key[2] or "", installs=None if comfy_dir else self.found_installs(),
                    launch_file=self.data_dir / local_comfy.LAUNCH_FILE)
            except local_comfy.AmbiguousInstall as e:
                out["ambiguous"] = [i["base_dir"] for i in e.installs]
                out["why"] = "several installs found and none is running; set comfy_dir to choose"
        inst = out["install"]
        launch_file = self.data_dir / local_comfy.LAUNCH_FILE
        if inst and inst.get("launch") is not None:
            # Seen running: remember how it was started, so scripts/start.sh can start it the same way.
            # Only when it is surely this install (its command line or the folder it runs from), with or
            # without a comfy_dir setting: a shared version number proves nothing.
            if local_comfy.is_sure_match(inst):
                try:
                    local_comfy.remember_launch(launch_file, {**inst["launch"], "code_dir": inst["code_dir"]})
                except OSError:
                    pass
        elif inst:
            # Not running now: use what its command line said last time (e.g. a shared models folder).
            out["install"] = inst = local_comfy.with_launch(inst, local_comfy.remembered_launch(launch_file, inst["code_dir"]))
        if inst or models_dir:
            out["folders"] = local_comfy.model_folders(inst, models_dir)
        self._local_cache = (time.time(), out)
        return out

    def found_installs(self) -> list[dict]:
        """ComfyUI installs on this Mac (home-folder search), cached until comfy_dir or models_dir changes."""
        key = (self.settings.get("comfy_dir"), self.settings.get("models_dir"))
        if key != self._installs_key:
            self._installs_key, self._installs = key, None
        if self._installs is None:
            self._installs = local_comfy.find_installs()
        return self._installs

    def models_dirs(self) -> list[str]:
        """The models folders in use on disk (for showing where the studio looked). The first is the
        main one, where downloads go: the models folder setting, else ComfyUI's own models folder
        (its --models-directory when it was started with one)."""
        local = self.local_install()
        roots = local_comfy.folder_roots(local["folders"])
        setting = (self.settings.get("models_dir") or "").strip()
        inst = local.get("install")
        main = str(local_comfy.normalise_models_dir(setting)) if setting else (inst or {}).get("models_dir")
        if main and Path(main).is_dir():
            roots = [main] + [r for r in roots if os.path.realpath(r) != os.path.realpath(main)]
        return roots

    def _folders(self) -> set[str]:
        return {f["folder"] for f in self.registry.all_files()}

    def installed(self, refresh: bool = False) -> dict | None:
        """``{folder: {names}}`` of installed model files (``None`` = unknown, e.g. demo mode).

        ComfyUI's own list wins when it's reachable (that's what it can actually load). When it isn't,
        the install's model folders on disk are scanned instead, so the Models page still shows what's there.
        """
        ts, cache = self._installed_cache
        if refresh or time.time() - ts > 60:
            if refresh:  # re-check which ComfyUI is running; the install search itself stays cached
                self._local_cache = (0.0, None)
            backend = self.backend
            api = backend.installed_files(self._folders())
            demo = isinstance(backend, MockComfy)
            local = {"folders": {}, "install": None, "ambiguous": [], "why": ""} if demo else self.local_install()
            disk = None
            if local["folders"]:
                disk = local_comfy.scan_folders(local["folders"])
                inst = local["install"]
                if inst:  # custom node present on disk = ComfyUI will have its loader after a restart
                    gguf = (Path(inst["base_dir"]) / "custom_nodes" / "ComfyUI-GGUF").is_dir()
                    disk["_nodes"] = {"UnetLoaderGGUF"} if gguf else set()
            if api is not None:
                cache, source = api, "comfyui"
            elif disk is not None:
                cache, source = disk, "disk"
            else:
                cache, source = None, "demo" if demo else "unknown"
            self._install_info = {"source": source, "models_dirs": self.models_dirs(),
                                  "disk": disk, "comfy_install": (local["install"] or {}).get("base_dir"),
                                  "why": local["why"], "ambiguous": local["ambiguous"]}
            self._installed_cache = (time.time(), cache)
        return cache

    def resolve_model(self, model: dict, installed: dict | None = None) -> tuple[dict, list[dict], list[dict]]:
        """``(model with installed file names, missing files, substitutes)``.

        A substitute is an installed file used in place of the one named in models.py, e.g. an
        LTX-Video 2B checkpoint saved under another version's name (see ``ALT_NAMES``).
        """
        inst = installed if installed is not None else self.installed()
        out = copy.deepcopy(model)
        if inst is None:
            return out, [], []
        overrides = self.settings.get("file_overrides") or {}
        info = self._install_info
        disk = info.get("disk") if info.get("source") == "comfyui" else None
        missing, subs = [], []
        for f in out.get("files", []):
            got = local_comfy.match_file(f, inst, overrides)
            if got is None:
                item = {k: f[k] for k in ("folder", "name", "size_gb", "url", "gated") if k in f}
                if disk:
                    on_disk = local_comfy.match_file(f, disk, overrides)
                    if on_disk:
                        item["on_disk"] = on_disk  # in the folder, but ComfyUI doesn't list it
                similar = local_comfy.near_misses(f, inst)
                if similar:
                    item["similar_installed"] = similar[:3]
                missing.append(item)
                continue
            if got.rsplit("/", 1)[-1] != f["name"]:
                sub = {"folder": f["folder"], "wanted": f["name"], "using": got}
                made_for = f.get("made_for")
                have = local_comfy.version_of(got)
                if made_for and have != tuple(int(x) for x in made_for.split(".")):
                    ver = ".".join(map(str, have)) or "unknown"
                    sub["warning"] = (f"The {model.get('name', model.get('id'))} workflow was made for version "
                                      f"{made_for}; your file is version {ver}. It usually works, but if clips "
                                      f"look wrong, that's the likely reason ({f['name']} is the file it was made for).")
                subs.append(sub)
            f["name"] = got
            f["gguf"] = got.lower().endswith(".gguf")
        return out, missing, subs

    def missing_files(self, model: dict, installed: dict | None = None) -> list[dict]:
        return self.resolve_model(model, installed)[1]

    def _model_status(self, m: dict, inst: dict | None) -> dict:
        resolved, missing, subs = self.resolve_model(m, inst)
        nodes_ok = True
        if inst is not None and any(f["name"].lower().endswith(".gguf") for f in resolved.get("files", [])):
            nodes_ok = "UnetLoaderGGUF" in inst["_nodes"] if "_nodes" in inst else None
        return {"installed": None if inst is None else (not missing and nodes_ok is not False),
                "missing_files": missing, "substitutes": subs, "custom_nodes_ok": nodes_ok,
                "files_in_use": [f"{f['folder']}/{f['name']}" for f in resolved.get("files", [])] if not missing else [],
                "download_gb": round(sum(f.get("size_gb", 0) for f in missing), 1)}

    def models(self, refresh: bool = False) -> dict:
        inst = self.installed(refresh)
        out = {}
        installed_ids, missing_ids, need = [], [], {}
        for kind in ("image", "video", "upscale"):
            items = []
            for m in self.registry.list(kind):
                st = self._model_status(m, inst)
                items.append({**m, **st, "avg_seconds": self.eta_seconds(m["id"]),
                              "timed": self._stats_for(m["id"]) is not None,
                              "load_seconds": round(self.load_seconds(m["id"]))})   # a first job's extra
                if m.get("qualities"):
                    # One clip's time per quality (a preview takes about a third of full quality).
                    items[-1]["quality_seconds"] = {q: round(self.eta_seconds(m["id"], q)) for q in m["qualities"]}
                if st["installed"]:
                    installed_ids.append(m["id"])
                elif st["installed"] is False:
                    missing_ids.append(m["id"])
                    for f in st["missing_files"]:
                        need[(f["folder"], f["name"])] = f.get("size_gb", 0)
            out[kind] = items
        out["selected"] = {"image": self._default_models("image"), "video": self._default_models("video")}
        info = self._install_info
        out["install"] = {
            "source": info.get("source"),        # comfyui | disk | demo | unknown
            "models_dirs": info.get("models_dirs", []),
            "comfy_install": info.get("comfy_install"),  # which ComfyUI folder on this Mac, if known
            "comfy_install_why": info.get("why"),
            "ambiguous_installs": info.get("ambiguous", []),
            "installed": installed_ids, "missing": missing_ids,
            "missing_download_gb": round(sum(need.values()), 1),  # shared files counted once
            "only_installed_models": bool(self.settings.get("only_installed_models", True)),
            # Plain-words notes for the UI, e.g. "there's no image step on this Mac yet".
            "notes": [self.no_models_message(k) for k in ("image", "video")
                      if inst is not None and not any(x["installed"] for x in out[k])],
            # Exactly one video model installed: every example clip uses it (the clips screen says so).
            "only_video_model": self._only_video_model(out["video"]) if inst is not None else None,
            # A heavy video model that is installed (in demo mode: known): offered as "Try the stronger
            # model", never used by itself.
            "stronger_video_model": self.stronger_video_model(out["video"]),
        }
        for kind in ("image", "video"):
            for m in out[kind]:
                m["tier"] = self.model_tier(m)
        # A heavy image model that is installed (in demo mode: known), offered as "Try the stronger model"
        # when no picture is approved; else the one that could be added, with its download size.
        strong = self.stronger_image_model()
        out["install"]["stronger_image_model"] = {"id": strong["id"], "name": strong["name"],
                                                  **self.image_time(strong)} if strong else None
        out["install"]["stronger_image_to_add"] = None if strong else self._stronger_to_add()
        out["install"]["heavy_image_seconds"] = round(self.heavy_image_limit())
        return out

    def quality_info(self, model: dict) -> dict:
        """Per quality (LTX 2.5: full, preview): label, what it makes, the time for one clip now and whether
        that time was measured on this Mac. Empty for models without qualities."""
        out = {}
        for q, info in (model.get("qualities") or {}).items():
            eta, timed = self.eta_seconds(model["id"], q), self._stats_for(model["id"], q) is not None
            lo, hi = self._scaled(model, info.get("est_range_seconds") or [eta, eta])
            out[q] = {"label": info.get("label", q), "what": info.get("what", ""), "eta_seconds": round(eta),
                      "range_seconds": None if timed else [round(lo), round(hi)], "timed": timed}
        return out

    def stronger_video_model(self, items: list[dict]) -> dict | None:
        m = next((x for x in items if tiers.is_heavy(x) and x.get("installed") is not False), None)
        if not m:
            return None
        clip = workflows.clip_seconds_for(m, self.clip_seconds())
        return {"id": m["id"], "name": m["name"], "short_name": m.get("short_name") or m["name"],
                "tagline": m.get("tagline"), "installed": m.get("installed"),
                "qualities": self.quality_info(m), "example_quality": m.get("example_quality"),
                "clip_seconds": clip, "max_seconds": m.get("max_seconds"),
                "clip_seconds_note": (f"{m.get('short_name') or m['name']} makes clips of at most {m['max_seconds']:g} "
                                      f"seconds on this Mac (6 seconds ran out of memory), so its clips are "
                                      f"{clip:g} seconds." if m.get("max_seconds") and clip < self.clip_seconds() else ""),
                "license": m.get("license"), "license_details": m.get("license_details") or [],
                "license_url": m.get("license_url"),
                "sound": "Its sound is left out of the clips and the exported video for now." if m.get("audio") is False else "",
                "min_free_gb": m.get("min_free_gb")}

    @staticmethod
    def _only_video_model(items: list[dict]) -> dict | None:
        """``{id, name, add_hint}`` when exactly one video model is installed, with where to add another."""
        have = [m for m in items if m["installed"]]
        if len(have) != 1:
            return None
        spare = [m for m in items if not m["installed"] and m.get("default")]
        pick = next((m for m in spare if m["id"] == "wan22_ti2v_5b"), None) or (spare[0] if spare else None)
        hint = ("To compare another video model, add one to your ComfyUI: python3 scripts/models_status.py lists "
                "the choices")
        if pick:
            size = f", about {pick['download_gb']:.1f} GB" if pick.get("download_gb") else ""
            hint += (f", then python3 scripts/download_models.py --models {pick['id']} adds {pick['name']}{size}")
        hint += ". Nothing downloads by itself."
        name = have[0]["name"]
        # "LTX-Video 2B (full)" -> "LTX-Video 2B" for the sentence on the clips screen.
        short = name.split(" (")[0].strip() or name
        return {"id": have[0]["id"], "name": name, "short_name": short, "add_hint": hint}

    def no_models_message(self, kind: str) -> str:
        """Plain words for "none of this kind is installed", naming the models to choose from."""
        inst = self.installed()
        choices = []
        for m in self.registry.list(kind):
            st = self._model_status(m, inst)
            if st["installed"]:
                continue
            bits = [f"~{st['download_gb']:.1f} GB" if st["missing_files"] else "files already there",
                    m.get("license", "licence unknown")]
            if m.get("custom_nodes") and st["custom_nodes_ok"] is not True:
                bits.append("also needs the ComfyUI-GGUF add-on")
            if not m.get("default"):
                bits.append("off by default")
            choices.append(f"{m['name']} ({m['id']}: {', '.join(bits)})")
        pick = ("Models to choose from: " + "; ".join(choices) + ". ") if choices else ""
        tail = ("Nothing is downloaded automatically; see the full list with python3 scripts/models_status.py, "
                "then python3 scripts/download_models.py --models <id>.")
        if kind == "image":
            return ("No image model is installed in your ComfyUI, so there's no image step on this Mac yet. "
                    "For now, add your own photo as the image for each shot and go straight to the clips. "
                    + pick + tail)
        return f"No {kind} model from the studio's list is installed in your ComfyUI. " + pick + tail

    def _default_models(self, kind: str) -> list[str]:
        """The models a round uses when none are named: quick ones only (tiers.py). A heavy model the
        person put in ``default_<kind>_models`` is left out too: it runs only when chosen for a round."""
        chosen = self.settings.get(f"default_{kind}_models")
        ids = list(chosen) if chosen else self.registry.defaults(kind)
        every = list(ids)
        ids = [i for i in ids if not self.is_heavy_model(self.registry.get(i))]
        if not self.settings.get("only_installed_models", True):
            return ids
        inst = self.installed()
        if inst is None:
            return ids

        def installed(mids):
            return [mid for mid in mids if (m := self.registry.get(mid)) and self._model_status(m, inst)["installed"]]
        keep = installed(ids)
        if not keep and kind == "image":
            # Only heavy image models installed (or chosen): they make the first round (with their time shown).
            keep = installed([i for i in every if self.is_heavy_model(self.registry.get(i))]) or \
                installed([m["id"] for m in self.registry.list("image") if self.is_heavy_model(m)])
        return keep

    def _resolve_models(self, kind: str, ids) -> list[dict]:
        explicit = bool(ids)
        ids = ids or self._default_models(kind)
        models = []
        for mid in ids:
            m = self.registry.get(mid)
            if not m or m["kind"] != kind:
                raise ProjectError(f"Unknown {kind} model: {mid}")
            models.append(m)
        if not models and not explicit and self.installed() is not None:
            raise ProjectError(self.no_models_message(kind))
        if not models:
            raise ProjectError(f"Choose at least one {kind} model.")
        return models

    @staticmethod
    def stats_key(model: dict | None, model_id: str, quality: str | None) -> str:
        """Where a model's measured times are kept: its id, or ``id:quality`` for a quality other than
        its default one (LTX 2.5 preview and full are timed apart)."""
        q = workflows.clip_quality(model or {}, quality)
        return model_id if not q or q == (model or {}).get("default_quality") else f"{model_id}:{q}"

    def _stats_for(self, model_id: str, quality: str | None = None) -> dict | None:
        return self.settings.model_stats.get(self.stats_key(self.registry.get(model_id), model_id, quality))

    def _scaled(self, model: dict, values):
        """Starting times of a model with qualities are for a 3 s clip: scaled to the clip length it makes."""
        if not model.get("qualities"):
            return list(values)
        k = workflows.clip_seconds_for(model, self.clip_seconds()) / 3.0
        return [v * k for v in values]

    def eta_seconds(self, model_id: str, quality: str | None = None) -> float:
        """One job's time with the model already loaded: the warm runs' average once there is one; with only
        cold runs (each one included loading the model) their average, so the time shown is never better
        than what was seen; else the model's starting time."""
        s = self._stats_for(model_id, quality)
        if s:
            return s["warm_avg_seconds"] if s.get("warm_runs") else s.get("cold_avg_seconds", s["avg_seconds"])
        return self._estimate(model_id, quality)

    def tier_seconds(self, model_id: str, quality: str | None = None) -> float:
        """The time that decides quick or heavy: warm runs only. A cold run includes loading the model from
        disk, so a quick model's slow first picture never makes it heavy; with only cold runs the model's
        starting time decides until a warm run is timed (task 06c review)."""
        s = self._stats_for(model_id, quality)
        if s and (s.get("warm_runs") or "cold_runs" not in s):
            return s.get("warm_avg_seconds", s["avg_seconds"])
        return self._estimate(model_id, quality)

    def load_seconds(self, model_id: str, quality: str | None = None) -> float:
        """How much longer a first (cold) job took than a warm one, when both were timed; else 0."""
        s = self._stats_for(model_id, quality)
        if not s or not s.get("warm_runs") or not s.get("cold_runs"):
            return 0.0
        return max(0.0, s["cold_avg_seconds"] - s["warm_avg_seconds"])

    def is_loaded(self, model_id: str) -> bool:
        """The worker's last job was this model and nothing was freed since (its next job is warm)."""
        return self._warm_model == model_id

    def _estimate(self, model_id: str, quality: str | None = None) -> float:
        m = self.registry.get(model_id) or {}
        q = workflows.clip_quality(m, quality)
        est = ((m.get("qualities") or {}).get(q) or {}).get("est_seconds") if q else None
        return self._scaled(m, [est or m.get("est_seconds", 60)])[0]

    def clip_eta(self, c: dict) -> float:
        return self.eta_seconds(c["model_id"], c.get("quality"))

    # -- director helpers ----------------------------------------------------
    def _references(self, brief: dict) -> list[dict]:
        out = []
        for rid in brief.get("reference_ids", []):
            r = self.refs.get(rid)
            if r:
                out.append(r.to_dict())
        logo = (brief.get("brand") or {}).get("logo_reference_id")
        if logo and logo not in brief.get("reference_ids", []):
            r = self.refs.get(logo)
            if r:
                out.append({**r.to_dict(), "role": "logo"})
        return out

    def _sendable_references(self, refs: list[dict]):
        """(reference, file path) for the references whose picture can go to the director: uploaded
        images and videos (a frame) whose file is there. Links and missing files are never sent."""
        for r in refs:
            if r.get("source") != "upload" or r.get("kind") not in ("image", "video"):
                continue
            ref = self.refs.get(r["id"])
            path = self.refs.path_for(ref) if ref else None
            if path and path.exists():
                yield r, path

    def _reference_images(self, refs: list[dict], limit: int = 6) -> list[tuple[str, bytes, str]]:
        images = []
        for r, path in self._sendable_references(refs):
            if len(images) >= limit:
                break
            label = f"Reference image ({r.get('role')}): {r.get('title')}" + (f" - {r['notes']}" if r.get("notes") else "")
            if r["kind"] == "image":
                conv = media.to_jpeg_for_vision(path)
                if conv:
                    images.append((label, conv[0], conv[1]))
            elif r["kind"] == "video":
                frame = media.video_frame_jpeg(path)
                if frame:
                    images.append((label.replace("Reference image", "Frame from reference video"), frame, "image/jpeg"))
        return images

    def _asset_for_vision(self, pid: str, c: dict) -> tuple[bytes, str] | None:
        if not c.get("file"):
            return None
        path = self.projects.asset_path(pid, c["file"])
        if c["kind"] == "video":
            if (c.get("media_type") or "").startswith("image/"):  # demo-mode GIF
                return media.to_jpeg_for_vision(path)
            frame = media.video_frame_jpeg(path, at=(c.get("duration") or 3) / 2)
            return (frame, "image/jpeg") if frame else None
        return media.to_jpeg_for_vision(path)

    REVIEW_FRAMES = 4   # frames of each clip the review sees, in order (start to end)

    def _clip_frames_for_vision(self, pid: str, c: dict, count: int = REVIEW_FRAMES) -> list[tuple[bytes, str, float]]:
        """Several frames of a finished clip, in order, for the review: ``[(jpeg, media type, seconds)]``.
        Falls back to the one middle frame (or the demo GIF) when frames can't be read."""
        if not c.get("file"):
            return []
        path = self.projects.asset_path(pid, c["file"])
        duration = c.get("duration") or media.duration_seconds(path) or 3.0
        frames = media.video_frames_jpeg(path, media.frame_times(duration, count))
        if len(frames) >= 2:
            return [(data, "image/jpeg", t) for data, t in frames]
        one = self._asset_for_vision(pid, c)
        return [(one[0], one[1], None)] if one else []

    def _record_usage(self, p: dict, director) -> None:
        u = getattr(director, "last_usage", None) or {}
        if not u.get("input_tokens") and not u.get("output_tokens"):
            return
        du = p["director_usage"]
        du["input_tokens"] += u.get("input_tokens", 0)
        du["output_tokens"] += u.get("output_tokens", 0)
        if u.get("cost_usd") is None or u.get("priced") is False:  # a model with no known price
            du["unpriced_calls"] = du.get("unpriced_calls", 0) + 1
        if u.get("cost_usd") is not None:  # an unpriced fallback counts the amount held for it
            du["cost_usd"] = round(du["cost_usd"] + u["cost_usd"], 5)
        du["calls"] += 1
        if u.get("plan"):
            # On the person's plan (the Claude CLI, the Codex CLI): counted as calls and tokens, never as spend.
            du["plan_calls"] = du.get("plan_calls", 0) + 1
            self.settings.record_plan_call(u, getattr(director, "name", "claude_cli"))
        # The month's spend (Settings) is counted by the director itself (budget.settle); a director
        # without the budget hook (tests, other providers) is counted here.
        elif getattr(director, "budget", None) is None:
            self.settings.add_usage(u.get("cost_usd") or 0.0)
        director.last_usage = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}

    def _run_director(self, pid: str, action: str, message: str, work, done, pending_id: str | None = None,
                      error_extra: dict | None = None, on_error=None, always=None) -> None:
        """Run ``work(director, project_snapshot)`` in a thread, then ``done(project, result)`` under lock.

        ``pending_id``: the ``p["pending"]`` item this call runs; it is removed when the call ends,
        and the next waiting item starts (see ``_advance``). ``on_error(project, message)`` runs under
        lock when the call fails, to record the failure somewhere that outlives ``last_error``.
        ``always(project)`` runs under lock however the call ended (done, failed, cancelled); it is not
        run when the director was busy and the call never started (that raises ProjectError)."""
        def start(p):
            if p.get("busy"):
                raise ProjectError(f"The director is busy ({p['busy']['message']}). Try again in a moment.")
            p["busy"] = {"action": action, "message": message, "started_at": now()}
            p["last_error"] = None
        self.projects.mutate(pid, start, persist=False)

        def drop_pending(p):
            if pending_id:
                p["pending"] = [x for x in p.get("pending", []) if x.get("id") != pending_id]

        stop = threading.Event()

        def run():
            director = None
            try:
                director = self.director(pid, wait=True)
                if hasattr(director, "cancel_event"):
                    director.cancel_event = stop          # a CLI director stops its process when this is set
                self._director_live[pid] = {"event": stop, "action": action, "pending_id": pending_id,
                                            **(error_extra or {})}
                snapshot = self.projects.get(pid)
                result = work(director, snapshot)

                def finish(p):
                    p["busy"] = None
                    self._record_usage(p, director)
                    name = getattr(director, "name", None)
                    if name in CLI_PROVIDERS and p.get("director_provider") != name and \
                            self.settings.get("director_provider", "auto") == "auto":
                        # Only while the setting is "auto": the video now uses this CLI director and
                        # "auto" keeps it (see make_director). A setting that names a provider already
                        # says which one to use, and the video's own choice is left as it is.
                        p["director_provider"] = name
                    drop_pending(p)
                    done(p, result)
                self.projects.mutate(pid, finish)
            except KeyError:
                return  # project deleted meanwhile
            except Exception as e:  # noqa: BLE001 - report every failure to the UI
                if not isinstance(e, (DirectorError, ProjectError, ComfyError)):
                    traceback.print_exc()

                reason = getattr(e, "reason", None)
                if reason == "cancelled" and self._stop:
                    return   # the app is closing: the call stays waiting and runs again after a restart

                def fail(p):
                    p["busy"] = None
                    if director is not None:
                        self._record_usage(p, director)
                    drop_pending(p)
                    if reason == "cancelled":
                        # Stopped on purpose (the work was cancelled): not a failure to show or record.
                        self.projects.log(p, f"Stopped the director ({action}): the work was cancelled.")
                        return
                    # Shown in the error notice. A failed call is never redone with the templates.
                    p["last_error"] = {"action": action, "message": str(e), "at": now(), **(error_extra or {})}
                    if reason:
                        # budget: stopped before sending, nothing was charged; plan_limit, not_signed_in,
                        # not_installed, offline, busy, timeout, bad_answer...: from a CLI director.
                        p["last_error"]["reason"] = reason
                    if getattr(e, "resets_at", None):
                        p["last_error"]["resets_at"] = e.resets_at
                    if getattr(director, "name", None):
                        p["last_error"]["provider"] = director.name      # which director failed
                    if on_error:
                        on_error(p, str(e))
                    self.projects.log(p, f"Director error ({action}): {e}")
                try:
                    self.projects.mutate(pid, fail)
                except KeyError:
                    pass

        def run_then_advance():
            try:
                run()
            finally:
                if always is not None and not (self._stop and stop.is_set()):
                    try:
                        self.projects.mutate(pid, always, persist=False)
                    except Exception:  # noqa: BLE001 - the project may be gone
                        pass
                if (self._director_live.get(pid) or {}).get("event") is stop:
                    self._director_live.pop(pid, None)
                self._advance(pid)  # the director is free again: start the next waiting item
                self._threads.discard(threading.current_thread())
        th = threading.Thread(target=run_then_advance, daemon=True, name=f"director-{action}")
        self._threads.add(th)
        th.start()

    # -- concepts ------------------------------------------------------------
    def clip_seconds(self) -> float:
        return float(self.settings.get("clip_seconds", 3.0))

    def generate_concepts(self, pid: str, count: int | None = None) -> dict:
        count = int(count or self.settings.get("concept_count", 3))
        clip = self.clip_seconds()

        src = {"name": "director", "model": None}

        def work(d, p):
            src.update(name=getattr(d, "name", "director"), model=(d.info() if hasattr(d, "info") else {}).get("model"))
            refs = self._references(p["brief"])
            shots = plan_shot_count(p["brief"], clip)
            return d.concepts(p["brief"], refs, self._reference_images(refs), count=count, shots=shots,
                              clip_seconds=clip)

        def done(p, result):
            concepts = []
            for c in (result or {}).get("concepts", [])[:count]:
                c = {**c, "id": new_id()}
                # Each concept's look (the logline is its idea): the starting point for its images.
                apply_look(c, fill_look({**c, "idea": c.get("idea") or c.get("logline")}, p["brief"]),
                           stage="start", source=src["name"], model=src["model"])
                concepts.append(c)
            if not concepts:
                raise DirectorError("The director returned no concepts.")
            p["concepts"] = concepts
            p["concept_id"] = None
            self.projects.log(p, f"Director proposed {len(concepts)} concepts.")
        self._run_director(pid, "concepts", "Developing creative concepts", work, done)
        return self.projects.get(pid)

    def select_concept(self, pid: str, concept_id: str) -> dict:
        def fn(p):
            c = next((c for c in p["concepts"] if c["id"] == concept_id), None)
            if not c:
                raise ProjectError("Unknown concept.")
            if p["concept_id"] == concept_id and p["shots"]:
                return
            t = p.get("theme") or {}
            if p.get("concept_id") and p["concept_id"] != concept_id and t.get("version"):
                # A theme belongs to its concept: the old one needs a new proposal for this concept.
                t["needs_proposal"] = True
                t["approved"] = None
                self.projects.log(p, "Concept changed: ask the director for a new theme for it.")
            if any(s["images"] for s in p["shots"]):
                # Keep generated work; just re-point the concept and add any missing shots.
                p["concept_id"] = concept_id
                return
            p["concept_id"] = concept_id
            by = "person" if c.get("by") == "person" else None
            p["shots"] = [new_shot(i, s.get("description", ""), s.get("camera", ""), by)
                          for i, s in enumerate(c.get("shots") or [{"description": c.get("logline", ""), "camera": ""}])]
            p["hero_shot_id"] = p["shots"][0]["id"] if p["shots"] else None
            self.projects.log(p, f"Concept chosen: {c.get('title')}.")
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def add_custom_concept(self, pid: str, data: dict) -> dict:
        def fn(p):
            c = {"id": new_id(), "title": str(data.get("title") or "My concept")[:120],
                 "logline": str(data.get("logline") or ""), "visual_style": str(data.get("visual_style") or ""),
                 "palette": list(data.get("palette") or []), "mood": str(data.get("mood") or ""),
                 "setting": str(data.get("setting") or ""), "why_it_works": "Written by you.", "by": "person",
                 "shots": [{"description": str(s.get("description", "")), "camera": str(s.get("camera", ""))}
                           for s in (data.get("shots") or []) if isinstance(s, dict)]
                 or [{"description": str(data.get("logline") or ""), "camera": ""}]}
            p["concepts"].append(c)
            return c
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def _concept(self, p: dict) -> dict | None:
        return next((c for c in p["concepts"] if c["id"] == p.get("concept_id")), None)

    def _shot_concept(self, p: dict, sid: str | None) -> dict | None:
        """The concept a shot's image and motion prompts are written from. Every shot after the hero
        follows the approved theme: its look as approved, plus lighting, camera style and the
        recurring people or objects. It is the version the person approved: an edit made since
        isn't used until it's approved too. The hero shot (and any shot before a theme is approved
        for this concept) gets the concept's look in force."""
        c = self._concept(p)
        hero = hero_shot(p)
        t = p.get("theme") or {}
        a = t.get("approved") or {}
        if c is None or not sid or (hero and hero["id"] == sid) or not a.get("theme") \
                or a.get("concept_id") != c["id"] or t.get("needs_proposal"):
            return c
        snap = a["theme"]
        out = copy.deepcopy(c)
        for k in LOOK_FIELDS:
            if snap.get(k):
                out[k] = copy.deepcopy(snap[k])
        for k in ("lighting", "camera_style", "recurring"):
            out[k] = copy.deepcopy(snap.get(k) or ([] if k == "recurring" else ""))
        return out

    def _shot(self, p: dict, sid: str) -> dict:
        s = next((s for s in p["shots"] if s["id"] == sid), None)
        if not s:
            raise ProjectError("Unknown shot.")
        return s

    # -- shots ---------------------------------------------------------------
    def add_shot(self, pid: str, data: dict) -> dict:
        def fn(p):
            if not p.get("concept_id"):
                raise ProjectError("Choose a concept first.")
            p["shots"].append(new_shot(len(p["shots"]), str(data.get("description") or ""), str(data.get("camera") or ""),
                                       "person"))
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def _theme_gate_open(self, p: dict) -> bool:
        """The theme doesn't hold the rest of the video back: not required, or approved."""
        return not p.get("theme_required", True) or theme_approved(p)

    def update_shot(self, pid: str, sid: str, data: dict) -> dict:
        def fn(p):
            s = self._shot(p, sid)
            if "index" in data:
                try:
                    to = max(0, min(len(p["shots"]) - 1, int(data["index"])))
                except (TypeError, ValueError):
                    raise ProjectError("index must be a whole number.")
                hero = hero_shot(p)
                if hero and not self._theme_gate_open(p) and (s is hero) != (to == 0):
                    raise ProjectError("The first shot stays first until the theme is approved: it is where the "
                                       "images and example clips are agreed. Approve the theme, then reorder.")
            for k in ("description", "camera"):
                if k in data:
                    s[k] = str(data[k] or "")
            if "description" in data:
                s["description_by"] = "person"     # the person's own words from now on
            if "things" in data:   # which of the video's things this shot shows (task 06f); None = from its words
                if data["things"] is None:
                    s.pop("things", None)
                else:
                    known = {x["id"] for x in ((p.get("things") or {}).get("items") or [])}
                    if not isinstance(data["things"], list) or any(i not in known for i in data["things"]):
                        raise ProjectError("things must be a list of the video's thing ids.")
                    s["things"] = list(dict.fromkeys(data["things"]))
            if "index" in data:  # reorder
                p["shots"].remove(s)
                p["shots"].insert(to, s)
                for i, sh in enumerate(p["shots"]):
                    sh["index"] = i
            for kind in ("image", "video"):
                if f"{kind}_prompts" in data and isinstance(data[f"{kind}_prompts"], dict):
                    for mid, pr in data[f"{kind}_prompts"].items():
                        if isinstance(pr, dict):
                            s[f"{kind}_prompts"].setdefault(mid, {}).update(
                                {k: str(v) for k, v in pr.items() if k in ("prompt", "negative_prompt", "motion_intensity")})
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def delete_shot(self, pid: str, sid: str) -> dict:
        def fn(p):
            s = self._shot(p, sid)
            if len(p["shots"]) == 1:
                raise ProjectError("A project needs at least one shot.")
            if s is hero_shot(p) and p.get("theme_required", True) and (
                    s["images"] or s["videos"] or (p.get("theme") or {}).get("version")):
                raise ProjectError("The first shot can't be deleted: the theme is agreed from its images and "
                                   "example clips, and the rest of the video is made from them"
                                   + (" (before and after the theme is approved)." if self._theme_gate_open(p) else "."))
            for c in s["images"] + s["videos"]:
                if c["status"] in ACTIVE:
                    self._cancel_candidate(p, c)
            p["shots"].remove(s)
            for i, sh in enumerate(p["shots"]):
                sh["index"] = i
            ((p.get("build") or {}).get("shots") or {}).pop(sid, None)
            p["pending"] = [x for x in p.get("pending", []) if x.get("running") or x.get("shot_id") != sid]
        self.projects.mutate(pid, fn)
        self._build_tick(pid)
        self._advance(pid)
        return self.projects.get(pid)

    # -- image round -----------------------------------------------------------
    def start_images(self, pid: str, sid: str, payload: dict | None = None) -> dict:
        """An image round. ``models``: the ones ticked (default: the remembered or default choice, quick ones
        only). Of the ticked models, only the quick ones run now; heavy ones wait for "Try the stronger model"
        unless no quick one is ticked (``first_round``). ``remember``: keep the ticked models for the next
        video. ``round_kind`` first | fixes | stronger, with ``notes`` for the director (image_rounds.py)."""
        payload = payload or {}
        kind = payload.get("round_kind") or "first"
        if kind not in ("first", "fixes", "stronger"):
            raise ProjectError("round_kind must be first, fixes or stronger.")
        named = payload.get("models")
        if named is not None and (not isinstance(named, list) or not all(isinstance(x, str) for x in named)):
            raise ProjectError("models must be a list of image model ids.")
        models = self._resolve_models("image", named)
        later = []
        if kind == "first" and named:
            split = self.first_round([m["id"] for m in models], payload)
            later = split["later_model_ids"]
            models = [m for m in models if m["id"] in split["model_ids"]]

        def remember():
            # Only once the round is accepted (project, shot and theme checked, the round queued or its
            # prompts on the way): a refused round never changes the next video's choice.
            if kind == "first" and named and payload.get("remember"):
                self.settings.update({"default_image_models": list(named)})
        notes = [str(x)[:600] for x in (payload.get("notes") or []) if str(x).strip()][:10]
        comment = str(payload.get("comment") or "")[:500]
        variations = self._variations(payload)
        given = payload.get("prompts") or {}
        init_ref = payload.get("init_reference_id")
        denoise = float(payload.get("denoise") or 0.65)
        if init_ref and not self.refs.get(init_ref):
            raise ProjectError("Unknown reference for the starting image.")
        p0 = self.projects.get(pid)
        if p0 is None:
            raise NotFound(pid)
        shot0 = self._shot(p0, sid)
        self._check_theme(p0, sid)
        reuse = bool(payload.get("reuse_prompts")) and not notes
        have = {m["id"]: given.get(m["id"]) or (shot0["image_prompts"].get(m["id"]) if reuse else None) for m in models}

        def enqueue(p, prompts):
            s = self._shot(p, sid)
            s.pop("image_round_waiting", None)
            s["image_prompts"].update(prompts)
            s["image_review"] = None
            r = self._new_round(s, kind, models, later, comment)
            new = []
            for m in models:
                pr = prompts.get(m["id"]) or {}
                for _ in range(variations):
                    c = new_candidate("image", m["id"], pr.get("prompt", ""), pr.get("negative_prompt", ""),
                                      init_reference_id=init_ref, denoise=denoise if init_ref else None,
                                      round_id=r["id"])
                    s["images"].append(c)
                    new.append(c["id"])
            r["candidate_ids"] = list(new)
            what = {"fixes": " with the review's fixes", "stronger": " with the stronger model"}.get(kind, "")
            self.projects.log(p, f"Queued {len(new)} images across {len(models)} models{what}."
                              + (f" Kept for later: {', '.join(self._model_label({'model_id': i}) for i in later)}." if later else ""))
            self._enqueue(pid, new)

        if all(v and v.get("prompt") for v in have.values()):
            self.projects.mutate(pid, lambda p: enqueue(p, have))
            remember()
            return self.projects.get(pid)

        def work(d, p):
            refs = self._references(p["brief"])
            s = self._shot(p, sid)
            if notes:   # "Try again with these fixes" / "Try the stronger model": what went wrong last time
                s = {**s, "fix_notes": notes}
            need = [m for m in models if not (have.get(m["id"]) or {}).get("prompt")]
            concept = self._shot_concept(p, sid)
            look = None
            if needs_look(concept):
                # No look yet (a new video's one-shot concept): the director plans it from the
                # description and writes the prompts that follow it, in the same call.
                res = d.plan_and_image_prompts(p["brief"], refs, concept, s, need, self._reference_images(refs))
                look = fill_look((res or {}).get("look"), p["brief"], concept)
            else:
                res = d.image_prompts(p["brief"], refs, concept, s, need, self._reference_images(refs))
            prompts = normalise_prompts(res, need)
            prompts.update({k: v for k, v in have.items() if v and v.get("prompt")})
            return {"prompts": prompts, "look": look, "concept_id": (concept or {}).get("id"),
                    "source": getattr(d, "name", "director"), "model": (d.info() if hasattr(d, "info") else {}).get("model")}

        def done(p, out):
            c = next((c for c in p["concepts"] if c["id"] == out["concept_id"]), None)
            if out["look"] and c is not None and needs_look(c):
                apply_look(c, out["look"], stage="start", source=out["source"], model=out["model"])
                self.projects.log(p, f"Director planned the look: {c['mood']}; {', '.join(c['palette'])}.")
            enqueue(p, out["prompts"])
        msg = "Planning the look and writing image prompts" if needs_look(self._concept(p0)) else \
            "Writing image prompts for each model"
        if kind == "stronger":
            msg = f"Writing the prompt for {models[0]['name']} from what went wrong"
        elif kind == "fixes":
            msg = "Rewriting the image prompts with the review's fixes"

        def failed(p, message):
            self._shot(p, sid).pop("image_round_waiting", None)

        def waiting(p):
            self._shot(p, sid)["image_round_waiting"] = kind
        if kind != "first":
            self.projects.mutate(pid, waiting, persist=False)
        try:
            self._run_director(pid, "image_prompts", msg, work, done, on_error=failed)
        except ProjectError:
            self.projects.mutate(pid, failed, persist=False)
            raise
        remember()
        return self.projects.get(pid)

    def add_own_image(self, pid: str, sid: str, reference_id: str) -> dict:
        """Use an uploaded photo as a candidate (e.g. a real product shot)."""
        ref = self.refs.get(reference_id)
        if not ref or ref.kind != "image" or ref.source != "upload":
            raise ProjectError("Pick an uploaded image reference.")
        src = self.refs.path_for(ref)

        def fn(p):
            s = self._shot(p, sid)
            c = new_candidate("image", "upload", ref.notes or ref.title, source="upload")
            name = f"{c['id']}{src.suffix.lower()}"
            (self.projects.assets_dir(pid) / name).write_bytes(src.read_bytes())
            size = media.image_size(src.read_bytes()[:65536]) or (None, None)
            c.update(status="done", progress=1.0, stage="done", file=name, media_type=ref.media_type,
                     width=size[0], height=size[1], finished_at=now(), title=ref.title)
            s["images"].append(c)
            self.projects.log(p, f"Added your image '{ref.title}' as a candidate.")
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def review(self, pid: str, sid: str, kind: str = "image") -> dict:
        if kind not in ("image", "video"):
            raise ProjectError("kind must be image or video.")

        def work(d, p):
            s = self._shot(p, sid)
            items = []
            # Scene pictures (task 06f) are reviewed among themselves, next to the approved things: an older
            # whole-idea picture in the same shot is not a scene and is not checked against them.
            scenes_only = kind == "image" and any(c.get("scene") and c["status"] == "done" for c in s["images"])
            for c in s[kind + "s"]:
                if c["status"] != "done" or (scenes_only and not c.get("scene")):
                    continue
                m = self.registry.get(c["model_id"]) or {"name": c["model_id"]}
                if kind == "video":
                    # Several frames in order, so the review can judge the movement, not one still.
                    frames = self._clip_frames_for_vision(pid, c)
                    if frames:
                        mc = c.get("motion_check") or {}
                        label = m["name"] + (f"; measured movement {mc['movement']:g} of 255"
                                             + (", barely moves" if mc.get("barely_moves") else "")
                                             if mc.get("movement") is not None else "")
                        items.append((c["id"], frames, "image/jpeg", label))
                    continue
                v = self._asset_for_vision(pid, c)
                if v:
                    items.append((c["id"], v[0], v[1], m["name"]))
            if len(items) < 2:
                raise ProjectError(f"Need at least two finished {kind}s to compare.")
            args = (p["brief"], self._references(p["brief"]), self._shot_concept(p, sid), s,
                    items[:REVIEW_IMAGES if kind == "image" else REVIEW_CLIPS], kind)
            things = self._scene_things_for_vision(pid, p, s) if kind == "image" else []
            return d.review(*args, things=things) if things else d.review(*args)

        def done(p, result):
            s = self._shot(p, sid)
            by_id = {r["candidate_id"]: r for r in (result or {}).get("reviews", [])}
            for c in s[kind + "s"]:
                if c["id"] in by_id:
                    r = by_id[c["id"]]
                    c["review"] = {"score": r.get("score"), "strengths": r.get("strengths"), "issues": r.get("issues"),
                                   "pick": c["id"] == result.get("pick_id")}
            s[f"{kind}_review"] = {"pick_id": result.get("pick_id"), "summary": result.get("summary"), "at": now()}
            names = {x["id"]: x["name"] for x in ((p.get("things") or {}).get("items") or [])}
            for chk in (result or {}).get("thing_checks") or []:
                c = next((x for x in s["images"] if x["id"] == chk.get("candidate_id")), None) if kind == "image" else None
                tid = chk.get("thing_id")
                # Only scene pictures are checked, only for the things they were made from, once per thing.
                if c is None or not c.get("scene") or tid not in names or "review" not in c:
                    continue
                if c.get("thing_ids") and tid not in c["thing_ids"]:
                    continue
                if any(x["thing_id"] == tid for x in c["review"].get("things", [])):
                    continue
                # One plain line per thing that doesn't match its approved picture.
                c["review"].setdefault("things", []).append({
                    "thing_id": chk["thing_id"], "name": names[chk["thing_id"]], "matches": bool(chk.get("matches")),
                    "problem": None if chk.get("matches") else (" ".join(str(chk.get("problem") or "").split())[:200]
                                                                 or "It doesn't match the approved picture.")})
            if kind == "image" and result.get("main_flaw"):
                s["image_review"]["main_flaw"] = str(result["main_flaw"])[:300]
            self.projects.log(p, f"Director reviewed the {kind}s.")
        self._run_director(pid, f"review_{kind}s", f"Reviewing the {kind}s", work, done)
        return self.projects.get(pid)

    def _scene_things_for_vision(self, pid: str, p: dict, s: dict) -> list:
        """The approved picture of each thing in the shot's scene pictures (task 06f), for the review."""
        if not any(c.get("scene") for c in s["images"]):
            return []
        out = []
        for x in ThingsMixin.approved_things(p):
            _, c = find_candidate(p, x["approved_id"])
            v = self._asset_for_vision(pid, c) if c else None
            if v:
                out.append((x["id"], x["name"], x["description"], v[0], v[1]))
        return out

    # -- candidate actions -------------------------------------------------------
    def select(self, pid: str, cid: str) -> dict:
        def fn(p):
            s, c = find_candidate(p, cid)
            if not c:
                raise ProjectError("Unknown candidate.")
            if c["status"] != "done":
                raise ProjectError("That one hasn't finished yet.")
            if s is p.get("things"):
                raise ProjectError("A thing's picture is approved, not picked: press Choose one.")
            if c["kind"] == "image":
                if s["chosen_image_id"] != cid:
                    s["chosen_image_id"] = cid
                    s["chosen_video_id"] = None
            else:
                s["chosen_video_id"] = cid
            self.projects.log(p, f"Picked {c['kind']} from {c['model_id']} for shot {s['index'] + 1}.")
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def unselect(self, pid: str, sid: str, kind: str) -> dict:
        def fn(p):
            s = self._shot(p, sid)
            if kind == "image":
                s["chosen_image_id"] = None
            s["chosen_video_id"] = None
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def favorite(self, pid: str, cid: str, value: bool = True) -> dict:
        """Older route: same as approve, but a clip's approval doesn't change the picked clip."""
        def fn(p):
            _, c = find_candidate(p, cid)
            if not c:
                raise ProjectError("Unknown candidate.")
            c["favorite"] = bool(value)
            c["approval"] = "approved" if value else (None if c.get("approval") == "approved" else c.get("approval"))
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    # -- approvals (images and clips) --------------------------------------------
    @staticmethod
    def _choose_clip(s: dict, v: dict) -> None:
        """Make ``v`` the shot's picked clip and its (still usable) image the picked image."""
        s["chosen_video_id"] = v["id"]
        src = next((c for c in s["images"] if c["id"] == v.get("source_image_id")), None)
        if src and src["status"] == "done" and not is_rejected(src):
            s["chosen_image_id"] = src["id"]

    def _unchoose_clip(self, s: dict, cid: str) -> None:
        """``cid`` is no longer approved: if it was the picked clip, pick the newest other approved one."""
        if s.get("chosen_video_id") != cid:
            return
        s["chosen_video_id"] = None
        others = [v for v in s["videos"] if v["id"] != cid and v.get("approval") == "approved" and v["status"] == "done"]
        if others:
            self._choose_clip(s, others[-1])

    def approve(self, pid: str, cid: str, approved: bool = True) -> dict:
        """Approve (or un-approve) an image or clip. Several can be approved. Approving a clip also
        makes it the shot's picked clip; un-approving the picked clip picks the newest other approved one."""
        def fn(p):
            s, c = find_candidate(p, cid)
            if not c:
                raise ProjectError("Unknown candidate.")
            if approved and c["status"] != "done":
                raise ProjectError("That one hasn't finished yet.")
            if not approved and is_rejected(c):
                return  # un-approving a rejected one leaves it rejected
            c["approval"] = "approved" if approved else None
            c["favorite"] = bool(approved)
            if c["kind"] == "video":
                if approved:
                    self._choose_clip(s, c)
                else:
                    self._unchoose_clip(s, cid)
            what = "clip" if c["kind"] == "video" else "image"
            self.projects.log(p, f"{'Approved' if approved else 'Un-approved'} the {self._model_label(c)} {what}.")
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def reject(self, pid: str, cid: str, rejected: bool = True, reason: str | None = None) -> dict:
        """Reject an image or clip (kept on disk, left out of new rounds), or undo that. Queued or
        running work is cancelled. A rejected image gets no more clips; its finished clips are kept.
        ``reason``: the person's words on what is wrong (optional), passed to the director by "Try again
        with these fixes" and "Try the stronger model"."""
        reason = " ".join(str(reason or "").split())[:MAX_CHANGE_TEXT]

        def fn(p):
            s, c = find_candidate(p, cid)
            if not c:
                raise ProjectError("Unknown candidate.")
            if not rejected:
                if c.get("approval") == "rejected":
                    c["approval"] = None
                    if c.get("thing_id"):
                        self._thing_rejected(p, c, False)   # Undo gives the approval back
                return
            if c["status"] in ACTIVE:
                self._cancel_candidate(p, c)
            c["approval"], c["favorite"] = "rejected", False
            if reason:
                c["reject_reason"] = reason
            if c.get("thing_id"):
                self._thing_rejected(p, c, True)
            if c["kind"] == "image":
                if s.get("chosen_image_id") == cid:
                    s["chosen_image_id"] = None
                p["pending"] = [x for x in p.get("pending", [])
                                if x.get("running") or not (x.get("t") == "clips" and x.get("image_id") == cid)]
            else:
                self._unchoose_clip(s, cid)
            p["pending"] = [x for x in p.get("pending", [])
                            if x.get("running") or not (x.get("t") == "changes" and x.get("candidate_id") == cid)]
            what = "clip" if c["kind"] == "video" else "image"
            self.projects.log(p, f"Rejected the {self._model_label(c)} {what}.")
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def _model_label(self, c: dict) -> str:
        if c.get("model_id") == "upload":
            return "uploaded"
        return (self.registry.get(c.get("model_id")) or {}).get("name") or str(c.get("model_id"))

    def regenerate(self, pid: str, cid: str, payload: dict | None = None, pending_id: str | None = None) -> dict:
        """Re-run a candidate. Optional: new prompt/negative/seed, or ``feedback`` for the director."""
        payload = payload or {}
        asked_at = time.time()
        p0 = self.projects.get(pid)
        if p0 is None:
            raise NotFound(pid)
        s0, c0 = find_candidate(p0, cid)
        if not c0 or c0.get("source") == "upload":
            raise ProjectError("That candidate can't be regenerated.")
        count = max(1, min(6, int(payload.get("count") or 1)))
        keep_seed = payload.get("seed") == "same"
        quality = payload.get("quality")
        if quality is not None:
            model0 = self.registry.get(c0["model_id"]) or {}
            if not model0.get("qualities") or quality not in model0["qualities"]:
                raise ProjectError(f"{model0.get('name', c0['model_id'])} has no {quality} quality.")
            if quality != c0.get("quality") and any(
                    v.get("quality_of") == cid and v.get("quality") == quality and v["status"] == "done"
                    and not is_rejected(v) for v in s0.get("videos", [])):
                raise ProjectError(f"This take already has a finished {quality}-quality version.")

        def enqueue(p, pr):
            s, c = find_candidate(p, cid)
            if not c:
                raise ProjectError("Unknown candidate.")
            if c["kind"] == "video" and p.get("clips_cancelled_ts", 0) > asked_at:
                return  # "Cancel clips" was pressed while the director reworked this prompt
            new = []
            for i in range(count):
                seed = c["seed"] if keep_seed and i == 0 else (
                    int(payload["seed"]) if isinstance(payload.get("seed"), int) and i == 0 else None)
                keep = ("init_reference_id", "init_image_id", "denoise", "motion_intensity", "source_image_id",
                        "quality", "thing_id", "thing_ids", "reference_image_ids", "scene")
                if not payload.get("feedback"):
                    keep += ("motion_summary", "take", "params")   # the same take again (e.g. after a failure)
                extra = {k: c.get(k) for k in keep if c.get(k) is not None}
                if quality:
                    extra["quality"] = quality       # "Make it full quality": the same take, both stages
                    if quality != c.get("quality"):
                        extra["quality_of"] = c["id"]
                n = new_candidate(c["kind"], c["model_id"], pr["prompt"], pr.get("negative_prompt", ""), seed,
                                  parent_id=c["id"], **extra)
                if pr.get("motion_intensity"):
                    n["motion_intensity"] = pr["motion_intensity"]
                if payload.get("feedback") and not payload.get("more_movement"):
                    # The person's words that made this one (used again if it is rejected: image_rounds.py).
                    n["feedback"] = str(payload["feedback"])[:MAX_CHANGE_TEXT]
                if isinstance(pr.get("take"), int):
                    # The offline director's next movement: the new clip keeps which one it is, so the next
                    # "Try again with more movement" moves on to another one instead of repeating it.
                    n["take"] = pr["take"]
                if c["kind"] == "video" and payload.get("more_movement"):
                    n["more_movement"] = True
                    if not pr.get("motion_intensity"):
                        n["motion_intensity"] = "high"     # SVD has no text: its motion bucket goes up
                    n["motion_summary"] = pr.get("summary") or "More movement"
                s[c["kind"] + "s"].append(n)
                new.append(n["id"])
            if pr.get("note"):
                self.projects.log(p, f"Director: {pr['note']}")
            self._enqueue(pid, new)

        if payload.get("feedback"):
            model = self.registry.get(c0["model_id"]) or {"name": c0["model_id"], "prompt_style": "natural"}

            def work(d, p):
                s, c = find_candidate(p, cid)
                concept = self._shot_concept(p, (s or {}).get("id"))
                if c["kind"] == "video" and payload.get("more_movement") and isinstance(d, OfflineDirector):
                    # The templates can't rewrite a prompt: take the next of their movements instead.
                    t = int(c.get("take") or 0) + 1
                    res = normalise_video_prompts(
                        d.video_prompts(p["brief"], self._references(p["brief"]), concept, s, [model], None,
                                        self.clip_seconds(), takes={model["id"]: t + 1}), [model], {model["id"]: t + 1})
                    pr = res[model["id"]][t]
                    return {**pr, "take": t, "note": "Used another of the offline director's movements."}
                img = self._asset_for_vision(pid, c) if c.get("status") == "done" else None
                res = d.refine(p["brief"], model, c["kind"], c["prompt"], c.get("negative_prompt"),
                               str(payload["feedback"]), img, concept=concept)
                neg = res.get("negative_prompt", "")
                if c["kind"] == "video":   # never a negative prompt that bans movement, unless asked for stillness
                    neg = motion.clean_negative(neg, motion.wants_still(p["brief"], s, self._references(p["brief"])))
                return {"prompt": res.get("prompt") or c["prompt"], "negative_prompt": neg, "note": res.get("note")}
            self._run_director(pid, "refine", "Reworking the prompt from your feedback", work, enqueue,
                               pending_id=pending_id, error_extra={"candidate_id": cid})
            return self.projects.get(pid)

        pr = {"prompt": payload.get("prompt", c0["prompt"]),
              "negative_prompt": payload.get("negative_prompt", c0.get("negative_prompt", "")),
              "motion_intensity": payload.get("motion_intensity")}
        self.projects.mutate(pid, lambda p: enqueue(p, pr))
        return self.projects.get(pid)

    def upscale(self, pid: str, cid: str) -> dict:
        m = (self.registry.list("upscale") or [None])[0]
        if not m:
            raise ProjectError("No upscale model configured.")

        def fn(p):
            s, c = find_candidate(p, cid)
            if not c or c["kind"] != "image" or c["status"] != "done":
                raise ProjectError("Pick a finished image to upscale.")
            n = new_candidate("image", m["id"], c["prompt"], c.get("negative_prompt", ""), c["seed"],
                              parent_id=c["id"], upscale_of=c["id"])
            s["images"].append(n)
            self._enqueue(pid, [n["id"]])
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def cancel(self, pid: str, cid: str) -> dict:
        def fn(p):
            _, c = find_candidate(p, cid)
            if not c:
                raise ProjectError("Unknown candidate.")
            self._cancel_candidate(p, c)
            return c.get("build_id")
        if self.projects.mutate(pid, fn):
            self._build_tick(pid)   # a build shot cancelled by hand is a failed shot to retry
            self._advance(pid)
        return self.projects.get(pid)

    def _cancel_candidate(self, p: dict, c: dict) -> None:
        with self._qcond:
            key = (p["id"], c["id"])
            if key in self._queue:
                self._queue.remove(key)
                c.update(status="cancelled", stage="cancelled", finished_at=now())
            elif self._running == key:
                self._cancel.add(c["id"])
                c["stage"] = "cancelling"

    def delete_candidate(self, pid: str, cid: str) -> dict:
        def fn(p):
            s, c = find_candidate(p, cid)
            if not c:
                raise ProjectError("Unknown candidate.")
            if c["status"] in ACTIVE:
                self._cancel_candidate(p, c)
                if c["status"] in ACTIVE:
                    raise ProjectError("It's generating right now; cancel it first.")
            s[c["kind"] + "s"].remove(c)
            p["pending"] = [x for x in p.get("pending", []) if x.get("running")
                            or (x.get("candidate_id") != cid and x.get("image_id") != cid)]
            if s.get("chosen_image_id") == cid:   # the things group has no picked image (task 06f)
                s["chosen_image_id"] = s["chosen_video_id"] = None
            if s.get("chosen_video_id") == cid:
                s["chosen_video_id"] = None
            if c.get("thing_id"):
                self._thing_rejected(p, c, True)   # its approval goes with it
            if c.get("file"):
                path = self.projects.asset_path(pid, c["file"])
                if path and path.exists():
                    path.unlink()
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    # -- video round -------------------------------------------------------------
    def start_videos(self, pid: str, sid: str, payload: dict | None = None) -> dict:
        payload = payload or {}
        models = self._resolve_models("video", payload.get("models"))
        given = payload.get("prompts") or {}
        p0 = self.projects.get(pid)
        if p0 is None:
            raise NotFound(pid)
        s0 = self._shot(p0, sid)
        self._check_theme(p0, sid)
        image_id = s0.get("chosen_image_id")
        if not image_id:
            raise ProjectError("Pick the image for this shot first.")
        reuse = bool(payload.get("reuse_prompts"))
        have = {m["id"]: given.get(m["id"]) or (s0["video_prompts"].get(m["id"]) if reuse else None) for m in models}
        variations = max(1, min(4, int(payload.get("variations") or 1)))

        def enqueue(p, prompts):
            s = self._shot(p, sid)
            s["video_prompts"].update(prompts)
            s["video_review"] = None
            new = []
            for m in models:
                pr = prompts.get(m["id"]) or {}
                for _ in range(variations):
                    c = new_candidate("video", m["id"], pr.get("prompt", ""), pr.get("negative_prompt", ""),
                                      source_image_id=image_id, motion_intensity=pr.get("motion_intensity") or "medium",
                                      motion_summary=pr.get("summary") or "")
                    s["videos"].append(c)
                    new.append(c["id"])
            self.projects.log(p, f"Queued {len(new)} clips across {len(models)} video models.")
            self._enqueue(pid, new)

        def has_prompt(m, v):
            return v is not None and (v.get("prompt") or m.get("prompt_style") == "none")

        if all(has_prompt(m, have[m["id"]]) for m in models):
            self.projects.mutate(pid, lambda p: enqueue(p, have))
            return self.projects.get(pid)

        def work(d, p):
            s = self._shot(p, sid)
            _, still_c = find_candidate(p, image_id)
            still = self._asset_for_vision(pid, still_c) if still_c else None
            need = [m for m in models if not has_prompt(m, have[m["id"]])]
            prompts = first_takes(self._motion_prompts(d, p, sid, need, still, {m["id"]: 1 for m in need}))
            prompts.update({k: v for k, v in have.items() if v is not None and (v.get("prompt") or k not in prompts)})
            return prompts
        self._run_director(pid, "video_prompts", "Directing the motion for each video model", work, enqueue)
        return self.projects.get(pid)

    # -- exploration round -----------------------------------------------------------
    def explore(self, pid: str, payload: dict | None = None) -> dict:
        """Start the exploration round: images of the idea from several image models, on the hero
        (first) shot, before the full shot list. With no concept yet, the description becomes a
        one-shot concept of its own; with several concepts, one must be chosen first."""
        payload = payload or {}
        p = self.projects.get(pid)
        if p is None:
            raise NotFound(pid)
        if not p.get("concept_id"):
            if len(p["concepts"]) > 1:
                raise ProjectError("This video has more than one concept. Choose the one to explore first.")
            if not p["concepts"]:
                desc = p["brief"].get("description") or p["brief"].get("product") or p["name"]
                p = self.add_custom_concept(pid, {"title": p["name"], "logline": desc,
                                                  "shots": [{"description": desc, "camera": ""}]})
            p = self.select_concept(pid, p["concepts"][-1]["id"])
        if not p["shots"]:
            p = self.select_concept(pid, p["concept_id"])
        shot = hero_shot(p)
        body = {k: payload[k] for k in ("models", "variations", "prompts", "reuse_prompts") if payload.get(k)}
        return self.start_images(pid, shot["id"], body)

    # -- example clips from approved images -----------------------------------------
    def _hero(self, p: dict) -> dict:
        if not p.get("shots"):
            raise ProjectError("This video has no images yet.")
        return hero_shot(p)

    @staticmethod
    def _clip_slots(image_ids: list[str], models: list[dict], per_image: int) -> list[dict]:
        """Which model makes each clip. Models take turns across the whole round, so clips spread over
        every video model; ``take`` counts how often a model was already used for the same image."""
        slots, turn = [], 0
        for image_id in image_ids:
            used: dict[str, int] = {}
            for _ in range(per_image):
                m = models[turn % len(models)]
                turn += 1
                slots.append({"image_id": image_id, "model_id": m["id"], "take": used.get(m["id"], 0)})
                used[m["id"]] = used.get(m["id"], 0) + 1
        return slots

    @staticmethod
    def _takes(slots: list[dict]) -> dict[str, int]:
        """How many takes of each model a set of slots (one image's) asks for."""
        out: dict[str, int] = {}
        for x in slots:
            out[x["model_id"]] = max(out.get(x["model_id"], 0), int(x.get("take") or 0) + 1)
        return out

    def _motion_prompts(self, d, snap, sid: str, models: list[dict], still, takes: dict[str, int]) -> dict:
        """One director call for every take of one image: ``{model_id: [take 0, take 1, ...]}``. Takes
        the director leaves out (or repeats word for word) come from the offline director's movements."""
        shot = self._shot(snap, sid)
        brief, refs, concept = snap["brief"], self._references(snap["brief"]), self._shot_concept(snap, sid)
        still_scene = motion.wants_still(brief, shot, refs)
        res = d.video_prompts(brief, refs, concept, shot, models, still, clip_seconds=self.clip_seconds(), takes=takes)
        spare = None if isinstance(d, OfflineDirector) else \
            OfflineDirector().video_prompts(brief, refs, concept, shot, models, None, self.clip_seconds(), takes=takes)
        return normalise_video_prompts(res, models, takes, still=still_scene, fallback=spare)

    @staticmethod
    def _round_models(p: dict, round_id: str | None) -> set:
        r = next((r for r in p.get("clip_rounds", []) if r["id"] == round_id), None)
        return set((r or {}).get("model_ids") or [])

    def _images_needing_clips(self, p: dict, model_ids: set | None = None) -> list[str]:
        """Approved, finished images of the hero shot without a clip (finished or on its way) and not
        already waiting for one. An image whose clips all failed or were cancelled gets new ones.
        ``model_ids`` (a round of the stronger model): only clips of those models count, so an image
        with LTX-Video 2B clips still gets its first LTX 2.5 clip."""
        s = self._hero(p)
        waiting = {x.get("image_id") for x in p.get("pending", []) if x.get("t") == "clips"
                   and (model_ids is None or self._round_models(p, x.get("round_id")) & model_ids)}
        out = []
        for c in s["images"]:
            if c.get("approval") != "approved" or c["status"] != "done" or c["id"] in waiting:
                continue
            made = [v for v in s["videos"] if v.get("source_image_id") == c["id"]
                    and v["status"] not in ("failed", "cancelled") and not is_rejected(v)
                    and (model_ids is None or v.get("model_id") in model_ids)]
            if not made:
                out.append(c["id"])
        return out

    def _images_in_progress(self, p: dict, model_ids: set | None = None) -> set[str]:
        """Images with clip work on its way: waiting for (or in) their director turn, or with clips
        from a round still queued or running. Asking for clips from these again would duplicate them.
        ``model_ids``: only work of those models counts (the stronger model next to LTX-Video 2B)."""
        busy = {x.get("image_id") for x in p.get("pending", []) if x.get("t") == "clips"
                and (model_ids is None or self._round_models(p, x.get("round_id")) & model_ids)}
        for s in p.get("shots", []):
            busy |= {v.get("source_image_id") for v in s.get("videos", [])
                     if v.get("round_id") and v["status"] in ACTIVE
                     and (model_ids is None or v.get("model_id") in model_ids)}
        busy.discard(None)
        return busy

    def _round_video_models(self, p: dict, payload: dict) -> list[dict]:
        """The video models of a clip round. Named in the request: as named, heavy ones included (the
        person chose them, with the time shown first). Otherwise the video's own choice or the defaults,
        quick ones only: a heavy model never makes example clips by itself (tiers.py)."""
        if payload.get("models"):
            return self._resolve_models("video", payload["models"])
        own = [m for m in ((p.get("options") or {}).get("video_models") or [])
               if not tiers.is_heavy(self.registry.get(m))]
        return self._resolve_models("video", own or None)

    def _round_quality(self, models: list[dict], payload: dict) -> str | None:
        """The quality of a round's clips of a model with qualities (LTX 2.5): the one asked for, else its
        example quality (the preview: enough to judge the movement, in about a third of the time).
        Assumes a round has at most one model with qualities (only LTX 2.5 has them): the first one's
        quality is the round's. A second such model would need a quality per model."""
        q = payload.get("quality")
        if q is not None and q not in workflows.QUALITIES:
            raise ProjectError(f"quality must be one of: {', '.join(workflows.QUALITIES)}.")
        with_q = [m for m in models if m.get("qualities")]
        if not with_q:
            return None
        return workflows.clip_quality(with_q[0], q or with_q[0].get("example_quality"))

    def clip_plan(self, pid: str, payload: dict | None = None) -> dict:
        """How many example clips a round would make, with which models, and how long it should take
        (jobs run one at a time on the Mac, after whatever is already queued). Changes nothing."""
        payload = payload or {}
        p = self.projects.get(pid)
        if p is None:
            raise NotFound(pid)
        s = self._hero(p)
        ids = payload.get("image_ids")
        if isinstance(ids, str):
            ids = [i for i in ids.split(",") if i]
        if ids:
            if not isinstance(ids, list):
                raise ProjectError("image_ids must be a list.")
            for iid in ids:
                c = next((c for c in s["images"] if c["id"] == iid), None)
                if not c or c["status"] != "done":
                    raise ProjectError("Pick finished images for the clips.")
                if is_rejected(c):
                    raise ProjectError("That image was rejected; approve it again to make clips from it.")
            ids = list(dict.fromkeys(ids))
        models = self._round_video_models(p, payload)
        heavy = {m["id"] for m in models if tiers.is_heavy(m)}
        skipped = []
        if not ids:
            ids = self._images_needing_clips(p, heavy or None)
        else:
            # Already on their way. For a round of the stronger model only its own work counts: an image
            # busy with LTX-Video 2B clips can still get its LTX 2.5 clip.
            busy = self._images_in_progress(p, heavy or None)
            skipped = [i for i in ids if i in busy]
            ids = [i for i in ids if i not in busy]
            if heavy:
                # A finished clip of the stronger model is enough (each takes about an hour): "Try the
                # stronger model" doesn't make it again. One that failed, was cancelled or rejected doesn't count.
                have = {v.get("source_image_id") for v in s["videos"] if v.get("model_id") in heavy
                        and v["status"] not in ("failed", "cancelled") and not is_rejected(v)}
                ids = [i for i in ids if i not in have]
        quality = self._round_quality(models, payload)
        try:
            # The stronger model makes one clip per image unless asked for more (each takes about an hour).
            per = int(payload.get("clips_per_image") or (1 if heavy else self.settings.get("clips_per_image", 2)))
        except (TypeError, ValueError):
            raise ProjectError("clips_per_image must be a number.")
        per = max(1, min(MAX_CLIPS_PER_IMAGE, per))
        slots = self._clip_slots(ids, models, per)
        q_of = {m["id"]: quality if m.get("qualities") else None for m in models}
        work = sum(self.eta_seconds(x["model_id"], q_of[x["model_id"]]) for x in slots)
        ahead = self.queue()["total_eta_seconds"]
        by_model = {m["id"]: sum(x["model_id"] == m["id"] for x in slots) for m in models}
        lines = []
        for m in models:
            q = q_of[m["id"]]
            timed = self._stats_for(m["id"], q) is not None
            row = {"id": m["id"], "name": m["name"], "clips": by_model[m["id"]], "tier": tiers.tier(m),
                   "eta_seconds": round(self.eta_seconds(m["id"], q)), "timed": timed,
                   "clip_seconds": workflows.clip_seconds_for(m, self.clip_seconds())}
            if q:
                info = self.quality_info(m)[q]
                row.update(quality=q, quality_label=info["label"], range_seconds=info["range_seconds"])
            if tiers.is_heavy(m):
                row.update(license=m.get("license"), min_free_gb=m.get("min_free_gb"))
            lines.append(row)
        return {"shot_id": s["id"], "image_ids": ids, "skipped_image_ids": skipped,
                "clips_per_image": per, "clip_count": len(slots),
                "clip_seconds": self.clip_seconds(), "quality": quality, "heavy": bool(heavy),
                "models": lines,
                "estimate_seconds": round(work), "queue_ahead_seconds": round(ahead),
                "finishes_in_seconds": round(work + ahead), "one_at_a_time": True, "slots": slots}

    def start_clips(self, pid: str, payload: dict | None = None) -> dict:
        """Start an example-clip round from approved images (default: those without clips yet). The
        server keeps the round going: the director writes each image's motion prompts in turn (when it
        is free), then the clips join the GPU queue. Works with the page closed and after a restart."""
        plan = self.clip_plan(pid, payload)
        if not plan["image_ids"]:
            if plan["skipped_image_ids"]:
                return self.projects.get(pid)  # already on their way (second click, second tab, retry)
            raise ProjectError("Approve at least one image without clips first.")

        heavy = {m["id"] for m in plan["models"] if m.get("tier") == tiers.HEAVY} or None
        q_of = {m["id"]: m.get("quality") for m in plan["models"]}

        def fn(p):
            # Another request may have started clips for some of these since the plan was made.
            busy = self._images_in_progress(p, heavy)
            if any(i in busy for i in plan["image_ids"]):
                plan["image_ids"] = [i for i in plan["image_ids"] if i not in busy]
                plan["slots"] = [x for x in plan["slots"] if x["image_id"] not in busy]
                plan["clip_count"] = len(plan["slots"])
                plan["estimate_seconds"] = round(sum(self.eta_seconds(x["model_id"], q_of.get(x["model_id"]))
                                                     for x in plan["slots"]))
                plan["finishes_in_seconds"] = plan["estimate_seconds"] + plan["queue_ahead_seconds"]
            if not plan["image_ids"]:
                return
            # Asking again for an image whose director call failed clears that failure on older rounds.
            for old in p.get("clip_rounds", []):
                for iid in plan["image_ids"]:
                    (old.get("failures") or {}).pop(iid, None)
            r = {"id": new_id(), "shot_id": plan["shot_id"], "created_at": now(), "status": "active",
                 "image_ids": plan["image_ids"], "clips_per_image": plan["clips_per_image"],
                 "model_ids": [m["id"] for m in plan["models"]], "slots": plan["slots"],
                 "clip_count": plan["clip_count"], "estimate_seconds": plan["estimate_seconds"],
                 "finishes_in_seconds": plan["finishes_in_seconds"], "candidate_ids": [], "failures": {},
                 "quality": plan.get("quality"), "heavy": bool(heavy)}
            p.setdefault("clip_rounds", []).append(r)
            for iid in plan["image_ids"]:
                p.setdefault("pending", []).append({"id": new_id(), "t": "clips", "image_id": iid, "round_id": r["id"],
                                                    "created_at": now(), "running": False})
            self.projects.log(p, f"Planned {plan['clip_count']} example clips from {len(plan['image_ids'])} approved "
                                 f"images (about {round(plan['estimate_seconds'] / 60)} min of work).")
        self.projects.mutate(pid, fn)
        self._advance(pid)
        return self.projects.get(pid)

    def request_changes(self, pid: str, cid: str, text: str, more_movement: bool = False) -> dict:
        """Ask for a change in words. Waits its turn for the director, then makes a new take.
        ``more_movement``: "Try again with more movement" on a clip that barely moves (no text needed)."""
        # The person's words are kept up to MAX_CHANGE_TEXT characters, whatever is put in front of them.
        text = str(text or "").strip()[:MAX_CHANGE_TEXT].strip()
        if more_movement:
            text = MORE_MOVEMENT + (f" Also: {text}" if text else "")
        if not text:
            raise ProjectError("Describe the change in a few words.")

        def fn(p):
            _, c = find_candidate(p, cid)
            if not c:
                raise ProjectError("Unknown candidate.")
            if c.get("source") == "upload":
                raise ProjectError("Your own photo can't be changed here.")
            if is_rejected(c):
                raise ProjectError("That one was rejected. Undo the rejection first to ask for changes.")
            if c["status"] in ACTIVE:
                raise ProjectError("Wait for it to finish first.")
            if more_movement and c.get("kind") != "video":
                raise ProjectError("More movement is for clips.")
            if more_movement and self.more_movement_pending(p, cid):
                raise ProjectError("A take with more movement is already on its way for this clip.")
            item = {"id": new_id(), "t": "changes", "candidate_id": cid, "text": text, "created_at": now(),
                    "running": False}
            if more_movement:
                item["more_movement"] = True
            p.setdefault("pending", []).append(item)
        self.projects.mutate(pid, fn)
        self._advance(pid)
        return self.projects.get(pid)

    @staticmethod
    def more_movement_pending(p: dict, cid: str) -> bool:
        """A "Try again with more movement" for this clip is waiting for the director, or its new take is
        queued or running. A second request is refused until it is done (the button says so)."""
        if any(x.get("t") == "changes" and x.get("candidate_id") == cid and x.get("more_movement")
               for x in p.get("pending", [])):
            return True
        _, c = find_candidate(p, cid)
        shot = next((s for s in p.get("shots", []) if c in s.get("videos", [])), None)
        return any(v.get("parent_id") == cid and v.get("more_movement") and v["status"] in ACTIVE
                   for v in (shot or {}).get("videos", []))

    def cancel_clips(self, pid: str) -> dict:
        """Stop the example clips: drop clip work still waiting for the director, cancel queued and
        running clips, and drop clips that a director call already under way would add. Finished
        clips are kept."""
        dropped: set = set()

        def fn(p):
            s = self._hero(p)
            vids = {v["id"] for v in s["videos"]}
            keep = [x for x in p.get("pending", [])
                    if not (x.get("t") == "clips" or (x.get("t") == "changes" and x.get("candidate_id") in vids))]
            dropped.update(x["id"] for x in p.get("pending", []) if x not in keep)
            p["pending"] = keep
            for r in p.get("clip_rounds", []):
                if r.get("status") == "active":
                    r["status"] = "cancelled"
            p["clips_cancelled_ts"] = time.time()
            for v in s["videos"]:
                if v["status"] in ACTIVE:
                    self._cancel_candidate(p, v)
            self.projects.log(p, "Cancelled the example clips still on their way.")
        self.projects.mutate(pid, fn)
        # A director call writing a clip's prompt right now is stopped too (it saves plan usage).
        self.stop_director(pid, lambda live: live.get("pending_id") in dropped)
        return self.projects.get(pid)

    def _advance(self, pid: str) -> None:
        """Start the next director item waiting in ``p["pending"]`` if the director is free."""
        if self._stop:
            return    # closing: nothing new starts (waiting items run after a restart)
        while True:
            with self.projects.lock:
                try:
                    p = self.projects.raw(pid)
                except KeyError:
                    return
                if p.get("busy") or not p.get("pending") or any(x.get("running") for x in p["pending"]):
                    return
                item = p["pending"][0]
                try:
                    if item["t"] == "clips":
                        started = self._start_round_image(p, item)
                    elif item["t"] == "changes":
                        started = self._start_change(p, item)
                    elif item["t"] == "theme":
                        started = self._start_theme(p, item)
                    elif item["t"] == "build":
                        started = self._start_build_step(p, item)
                    else:
                        started = False
                except ProjectError as e:
                    started = False
                    why = str(e)
                    if item["t"] == "theme":
                        self._theme_not_started(p, item, why)
                    else:
                        self.projects.log(p, f"Skipped a waiting request: {why}")
                else:
                    if not started and item["t"] == "theme":
                        self._theme_not_started(p, item, "it can no longer start")
                if started:
                    return
                # Nothing to do for it any more (image or clip gone, round cancelled): drop it.
                if item in p["pending"]:
                    p["pending"].remove(item)
                self.projects._save(p)

    def _mark_running(self, p: dict, item: dict) -> None:
        item["running"] = True
        item["started_at"] = now()

    def _start_round_image(self, p: dict, item: dict) -> bool:
        """Director writes motion prompts against one approved image; then its clips are queued."""
        pid, image_id = p["id"], item["image_id"]
        r = next((r for r in p.get("clip_rounds", []) if r["id"] == item.get("round_id")), None)
        if not r or r.get("status") == "cancelled":
            return False
        s = next((s for s in p["shots"] if s["id"] == r["shot_id"]), None)
        img = next((c for c in (s or {}).get("images", []) if c["id"] == image_id), None)
        if not img or img["status"] != "done" or is_rejected(img):
            return False
        slots = [x for x in r["slots"] if x["image_id"] == image_id]
        models = [m for m in (self.registry.get(mid) for mid in dict.fromkeys(x["model_id"] for x in slots)) if m]
        if not models:
            return False
        sid, round_id = s["id"], r["id"]
        n = r["image_ids"].index(image_id) + 1 if image_id in r["image_ids"] else 1

        takes = self._takes(slots)

        def work(d, snap):
            _, still_c = find_candidate(snap, image_id)
            still = self._asset_for_vision(pid, still_c) if still_c else None
            return self._motion_prompts(d, snap, sid, models, still, takes)

        def done(p2, prompts):
            rr = next((x for x in p2.get("clip_rounds", []) if x["id"] == round_id), None)
            if not rr or rr.get("status") == "cancelled":
                return
            shot = self._shot(p2, sid)
            _, still_c = find_candidate(p2, image_id)
            if not still_c or is_rejected(still_c):
                return
            (rr.get("failures") or {}).pop(image_id, None)
            shot["video_prompts"].update(first_takes(prompts))
            new = []
            for slot in slots:
                m = self.registry.get(slot["model_id"])
                mine = prompts.get(m["id"]) or [{}]
                pr = mine[min(int(slot.get("take") or 0), len(mine) - 1)]
                extra = {"quality": workflows.clip_quality(m, rr.get("quality"))} if m.get("qualities") else {}
                c = new_candidate("video", m["id"], pr.get("prompt", ""), pr.get("negative_prompt", ""),
                                  source_image_id=image_id, motion_intensity=pr.get("motion_intensity") or "medium",
                                  take=int(slot.get("take") or 0), motion_summary=pr.get("summary") or "",
                                  round_id=round_id, **extra)
                shot["videos"].append(c)
                new.append(c["id"])
            rr.setdefault("candidate_ids", []).extend(new)
            self.projects.log(p2, f"Queued {len(new)} example clips from approved image {n} of {len(rr['image_ids'])}.")
            self._enqueue(pid, new)

        def failed(p2, message):
            rr = next((x for x in p2.get("clip_rounds", []) if x["id"] == round_id), None)
            if rr is not None:
                rr.setdefault("failures", {})[image_id] = {"message": message, "at": now()}

        self._mark_running(p, item)
        total = len(r["image_ids"])
        msg = "Directing the motion for the example clips" + (f" (image {n} of {total})" if total > 1 else "")
        try:
            self._run_director(pid, "video_prompts", msg, work, done, pending_id=item["id"],
                               error_extra={"image_id": image_id, "round_id": round_id}, on_error=failed)
        except ProjectError:
            item["running"] = False
            raise
        return True

    def _start_change(self, p: dict, item: dict) -> bool:
        _, c = find_candidate(p, item["candidate_id"])
        if not c or is_rejected(c) or c.get("source") == "upload":
            return False
        self._mark_running(p, item)
        try:
            self.regenerate(p["id"], c["id"], {"feedback": item["text"], "more_movement": bool(item.get("more_movement"))},
                            pending_id=item["id"])
        except ProjectError:
            item["running"] = False
            raise
        return True


    # -- the theme of the whole video ------------------------------------------------------------
    def _check_theme(self, p: dict, sid: str) -> None:
        """The rest of the video (any shot after the hero) is made only from an approved theme."""
        hero = hero_shot(p)
        if not p.get("theme_required", True) or not hero or hero["id"] == sid:
            return
        status = theme_status(p)
        if status == "approved":
            return
        why = {"needs_approval": "The theme was changed after you approved it. Approve it again first",
               "needs_proposal": "The concept changed; ask the director for a new theme and approve it first",
               "proposed": "Approve the theme first", "writing": "The director is still writing the theme; approve it first"}
        raise ProjectError(f"{why.get(status, 'Agree the theme first')}: the rest of the video is made from the "
                           f"approved theme (images and clips of the first shot, then the theme, then the rest).")

    def theme_models(self, p: dict) -> dict:
        """The image and video models the theme may use for the rest of the video: installed ones only
        (in demo mode, where nothing is known, the default ones). Models the person approved work from
        come first."""
        inst = self.installed()
        hero = hero_shot(p) or {}
        out = {}
        for kind, key in (("image", "images"), ("video", "videos")):
            used = [c["model_id"] for c in hero.get(key, []) if c.get("approval") == "approved" and c.get("status") == "done"]
            ids = [m["id"] for m in self.registry.list(kind) if inst is not None and self._model_status(m, inst)["installed"]] \
                if inst is not None else list(dict.fromkeys(self.registry.defaults(kind) + [u for u in used if self.registry.get(u)]))
            # Quick models first (tiers.py): a heavy one is the theme's model only when the person picks it.
            ids = sorted(ids, key=lambda i: (self.is_heavy_model(self.registry.get(i)), -used.count(i), ids.index(i)))
            out[kind] = [{"id": i, "name": (self.registry.get(i) or {}).get("name", i), "approved": used.count(i)} for i in ids]
        return out

    def propose_theme(self, pid: str) -> dict:
        """Ask the director for the theme (after images and clips are approved). It waits its turn in
        ``pending``, so it carries on after a reload or a restart. A second request while one waits is a no-op."""
        def fn(p):
            if not hero_clips_approved(p):
                raise ProjectError("Approve at least one image and one example clip first: the theme is written from them.")
            if any(x.get("t") == "theme" for x in p.get("pending", [])):
                return
            p.setdefault("pending", []).append({"id": new_id(), "t": "theme", "text": None, "created_at": now(),
                                                "base_version": (p.get("theme") or {}).get("version", 0), "running": False})
            self.projects.log(p, "Asked the director for the theme of the whole video.")
        self.projects.mutate(pid, fn)
        self._advance(pid)
        return self.projects.get(pid)

    def request_theme_changes(self, pid: str, text: str) -> dict:
        """Ask for changes to the theme in words. Waits its turn; a second request while the first is
        still waiting is joined to it."""
        text = str(text or "").strip()[:MAX_CHANGE_TEXT]
        if not text:
            raise ProjectError("Describe the change in a few words.")

        def fn(p):
            t = p.get("theme") or {}
            if not t.get("version"):
                raise ProjectError("There is no theme to change yet. Ask the director for one first.")
            if theme_status(p) == "needs_proposal":
                raise ProjectError("This theme was written for another concept. Ask the director for a new theme first.")
            waiting = next((x for x in p.get("pending", []) if x.get("t") == "theme" and not x.get("running")), None)
            if waiting:
                waiting["text"] = "; ".join(x for x in (waiting.get("text"), text) if x)[:MAX_CHANGE_TEXT * 2]
            else:
                p.setdefault("pending", []).append({"id": new_id(), "t": "theme", "text": text, "created_at": now(),
                                                    "base_version": t["version"], "running": False})
            t.setdefault("requests", []).append({"text": text, "at": now()})
            del t["requests"][:-20]
            self.projects.log(p, f"Asked for changes to the theme: {text}")
        self.projects.mutate(pid, fn)
        self._advance(pid)
        return self.projects.get(pid)

    def _start_theme(self, p: dict, item: dict) -> bool:
        pid = p["id"]
        if not self._concept(p):
            raise ProjectError("no concept is chosen")
        if not hero_clips_approved(p):
            raise ProjectError("the first shot no longer has an approved image and an approved example clip")
        base = item.get("base_version") or 0
        change = item.get("text")
        shots = plan_shot_count(p["brief"], self.clip_seconds())
        src = {}

        def work(d, snap):
            hero = self._hero(snap)
            choices = self.theme_models(snap)
            models = {k: [self.registry.get(m["id"]) for m in v] for k, v in choices.items()}
            preferred = {k: [m["id"] for m in v if m["approved"]] for k, v in choices.items()}
            imgs, clips = [], []
            for c in [c for c in hero["images"] if c.get("approval") == "approved" and c["status"] == "done"][:THEME_IMAGES]:
                v = self._asset_for_vision(pid, c)
                if v:
                    imgs.append((f"Approved image (model: {self._model_label(c)})", v[0], v[1]))
            for c in [c for c in hero["videos"] if c.get("approval") == "approved" and c["status"] == "done"][:THEME_IMAGES]:
                v = self._asset_for_vision(pid, c)
                if v:
                    clips.append((f"Middle frame of an approved example clip (model: {self._model_label(c)}; "
                                  f"motion: {c.get('prompt') or c.get('motion_intensity') or '-'})", v[0], v[1]))
            t0 = snap.get("theme") or {}
            fresh = not t0.get("version") or theme_status({**snap, "pending": []}) == "needs_proposal"
            current = None if fresh else t0
            src.update(name=getattr(d, "name", "director"), model=(d.info() if hasattr(d, "info") else {}).get("model"),
                       choices=choices, concept_id=snap.get("concept_id"))
            return d.theme(snap["brief"], self._references(snap["brief"]), self._concept(snap), hero, imgs, clips,
                           shots, self.clip_seconds(), models["image"], models["video"], current=current,
                           change=change, preferred=preferred)

        concept_at_start = p.get("concept_id")

        def done(p2, res):
            if p2.get("concept_id") != concept_at_start or src.get("concept_id", concept_at_start) != concept_at_start:
                # The concept was switched while the theme was being written: that theme belongs to the
                # other concept, so it is thrown away instead of being saved as this concept's theme.
                self.projects.log(p2, "The concept was changed while the director wrote the theme, so that theme "
                                      "was thrown away. Ask the director for a theme for the concept now chosen.")
                return
            self._save_theme(p2, res or {}, base, src, change)

        def failed(p2, message):
            t = p2.get("theme") or {"version": 0}
            t["error"] = {"message": message, "text": change, "at": now()}
            p2["theme"] = t

        self._mark_running(p, item)
        try:
            self._run_director(pid, "theme", "Revising the theme from your words" if change else
                               "Writing the theme of the whole video", work, done, pending_id=item["id"], on_error=failed)
        except ProjectError:
            item["running"] = False
            raise
        return True

    def _theme_not_started(self, p: dict, item: dict, why: str) -> None:
        """A waiting theme request that can't start any more isn't dropped silently: it's logged and
        kept on ``theme.error`` with the person's words, so they can ask again."""
        text = item.get("text")
        what = f'Your theme change "{text}"' if text else "The theme request"
        msg = f"{what} could not start: {why}."
        t = p.get("theme") or {"version": 0}
        t["error"] = {"message": msg, "text": text, "at": now(), "request_id": item.get("id")}
        p["theme"] = t
        self.projects.log(p, msg)

    def _clean_theme(self, data: dict, choices: dict, partial: bool) -> dict:
        """Check theme fields from the director or the person; keep only known ones."""
        out = {}
        for k in ("visual_style", "mood", "setting", "idea", "lighting", "camera_style"):
            if k in data:
                out[k] = " ".join(str(data[k] or "").split())[:2000]
        if "palette" in data:
            pal = data["palette"]
            pal = pal.split(",") if isinstance(pal, str) else pal
            if not isinstance(pal, list):
                raise ProjectError("palette must be a list of colours.")
            out["palette"] = [" ".join(str(x).split())[:40] for x in pal if str(x).strip()][:8]
        if "recurring" in data:
            rec = data["recurring"]
            if not isinstance(rec, list):
                raise ProjectError("recurring must be a list of {name, description}.")
            items = []
            for x in rec[:MAX_RECURRING]:
                x = {"name": x, "description": ""} if isinstance(x, str) else x
                if not isinstance(x, dict):
                    raise ProjectError("recurring must be a list of {name, description}.")
                name = " ".join(str(x.get("name") or "").split())[:120]
                if name or str(x.get("description") or "").strip():
                    items.append({"name": name, "description": " ".join(str(x.get("description") or "").split())[:1000]})
            out["recurring"] = items
        for kind in ("image", "video"):
            k = f"{kind}_model"
            if k not in data:
                continue
            ids = [m["id"] for m in choices[kind]]
            v = data[k] or None
            if v is None and ids and partial:
                raise ProjectError(f"Choose the {kind} model for the rest of the video.")
            if v is not None and v not in ids:
                if partial:
                    raise ProjectError(f"{v} isn't an installed {kind} model. Choose one of: {', '.join(ids) or '(none installed)'}.")
                v = ids[0] if ids else None   # the director named one that isn't offered
            out[k] = v
        if "shots" in data:
            shots = data["shots"]
            if not isinstance(shots, list) or not shots:
                raise ProjectError("shots must be a list of at least one {description, camera}.")
            if len(shots) > MAX_SHOTS:
                raise ProjectError(f"A video has at most {MAX_SHOTS} shots.")
            out["shots"] = []
            for x in shots:
                x = {"description": x, "camera": ""} if isinstance(x, str) else x
                if not isinstance(x, dict):
                    raise ProjectError("shots must be a list of {description, camera}.")
                out["shots"].append({"description": " ".join(str(x.get("description") or "").split())[:1000],
                                     "camera": " ".join(str(x.get("camera") or "").split())[:200]})
        return out

    def _save_theme(self, p: dict, res: dict, base: int, src: dict, change: str | None) -> None:
        """The director's theme, without undoing what the person changed while it was being written."""
        c = self._concept(p)
        if c is None:
            raise ProjectError("Choose a concept first.")
        t = p.get("theme") or {}
        if t.get("needs_proposal") or (t.get("concept_id") and t["concept_id"] != c["id"]):
            # A new proposal for the concept now chosen: nothing of the old concept's theme is kept.
            t = {k: t[k] for k in ("version", "requests") if k in t}
        choices = src.get("choices") or self.theme_models(p)
        new = self._clean_theme(res, choices, partial=False)
        kept = {k for k, v in (t.get("edited") or {}).items() if v > base}   # the person's newer edits win
        look = {k: (c.get(k) if k in kept or k not in new else new[k]) for k in LOOK_FIELDS}
        for k in LOOK_FIELDS:
            if not look[k]:
                look[k] = c.get(k)
        version = t.get("version", 0) + 1
        apply_look(c, look, stage="theme", source=src.get("name") or "director", model=src.get("model"),
                   note=res.get("note") or None)
        for k in ("lighting", "camera_style", "recurring", "image_model", "video_model", "shots"):
            if k in new and k not in kept:
                t[k] = new[k]
            t.setdefault(k, [] if k in ("recurring", "shots") else None)
        if "offline_change" in res:   # the offline director's wording for the last request in words
            t["offline_change"] = res.get("offline_change")
        t.pop("needs_proposal", None)
        t.update(version=version, look_version=c["look"]["version"], concept_id=c["id"], error=None,
                 note=" ".join(str(res.get("note") or "").split())[:500] or None, source=src.get("name"),
                 model=src.get("model"), proposed_at=now(), model_choices=choices)
        t.setdefault("approved", None)
        t.setdefault("edited", {})
        t.setdefault("requests", [])
        p["theme"] = t
        extra = f" Kept your changes to {', '.join(sorted(kept))}." if kept else ""
        self.projects.log(p, ("Director revised the theme." if change else "Director proposed the theme.")
                          + extra + (" Approve it again to go on." if t.get("approved") else " Approve it to go on."))

    def update_theme(self, pid: str, data: dict) -> dict:
        """Edit any part of the theme. An approved theme that changes needs approving again."""
        if not isinstance(data, dict):
            raise ProjectError("Send the theme fields to change.")
        p0 = self.projects.get(pid)
        if p0 is None:
            raise NotFound(pid)
        choices = self.theme_models(p0)

        def fn(p):
            t = p.get("theme") or {}
            if not t.get("version"):
                raise ProjectError("There is no theme to edit yet. Ask the director for one first.")
            if theme_status(p) == "needs_proposal":
                raise ProjectError("This theme was written for another concept. Ask the director for a new theme first.")
            fields = self._clean_theme({k: v for k, v in data.items() if k in THEME_EDITABLE}, choices, partial=True)
            if not fields:
                raise ProjectError(f"Nothing to change. Theme fields: {', '.join(THEME_EDITABLE)}.")
            c = self._concept(p)
            cur = {k: (c.get(k) or ([] if k == "palette" else "")) for k in LOOK_FIELDS}
            changed = [k for k, v in fields.items() if (cur.get(k) if k in LOOK_FIELDS else t.get(k)) != v]
            if not changed:
                return
            version = t["version"] + 1
            if any(k in LOOK_FIELDS for k in changed):
                apply_look(c, {**cur, **{k: fields[k] for k in LOOK_FIELDS if k in fields}}, stage="theme",
                           source="user", note="Edited by you.")
            for k in changed:
                if k not in LOOK_FIELDS:
                    t[k] = fields[k]
                t.setdefault("edited", {})[k] = version
            t.update(version=version, look_version=c["look"]["version"], edited_at=now(), model_choices=choices)
            self.projects.log(p, f"You changed the theme ({', '.join(changed)})."
                              + (" It needs approving again." if t.get("approved") else ""))
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def approve_theme(self, pid: str, approved: bool = True) -> dict:
        """The person approves the theme (never done automatically). Saves the approved version, makes
        its shot list the video's shots (shots with work are kept) and its models the project's models."""
        p0 = self.projects.get(pid)
        if p0 is None:
            raise NotFound(pid)
        choices = self.theme_models(p0)

        def fn(p):
            t = p.get("theme") or {}
            status = theme_status(p)
            if not approved:
                if t.get("approved"):
                    t["approved"] = None
                    self.projects.log(p, "Theme approval withdrawn.")
                return
            if status == "writing":
                raise ProjectError("The director is still writing the theme. Approve it when it's done.")
            if not t.get("version"):
                raise ProjectError("There is no theme to approve yet. Ask the director for one first.")
            if status == "approved":
                return
            if status == "needs_proposal" or t.get("concept_id") != p.get("concept_id"):
                raise ProjectError("This theme was written for another concept. Ask the director for a new "
                                   "theme for the chosen concept, then approve that.")
            if not hero_clips_approved(p):
                raise ProjectError("The first shot no longer has an approved image and an approved example clip. "
                                   "Approve at least one of each again before approving the theme.")
            for kind in ("image", "video"):
                mid, ids = t.get(f"{kind}_model"), [m["id"] for m in choices[kind]]
                if (mid and mid not in ids) or (not mid and ids):
                    raise ProjectError(f"Choose an installed {kind} model for the rest of the video"
                                       f"{' (' + mid + ' is not installed)' if mid else ''}: {', '.join(ids)}.")
            if not t.get("shots"):
                raise ProjectError("The theme needs a shot list.")
            c = self._concept(p)
            snap = {k: copy.deepcopy(c.get(k)) for k in LOOK_FIELDS}
            snap.update({k: copy.deepcopy(t.get(k)) for k in ("lighting", "camera_style", "recurring", "image_model",
                                                             "video_model", "shots")})
            t["approved"] = {"version": t["version"], "look_version": c["look"]["version"], "concept_id": c["id"],
                             "at": now(), "theme": snap}
            self._apply_theme_shots(p, t["shots"])
            opts = p.setdefault("options", {})
            if t.get("image_model"):
                opts["image_models"] = [t["image_model"]]
            if t.get("video_model"):
                opts["video_models"] = [t["video_model"]]
            self.projects.log(p, f"You approved the theme (version {t['version']}): {len(t['shots'])} shots.")
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    @staticmethod
    def _theme_pictures(p: dict) -> int:
        """How many pictures the theme call sends: approved stills and approved clip frames (up to 4 each)."""
        hero = hero_shot(p) or {}
        n = lambda cs: min(THEME_IMAGES, sum(c.get("approval") == "approved" and c.get("status") == "done" for c in cs))  # noqa: E731
        return n(hero.get("images", [])) + n(hero.get("videos", []))

    @staticmethod
    def _apply_theme_shots(p: dict, plan: list[dict]) -> None:
        """Make the approved shot list the video's shots. The hero shot is found by its id (not by
        where it is in the list) and stands for the plan's first shot; the other shots, in their
        current order, stand for the rest of the plan. A shot with images or clips is kept as it
        is; an empty one takes the theme's wording; empty shots beyond the plan go; missing ones
        are added at the end. Shots keep their places, so a hero moved after approval stays put."""
        shots = p["shots"]
        hero = hero_shot(p)
        others = [s for s in shots if s is not hero]
        keep = {id(hero)} if hero else set()
        added = []
        for j, x in enumerate(plan[1:] if hero else plan):
            if j < len(others):
                s = others[j]
                if not (s["images"] or s["videos"]):
                    s["description"], s["camera"] = x["description"], x["camera"]
                    s.pop("description_by", None)      # the theme's (director's) words now
                keep.add(id(s))
            else:
                added.append(new_shot(0, x["description"], x["camera"]))
        p["shots"] = [s for s in shots if id(s) in keep or s["images"] or s["videos"]] + added
        items = ThingsMixin.approved_things(p)
        for i, s in enumerate(p["shots"]):
            s["index"] = i
            if items and "things" not in s:   # which things each shot shows (the person can change it)
                s["things"] = shot_things(s.get("description") or "", items)

    # -- director cost estimate ----------------------------------------------------------------
    ESTIMATE_STEPS = ("concepts", "things", "images", "clips", "theme", "video", "rest")
    ESTIMATE_LABELS = {"concepts": "Creative concepts", "things_plan": "What the video needs a picture of",
                       "plan_image_prompts": "Plan the look + image prompts",
                       "image_prompts": "Image prompts", "review": "Review the candidates (vision)",
                       "video_prompts": "Motion prompts per image (vision)", "refine": "Rework a prompt",
                       "ad_copy": "Titles, caption and narration",
                       "theme": "Theme of the whole video (vision)"}

    def director_estimate(self, pid: str | None, payload: dict | None = None) -> dict:
        """What the director would cost for the next step of a video, before it starts. Changes nothing.
        ``step``: concepts | images (next image round) | clips (a clip round) | theme (writing the theme,
        or one revision of it) | video (the whole video: the theme when it isn't approved yet, every shot's
        images and clips, plus the copy when the brief asks for it) | rest (the whole-video build from
        the approved theme: one image prompt and one motion prompt per shot still to make). With no ``pid`` the
        brief comes from ``payload["brief"]`` (a video not made yet)."""
        payload = payload or {}
        step = str(payload.get("step") or "images")
        if step not in self.ESTIMATE_STEPS:
            raise ProjectError(f"step must be one of: {', '.join(self.ESTIMATE_STEPS)}.")
        if pid is None:
            p = {"brief": clean_brief(payload.get("brief") or {}), "concepts": [], "concept_id": None, "shots": [],
                 "options": {}}
        else:
            p = self.projects.get(pid)
            if p is None:
                raise NotFound(pid)
        try:
            d = self.director(pid)
        except DirectorError:
            d = OfflineDirector()
        claude = not isinstance(d, OfflineDirector) and getattr(d, "name", "") != "offline"
        # On the person's plan (a CLI director): calls and tokens, no money, and the budget doesn't apply.
        plan = claude and bool(getattr(d, "plan_based", False))
        paid = claude and not plan
        model = getattr(d, "model", None) or self.settings.get("director_model")
        effort = getattr(d, "effort", None) or self.settings.get("director_effort") or "high"
        auto_review = bool(self.settings.get("auto_review")) and claude
        # Only the reference pictures that are really sent (as _reference_images picks them).
        refs = list(self._sendable_references(self._references(p["brief"])))[:6]
        concept = self._concept(p) if p.get("concept_id") else None
        plan_needed = concept is None or needs_look(concept)
        calls: list[tuple[str, int, int]] = []   # (action, count, images per call)

        def image_round(n_images: int, plan: bool) -> None:
            calls.append(("plan_image_prompts" if plan else "image_prompts", 1, len(refs)))
            if auto_review and n_images >= 2:
                calls.append(("review", 1, min(REVIEW_IMAGES, n_images)))

        def models_for(kind, ids):
            try:
                return self._resolve_models(kind, ids)
            except ProjectError:
                if ids:
                    raise  # a model named by the request that doesn't exist
                # Nothing installed yet: estimate with the usual default models.
                return [m for m in (self.registry.get(i) for i in self.registry.defaults(kind)) if m]

        img_models = models_for("image", payload.get("models") if step == "images" else
                                (p.get("options") or {}).get("image_models"))
        try:
            variations = max(1, min(6, int(payload.get("variations") or self.settings.get("variations_per_model", 1))))
        except (TypeError, ValueError):
            raise ProjectError("variations must be a number.")
        if step == "concepts":
            calls.append(("concepts", 1, len(refs)))
        elif step == "things":   # reading the idea into the things it needs (task 06f): one call
            calls.append(("things_plan", 1, len(refs)))
        elif step == "images":
            image_round(len(img_models) * variations, plan_needed)
        elif step == "clips":
            plan = self.clip_plan(pid, payload) if pid else None
            if not plan:
                raise ProjectError("Clips are estimated for a video that has approved images.")
            if plan["image_ids"]:
                calls.append(("video_prompts", len(plan["image_ids"]), 1))
                shot = self._hero(p)
                if auto_review and plan["clip_count"] >= 2 and not shot.get("video_review"):
                    # A review sees up to REVIEW_CLIPS clips, REVIEW_FRAMES frames of each.
                    calls.append(("review", 1, min(REVIEW_CLIPS, plan["clip_count"]) * self.REVIEW_FRAMES))
        elif step == "rest":
            if pid is None:
                raise ProjectError("The rest of the video is estimated for a video with an approved theme.")
            todo = self._build_todo(p)
            pics = len(refs) + min(THEME_IMAGES, len(self._build_base_images(p)))
            if todo["images"]:
                calls.append(("image_prompts", todo["images"], pics))
            if todo["clips"]:
                calls.append(("video_prompts", todo["clips"], 1))
        elif step == "theme":
            if pid is None or not hero_clips_approved(p):
                raise ProjectError("The theme is estimated for a video with an approved image and example clip.")
            calls.append(("theme", 1, self._theme_pictures(p)))
        else:  # the whole video
            vid_models = models_for("video", (p.get("options") or {}).get("video_models"))
            theme = p.get("theme") or {}
            if p.get("theme_required", True) and not theme_approved(p):
                calls.append(("theme", 1, self._theme_pictures(p) if p.get("shots") else 2))
            shots = len(theme.get("shots") or []) or len(p["shots"]) or \
                (len((concept or {}).get("shots") or []) if concept and not plan_needed else 0) \
                or plan_shot_count(p["brief"], self.clip_seconds())
            for i in range(shots):
                image_round(len(img_models) * variations, plan_needed and i == 0)
                calls.append(("video_prompts", 1, 1))
                if auto_review and len(vid_models) >= 2:
                    calls.append(("review", 1, min(REVIEW_CLIPS, len(vid_models)) * self.REVIEW_FRAMES))
            if p["brief"].get("ad_copy"):
                calls.append(("ad_copy", 1, 0))

        merged: dict[tuple[str, int], int] = {}
        for action, count, images in calls:
            merged[(action, images)] = merged.get((action, images), 0) + count
        priced = (not paid) or model_price(model) is not None
        lines, total_in, total_out, total_cost, max_call = [], 0, 0, 0.0, 0.0
        max_gap = 0.0   # the most the last call can cost above its typical cost
        for (action, images), count in merged.items():
            eff = FIXED_EFFORT.get(action, effort)
            # Measured tokens are kept under the name and effort the director records them with
            # (ChatGPT's default model and effort are "codex-default" and "default").
            stats_model = getattr(d, "stats_model", None) or model
            stats_eff = d.stats_effort(action) if hasattr(d, "stats_effort") else eff
            measured = self.settings.director_stat(stats_model, action, stats_eff) if claude else None
            inp, out, basis = estimate_tokens(action, eff, images, measured=measured)
            one = (call_cost(model, inp, out) if paid else 0.0)
            cost = None if one is None else round(one * count, 4)
            worst = call_cost(model, inp, DIRECTOR_MAX_TOKENS) if paid else 0.0
            if worst is not None:
                max_call = max(max_call, worst)
                max_gap = max(max_gap, worst - (one or 0.0))
            lines.append({"action": action, "label": self.ESTIMATE_LABELS.get(action, action), "count": count,
                          "images_per_call": images, "effort": eff, "basis": basis,
                          "input_tokens": inp * count, "output_tokens": out * count, "cost_usd": cost})
            total_in += inp * count
            total_out += out * count
            total_cost += cost or 0.0
        total = round(total_cost, 4) if priced else None
        # Calls run one after another, each holding the most it can cost while it runs. So the step fits
        # only when the earlier calls' typical cost plus the most the last call can cost fits: any call
        # may be the last, so take the one whose most is furthest above its typical cost.
        worst_case = round(total_cost + max_gap, 4) if priced and paid else (0.0 if not paid else None)
        budget = self.settings.budget_state(extra_usd=worst_case or 0.0)
        n_calls = sum(x["count"] for x in lines)
        if plan:
            for x in lines:
                x["cost_usd"] = None
            budget["fits"] = True
            budget["applies"] = False
            spec = getattr(d, "spec", None) or cli_director.CLAUDE
            message = (f"{n_calls} {spec.product} call{'s' if n_calls != 1 else ''} through {spec.cli} on your "
                       f"{spec.product} plan (about {total_in + total_out:,} tokens). They use your plan's usage limits, "
                       f"not money, so the monthly budget doesn't apply." if n_calls else
                       f"No {spec.product} calls are needed for this.")
        elif not paid:
            message = "The offline director is free: this costs nothing."
        elif not priced:
            message = (f"The studio doesn't know what {model} costs, so it can't estimate this"
                       + (" or keep to your monthly budget: the director won't be asked while a budget is set."
                          if budget["limited"] else "."))
            budget["fits"] = not budget["limited"]
        elif budget["limited"] and not budget["fits"]:
            message = (f"This would cost about ${total:.2f}, but only ${budget['remaining_usd']:.2f} of your "
                       f"${budget['monthly_budget_usd']:.2f} monthly budget is left. With the earlier calls at their "
                       f"usual cost, the last one could need up to ${worst_case:.2f} in all if the director writes "
                       f"a long answer, and the director stops before a call that could go over the budget.")
        else:
            message = f"About ${total:.2f} for the director" + (
                f"; ${budget['remaining_usd']:.2f} of your ${budget['monthly_budget_usd']:.2f} monthly budget is left."
                if budget["limited"] else " (no monthly budget set).")
        return {"step": step, "provider": getattr(d, "name", "claude") if claude else "offline",
                "model": model if claude else None, "plan": plan,
                "effort": effort if claude else None, "priced": priced, "auto_review": auto_review,
                "plan_look": plan_needed and step in ("images", "video"),
                "calls": lines, "total_calls": n_calls,
                "input_tokens": total_in, "output_tokens": total_out, "cost_usd": total if paid else 0.0,
                "max_call_cost_usd": round(max_call, 4) if priced else None,
                "worst_case_usd": worst_case,
                "rough": True, "budget": budget, "message": message}

    # -- copy & export -------------------------------------------------------------
    def ad_copy(self, pid: str) -> dict:
        def work(d, p):
            return d.ad_copy(p["brief"], self._references(p["brief"]), self._concept(p))

        def done(p, result):
            p["copy"] = {**(result or {}), "updated_at": now()}
            self.projects.log(p, "Director wrote the ad copy.")
        self._run_director(pid, "copy", "Writing ad copy", work, done)
        return self.projects.get(pid)

    def update_copy(self, pid: str, data: dict) -> dict:
        def fn(p):
            cur = p.get("copy") or {}
            for k in ("headline", "tagline", "cta", "caption", "voiceover", "end_card_color"):
                if k in data:
                    cur[k] = str(data[k] or "")
            if "hashtags" in data:
                tags = data["hashtags"]
                cur["hashtags"] = [t.strip().lstrip("#") for t in (tags.split(",") if isinstance(tags, str) else tags) if str(t).strip()]
            cur["updated_at"] = now()
            p["copy"] = cur
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def export(self, pid: str, payload: dict | None = None, build_id: str | None = None) -> dict:
        """Join the picked clips into one MP4. ``build_id`` is set only by the whole-video build
        (build.py), never from a request: a ``build_id`` in ``payload`` is ignored."""
        payload = payload or {}
        end_card_choice(payload)
        p0 = self.projects.get(pid)
        if p0 is None:
            raise NotFound(pid)
        shot_ids = payload.get("shot_ids") or [s["id"] for s in p0["shots"] if s.get("chosen_video_id")]
        clips = []
        for sid in shot_ids:
            s = self._shot(p0, sid)
            _, c = find_candidate(p0, s.get("chosen_video_id") or "")
            if c and c.get("file"):
                clips.append(self.projects.asset_path(pid, c["file"]))
        if not clips:
            raise ProjectError("Pick at least one clip before exporting.")
        end_card = None
        if payload.get("end_card", wants_end_card(p0["brief"])):
            cp = p0.get("copy") or {}
            brand = p0["brief"].get("brand") or {}
            end_card = {"headline": payload.get("headline") or cp.get("headline") or brand.get("tagline")
                        or p0["brief"].get("product") or p0.get("name"),
                        "cta": payload.get("cta") or cp.get("cta") or brand.get("cta"),
                        "color": payload.get("color") or cp.get("end_card_color") or "#111111"}
        w, h = {"16:9": (1280, 720), "9:16": (720, 1280), "1:1": (1080, 1080), "4:5": (864, 1080)}[p0["brief"]["aspect_ratio"]]
        music = None
        if payload.get("music_reference_id"):
            r = self.refs.get(payload["music_reference_id"])
            if not r or r.kind not in ("audio", "video") or r.source != "upload":
                raise ProjectError("Pick an uploaded music (audio) reference.")
            music = self.refs.path_for(r)
        shot_seconds = payload.get("shot_seconds")
        if shot_seconds is not None:
            try:
                shot_seconds = max(0.5, min(30.0, float(shot_seconds)))
            except (TypeError, ValueError):
                raise ProjectError("shot_seconds must be a number.")
        export = {"id": new_id(), "status": "rendering", "created_at": now(), "file": None, "error": None,
                  "shots": len(clips), "end_card": bool(end_card), "shot_seconds": shot_seconds,
                  "music_reference_id": payload.get("music_reference_id") or None,
                  "build_id": build_id or None}
        self.projects.mutate(pid, lambda p: p.setdefault("exports", []).append(export))

        def run():
            name = f"export_{export['id']}.mp4"
            out = self.projects.assets_dir(pid) / name
            try:
                if not media.which("ffmpeg") and len(clips) == 1 and clips[0].suffix == ".mp4":
                    out.write_bytes(clips[0].read_bytes())
                    note = "ffmpeg not installed: exported the chosen clip without an end card."
                else:
                    notes: list[str] = []
                    media.export_ad(clips, out, w, h, end_card, music, shot_seconds=shot_seconds, notes=notes)
                    note = " ".join(notes) or None
                result = {"status": "done", "file": name, "note": note, "duration": media.duration_seconds(out)}
            except Exception as e:  # noqa: BLE001
                result = {"status": "failed", "error": str(e)}

            def fin(p):
                e = next((e for e in p.get("exports", []) if e["id"] == export["id"]), None)
                if e:
                    e.update(result, finished_at=now())
                self.projects.log(p, "Export finished." if result["status"] == "done" else f"Export failed: {result.get('error')}")
                if export["build_id"]:
                    self._build_joined(p, export["build_id"], export["id"], result)
            try:
                self.projects.mutate(pid, fin)
            except KeyError:
                pass
        threading.Thread(target=run, daemon=True, name="export").start()
        return self.projects.get(pid)

    # -- GPU queue -------------------------------------------------------------------
    def _enqueue(self, pid: str, cids: list[str]) -> None:
        # Chosen while ComfyUI didn't answer (it was off), so it couldn't say which models it has: when it
        # answers, a model whose files are missing is swapped for an installed one (see _stand_in) instead
        # of failing, and the card says so. Chosen while it answered: the person saw what is installed, so
        # the model is never swapped (a missing one fails in plain words). Off right now: they say they wait.
        answered = bool(self.comfy_state()["ok"])   # asked at most every few seconds
        unchecked = not answered and not isinstance(self.backend, MockComfy)
        off = not answered
        if unchecked or off:
            with self.projects.lock:
                try:
                    p = self.projects.raw(pid)
                except KeyError:
                    p = None
                for cid in cids if p else []:
                    _, c = find_candidate(p, cid)
                    if c:
                        if unchecked:
                            c["models_unchecked"] = True
                        if off:
                            c["waiting_for_comfy"] = True
        with self._qcond:
            for cid in cids:
                self._queue.append((pid, cid))
            self._qcond.notify_all()

    def queue(self) -> dict:
        with self._qcond:
            # Once each: a job put back after "Can't reach ComfyUI" is briefly both running and queued.
            items = list(dict.fromkeys(([self._running] if self._running else []) + list(self._queue)))
        out, total = [], 0.0
        with self.projects.lock:
            for pid, cid in items:
                try:
                    p = self.projects.raw(pid)
                except KeyError:
                    continue
                s, c = find_candidate(p, cid)
                if not c:
                    continue
                eta = self.clip_eta(c)
                running = c["status"] == "running" and c.get("started_ts")
                elapsed = max(0.0, time.time() - c["started_ts"]) if running else None
                remaining, over = remaining_seconds(eta, c.get("progress"), elapsed)
                # Past its estimate its own time left is unknown, but it isn't done: the jobs after it still
                # wait for what its bar shows left (at least a tenth of its estimate).
                total += remaining if not over else max(eta * (1 - min(1.0, float(c.get("progress") or 0))),
                                                        eta * OVER_ESTIMATE_SHARE)
                m = self.registry.get(c["model_id"]) or {"name": c["model_id"]}
                if s is p.get("things"):   # a picture of one thing the video needs (task 06f): no shot number
                    thing = next((x for x in s.get("items") or [] if x["id"] == c.get("thing_id")), None)
                    where = {"shot_id": None, "shot_index": None, "thing_id": c.get("thing_id"),
                             "thing_name": (thing or {}).get("name") or "a thing"}
                else:
                    where = {"shot_id": s["id"], "shot_index": s["index"]}
                out.append({"project_id": pid, "project_name": p["name"], **where,
                            "candidate_id": cid, "kind": c["kind"], "model_id": c["model_id"], "model_name": m["name"],
                            "status": c["status"], "progress": c.get("progress"), "stage": c.get("stage"),
                            "eta_seconds": round(remaining), "finishes_in_seconds": round(total),
                            "expected_seconds": round(eta), "elapsed_seconds": round(elapsed) if elapsed is not None else None,
                            "over_estimate": over, "tier": self.model_tier(m), "quality": c.get("quality")})
        st = self._comfy_seen   # as last asked (the worker asks every few seconds while work waits)
        off = bool(st and not st["ok"])
        comfy = {"ok": not off, "checked": st is not None,
                 "message": COMFY_OFF_MESSAGE if off else None,
                 "waiting": sum(1 for x in out if x["status"] == "queued") if off else 0}
        return {"items": out, "total_eta_seconds": round(total), "running": bool(self._running), "comfyui": comfy}

    def cancel_all(self, pid: str | None = None) -> dict:
        with self._qcond:
            items = list(self._queue) + ([self._running] if self._running else [])
        for p_id, cid in items:
            if pid and p_id != pid:
                continue
            try:
                self.cancel(p_id, cid)
            except (KeyError, ProjectError):
                pass
        return self.queue()

    def _work_loop(self):
        while not self._stop:
            with self._qcond:
                while not self._queue and not self._stop:
                    self._qcond.wait(5)
                if self._stop:
                    return
            if not self.comfy_ready():
                # ComfyUI is off: nothing starts. The work waits (marked so) and starts once it answers.
                with self._qcond:
                    self._qcond.wait(COMFY_RECHECK_SECONDS)
                continue
            with self._qcond:
                if not self._queue or self._stop:
                    continue
                item = self._queue.pop(0)
                self._running = item
            try:
                self._process(*item)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            finally:
                with self._qcond:
                    self._running = None
                    self._cancel.discard(item[1])

    def process_next(self) -> bool:
        """Run one queued job synchronously (used by tests / when the worker is off). ComfyUI off: nothing
        runs (False), as with the worker."""
        with self._qcond:
            if not self._queue:
                return False
        if not self.comfy_state(max_age=0)["ok"]:
            return False
        with self._qcond:
            if not self._queue:
                return False
            item = self._queue.pop(0)
            self._running = item
        try:
            self._process(*item)
        finally:
            with self._qcond:
                self._running = None
                self._cancel.discard(item[1])
        return True

    def _update(self, pid, cid, persist=True, **fields):
        def fn(p):
            _, c = find_candidate(p, cid)
            if c:
                c.update(fields)
            return c
        try:
            return self.projects.mutate(pid, fn, persist)
        except KeyError:
            return None

    def _process(self, pid: str, cid: str) -> None:
        with self.projects.lock:
            try:
                p = self.projects.raw(pid)
            except KeyError:
                return
            s, c = find_candidate(p, cid)
            if not c or c["status"] != "queued":
                return
            # Models the other pictures of the same round (or of the same thing) already use, so a stand-in
            # for a missing model is a different one where possible.
            taken = {x.get("model_id") for x in (s.get("images", []) + s.get("videos", []))
                     if x is not c and x["status"] not in ("failed", "cancelled")
                     and x.get("round_id") == c.get("round_id") and x.get("thing_id") == c.get("thing_id")
                     and x.get("source_image_id") == c.get("source_image_id")}
            c = dict(c)
            brief = dict(p["brief"])
            source_file = init_file = None
            src_id = c.get("source_image_id") or c.get("upscale_of")
            if src_id:
                _, src = find_candidate(p, src_id)
                source_file = self.projects.asset_path(pid, src["file"]) if src and src.get("file") else None
            if c.get("init_image_id"):
                _, src = find_candidate(p, c["init_image_id"])
                init_file = self.projects.asset_path(pid, src["file"]) if src and src.get("file") else None
            # Pictures to combine (a scene of the approved things, or a later shot that shows them: task 06f).
            ref_files = []
            for rid in c.get("reference_image_ids") or []:
                _, src = find_candidate(p, rid)
                path = self.projects.asset_path(pid, src["file"]) if src and src.get("file") else None
                if path and path.exists():
                    ref_files.append(path)
        model = self.registry.get(c["model_id"])
        started = time.time()
        self._update(pid, cid, status="running", stage="starting", started_at=now(), started_ts=time.time(),
                     progress=0.0, error=None)
        backend = self.backend
        try:
            if not model:
                raise ProjectError(f"Unknown model {c['model_id']}.")
            model, missing, _ = self.resolve_model(model)
            if missing:  # files may have been added in the last minute: look again before giving up
                model, missing, _ = self.resolve_model(self.registry.get(c["model_id"]), self.installed(refresh=True))
            if missing and c.get("models_unchecked"):
                # Chosen while ComfyUI couldn't say what it has (e.g. it was off): an installed model of the
                # same kind stands in, and the card says so. Never a model whose files are missing.
                alt = self._stand_in(model, c, taken)
                if alt is None and self._stand_in(model, c):
                    # Every installed model already makes one of these: this one is left out, not doubled.
                    note = (f"{model['name']} isn't installed in your ComfyUI, and each installed model already "
                            f"makes one of these, so this one was left out.")
                    self._update(pid, cid, status="cancelled", stage="cancelled", model_note=note, finished_at=now())
                    self._log_note(pid, note)
                    return
                if alt:
                    note = (f"{model['name']} isn't installed in your ComfyUI, so this was made with "
                            f"{alt['name']} instead.")
                    self._update(pid, cid, model_id=alt["id"], swapped_from=c["model_id"], model_note=note)
                    self._log_note(pid, note)
                    c["model_id"] = alt["id"]
                    model, missing, _ = self.resolve_model(alt)
            if missing:
                raise ProjectError(missing_message(model, missing))
            kind = model["kind"]
            if self._last_kind and self._last_kind != kind and self.settings.get("free_memory_between_stages") \
                    and not model.get("min_free_gb"):   # check_memory frees memory itself, just below
                backend.free()
                self._warm_model = None
            self._last_kind = kind
            if model.get("min_free_gb"):
                self._update(pid, cid, persist=False, stage="checking memory")
                mem = self.check_memory(backend, model)
                if mem:
                    self._update(pid, cid, persist=False, memory_free_gb=mem["free_gb"])
            if isinstance(backend, ComfyClient):
                # Each job's own time limit (LTX 2.5: 3 hours), counted from when ComfyUI starts it.
                backend.timeout = float(model.get("time_limit_seconds") or DEFAULT_TIME_LIMIT)

            def progress(frac, stage):
                if cid in self._cancel:
                    return
                self._update(pid, cid, persist=False, progress=round(float(frac), 3), stage=stage)

            def cancelled():
                return cid in self._cancel

            # Cold: this model isn't loaded yet, so the job's time includes loading it from disk and is kept
            # apart (Settings.record_time). A model freed after every job (free_after) is always loaded
            # first, so its times are its real ones and count as warm.
            cold = not model.get("free_after") and self._warm_model != model["id"]
            self._warm_model = model["id"]
            if kind == "image":
                init = None
                if c.get("init_reference_id"):
                    ref = self.refs.get(c["init_reference_id"])
                    if ref and self.refs.path_for(ref):
                        init = backend.upload_image(self.refs.path_for(ref))
                elif c.get("init_image_id"):   # image-to-image from an approved image (whole-video build)
                    if not init_file or not init_file.exists():
                        raise ProjectError("The approved image this shot starts from is gone.")
                    init = backend.upload_image(init_file)
                refs_up = [backend.upload_image(f) for f in ref_files] if model.get("references") else []
                if c.get("reference_image_ids") and model.get("references") and not refs_up and not init:
                    raise ProjectError("The approved pictures this scene is made from are gone.")
                need = workflows.image_nodes(model, references=bool(init or refs_up) and model["family"] == "flux2")
                lacking = backend.nodes_missing(need) if need and hasattr(backend, "nodes_missing") else None
                if lacking:
                    raise ProjectError(f"Your ComfyUI doesn't have the nodes {model['name']} needs "
                                       f"({', '.join(lacking)}). Update ComfyUI (the studio's workflows are "
                                       f"made for ComfyUI 0.42.5), restart it, then press Try again.")
                graph = workflows.build_image(model, c["prompt"], c.get("negative_prompt", ""), c["seed"],
                                              brief["aspect_ratio"], init_image=init, denoise=c.get("denoise") or 0.65,
                                              reference_images=refs_up or None)
                outputs = backend.run(graph, progress, cancelled)
            elif kind == "upscale":
                if not source_file or not source_file.exists():
                    raise ProjectError("The source image is gone.")
                graph = workflows.build_upscale(model, backend.upload_image(source_file))
                outputs = backend.run(graph, progress, cancelled)
            else:
                if not source_file or not source_file.exists():
                    raise ProjectError("The chosen start image is gone.")
                start = backend.upload_image(source_file)
                # LTX 2.5 makes at most 5 s (6 s ran out of memory on a 64 GB Mac).
                seconds = workflows.clip_seconds_for(model, float(self.settings.get("clip_seconds", 3.0)))
                quality = workflows.clip_quality(model, c.get("quality"))
                overrides = self.video_params(model, c.get("params"))
                if model["family"] == "svd":
                    overrides["motion_bucket_id"] = MOTION_BUCKETS.get(c.get("motion_intensity") or "medium", 127)
                nodes = set()
                if overrides.get("img_compression") and model["family"] == "ltxv":
                    # LTXVPreprocess only when this ComfyUI has it (older builds don't).
                    if getattr(backend, "has_node", lambda _n: False)(workflows.PREPROCESS_NODE):
                        nodes.add(workflows.PREPROCESS_NODE)
                    else:
                        self._update(pid, cid, params_note="ComfyUI has no LTXVPreprocess node, so the start "
                                                           "image wasn't compressed.")
                graph = workflows.build_video(model, c["prompt"], c.get("negative_prompt", ""), c["seed"],
                                              brief["aspect_ratio"], start, seconds, overrides, nodes=nodes,
                                              quality=quality)
                try:
                    try:
                        outputs = backend.run(graph, progress, cancelled)
                    except ComfyValidationError as e:
                        if "SaveVideo" not in str(e) and "codec" not in str(e):
                            raise
                        graph = workflows.build_video(model, c["prompt"], c.get("negative_prompt", ""), c["seed"],
                                                      brief["aspect_ratio"], start, seconds, overrides,
                                                      legacy_save=True, nodes=nodes, quality=quality)
                        outputs = backend.run(graph, progress, cancelled)   # its out of memory is plain too
                except ComfyError as e:
                    if any(w in str(e).lower() for w in OOM_WORDS):
                        raise ComfyError(out_of_memory_message(model, seconds)) from e
                    raise
            data, fname = outputs[0]
            ext = Path(fname).suffix.lower() or (".png" if kind != "video" else ".mp4")
            name = f"{cid}{ext}"
            (self.projects.assets_dir(pid) / name).write_bytes(data)
            mtype = EXT_TYPES.get(ext, "application/octet-stream")
            size = media.image_size(data[:65536]) if mtype.startswith("image/") else None
            dims = {}
            if kind == "video":
                vd = workflows.describe_video(model, brief["aspect_ratio"], seconds, quality)
                dims = {"width": vd["width"], "height": vd["height"], "duration": vd["duration"], "fps": vd["fps"]}
                if quality:
                    dims["quality"] = quality
                if model.get("audio") is False:
                    dims["sound"] = False     # the model makes sound, but it is left out for now
            if size:
                dims.update(width=size[0], height=size[1])
            if kind == "video":
                used = workflows.clean_params(overrides)
                if used.get("img_compression") and workflows.PREPROCESS_NODE not in nodes:
                    used["img_compression"] = 0       # asked for, but this ComfyUI couldn't
                if used:
                    dims["params_used"] = used
            alike = []
            if kind == "video":
                # Measured before the clip shows as done, so the label arrives with it.
                try:
                    check, alike = self._measure_motion(pid, cid, self.projects.assets_dir(pid) / name)
                except Exception:  # noqa: BLE001 - a label must never fail a finished clip
                    traceback.print_exc()
                    check, alike = None, []
                if check:
                    dims["motion_check"] = check
            elapsed = round(time.time() - started, 1)
            self._update(pid, cid, status="done", stage="done", progress=1.0, file=name, media_type=mtype,
                         finished_at=now(), elapsed_seconds=elapsed, cold_start=cold, **dims)
            if alike:
                self._mark_alike(pid, cid, alike)
            if not getattr(backend, "mock", False) and not isinstance(backend, MockComfy):
                self.settings.record_time(self.stats_key(model, model["id"], c.get("quality")), elapsed, cold=cold)
            if model.get("free_after"):
                backend.free()     # ComfyUI keeps much of LTX 2.5's memory otherwise
                self._warm_model = None
            self._after_done(pid, cid)
        except Exception as e:  # noqa: BLE001
            was_cancelled = cid in self._cancel or str(e) == "Cancelled."
            if (not was_cancelled and isinstance(e, ComfyError) and str(e).startswith("Can't reach ComfyUI")
                    and not self.comfy_state(max_age=0)["ok"]):
                # ComfyUI went away (closed, or restarting): the job waits for it instead of failing. Counted
                # on the job: one that makes ComfyUI crash (out of memory) would crash it each time it opens
                # again, so the second time it fails in plain words.
                self._warm_model = None
                drops = int(c.get("comfy_drops") or 0) + 1
                if drops < COMFY_DROPS_LIMIT:
                    self._update(pid, cid, status="queued", stage="queued", progress=0.0, started_ts=None,
                                 started_at=None, error=None, waiting_for_comfy=True, comfy_drops=drops)
                    with self._qcond:
                        self._queue.insert(0, (pid, cid))
                    return
                e = ProjectError(comfy_crashed_message(model))
                self._update(pid, cid, comfy_drops=drops)
            if not isinstance(e, (ComfyError, ProjectError)):
                traceback.print_exc()
            self._warm_model = None   # a failed or stopped job may have left a model half loaded
            if model and not isinstance(e, ProjectError) and (model.get("free_after") or self.is_heavy_model(model)):
                try:
                    backend.free()   # a stopped or failed heavy job (image or video) leaves its memory behind too
                except Exception:  # noqa: BLE001
                    pass
            short, command = (None, None) if was_cancelled else split_fix(str(e))
            self._update(pid, cid, status="cancelled" if was_cancelled else "failed",
                         stage="cancelled" if was_cancelled else "failed",
                         error=None if was_cancelled else str(e), finished_at=now(),
                         # For the card: the words without the Terminal command, and the command itself
                         # (shown behind "How to get this model").
                         error_short=short if command else None, fix_command=command,
                         elapsed_seconds=round(time.time() - started, 1))
        if c.get("build_id"):   # the whole-video build takes its next step
            self._build_tick(pid)
            self._advance(pid)

    def _stand_in(self, model: dict, c: dict, taken=()) -> dict | None:
        """An installed model of the same kind to use instead of ``model`` (whose files are missing): the
        usual choice first (quick ones), then any installed one, quick before heavy, and none in ``taken``
        (already used by the round's other pictures). A scene made from approved pictures needs a model
        that takes pictures too. None when nothing fits."""
        inst = self.installed()
        if inst is None:
            return None
        kind = model["kind"]
        order = list(self._default_models(kind)) if kind in ("image", "video") else []
        rest = sorted(self.registry.list(kind), key=lambda m: self.is_heavy_model(m))
        order += [m["id"] for m in rest if m["id"] not in order]
        for mid in order:
            m = self.registry.get(mid)
            if not m or m["id"] == model["id"] or m["kind"] != kind or m["id"] in taken:
                continue
            if c.get("reference_image_ids") and not m.get("references"):
                continue
            if self._model_status(m, inst)["installed"]:
                return m
        return None

    def _log_note(self, pid: str, text: str) -> None:
        try:
            self.projects.mutate(pid, lambda p: self.projects.log(p, text))
        except KeyError:
            pass

    def check_memory(self, backend, model: dict) -> dict | None:
        """Before a job of a model that needs a lot of memory (``min_free_gb``): ask ComfyUI to free its
        memory, then read what it reports free. Too little: ``ProjectError`` with a plain message (nothing
        is restarted: the studio never restarts ComfyUI). Returns what ComfyUI reported, or None when it
        can't say (demo mode, an older ComfyUI), in which case the job just starts."""
        need = float(model.get("min_free_gb") or 0)
        read = getattr(backend, "memory", None)
        if not need or read is None:
            return None
        before = read()
        backend.free()           # always: LTX-Video 2B or an image model may still be loaded
        self._warm_model = None
        if before is None:
            return None
        mem = read() or before
        deadline = time.time() + self.memory_wait_seconds
        while True:
            mem = read() or mem
            if mem["free_gb"] >= need or time.time() >= deadline:
                break
            time.sleep(min(2.0, max(0.05, self.memory_wait_seconds / 10)))
        if mem["free_gb"] < need:
            raise ProjectError(low_memory_message(model, mem, need))
        return mem

    def video_params(self, model: dict, own: dict | None = None) -> dict:
        """The tunable values for a clip of ``model``: its own ``params`` (models.py / models.json), then
        the setting ``model_params`` for that model, then the clip's own (``scripts/real_test.py --sweep``)."""
        tuned = (self.settings.get("model_params") or {}).get(model["id"]) or {}
        return {**workflows.clean_params(model.get("params")), **workflows.clean_params(tuned),
                **workflows.clean_params(own)}

    def _measure_motion(self, pid: str, cid: str, path: Path) -> tuple[dict | None, list[str]]:
        """How much a finished clip moves (ffmpeg, tiny grey frames), as its label: ``barely_moves``
        below ``still_clip_below``, and ``alike``: other takes from the same image closer than
        ``alike_clips_below``. Only a label: nothing is redone by itself. A still scene the person asked
        for is never marked. ``(None, [])`` without ffmpeg."""
        samples = self._samples(pid, cid, path)
        if not samples:
            return None, []
        try:
            p = self.projects.get(pid)
        except KeyError:
            return None, []
        s, c = find_candidate(p or {}, cid)
        if not c:
            return None, []
        limits = motion.thresholds(self.settings)
        still = motion.wants_still(p["brief"], s, self._references(p["brief"]))
        result = motion.check(motion.movement(samples), still, limits)
        alike = []
        if not c.get("build_id") and not still:
            for o in s["videos"]:
                if o["id"] == cid or o["status"] != "done" or not o.get("file") or o.get("build_id") or \
                        o.get("source_image_id") != c.get("source_image_id") or is_rejected(o):
                    continue
                if c.get("quality_of") == o["id"] or o.get("quality_of") == cid:
                    continue   # a full-quality version is meant to look like its own preview
                other = self._samples(pid, o["id"], self.projects.asset_path(pid, o["file"]))
                if other and motion.compare(samples, other) < limits["alike_below"]:
                    alike.append(o["id"])
        result["alike"] = list(alike)
        return result, alike

    def _samples(self, pid: str, cid: str, path: Path | None) -> list | None:
        """The clip's motion samples, decoded once and kept in memory (keyed on the file's size and time,
        so a replaced file is decoded again). The "looks alike" check after each clip compares it with
        every other take of its image; without this, each of those was decoded again every time."""
        if not path:
            return None
        try:
            st = Path(path).stat()
        except OSError:
            return None
        key, stamp = (pid, cid), (st.st_size, st.st_mtime_ns)
        hit = self._motion_samples.get(key)
        if hit and hit[0] == stamp:
            self._motion_samples[key] = self._motion_samples.pop(key)     # most recently used last
            return hit[1]
        samples = motion.samples_of(path)
        if samples:
            self._motion_samples[key] = (stamp, samples)
            while len(self._motion_samples) > MOTION_CACHE:
                self._motion_samples.pop(next(iter(self._motion_samples)))
        return samples

    def _mark_alike(self, pid: str, cid: str, alike: list[str]) -> None:
        """The other takes look like this one too."""
        def fn(p):
            for oid in alike:
                _, o = find_candidate(p, oid)
                if o and isinstance(o.get("motion_check"), dict) and cid not in o["motion_check"].setdefault("alike", []):
                    o["motion_check"]["alike"].append(cid)
        try:
            self.projects.mutate(pid, fn)
        except KeyError:
            pass

    def _after_done(self, pid: str, cid: str) -> None:
        """When a round finishes, let the director review it automatically."""
        if not self.settings.get("auto_review"):
            return
        try:
            p = self.projects.get(pid)
        except KeyError:
            return
        if not p:
            return
        s, c = find_candidate(p, cid)
        if not c or c["kind"] not in ("image", "video") or c.get("build_id") or c.get("thing_id"):
            return   # a whole-video build makes one take per shot: nothing to compare
        items = s[c["kind"] + "s"]
        if any(x["status"] in ACTIVE for x in items) or sum(x["status"] == "done" for x in items) < 2:
            return
        if s.get(f"{c['kind']}_review") or p.get("busy"):
            return
        try:
            d = self.director(pid)
        except DirectorError:
            return
        if isinstance(d, OfflineDirector):
            return
        try:
            self.review(pid, s["id"], c["kind"])
        except ProjectError:
            pass
