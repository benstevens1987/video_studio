"""App settings persisted in ``<data_dir>/settings.json``.

``COMFY_DIR`` / ``COMFY_MODELS_DIR`` from the environment (the launch scripts set them) apply to this
run only: they win over settings.json while set, but are never written to it. Scripts can add their
own run-only values with ``Settings.override()``.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path

DEFAULTS = {
    "comfy_url": "http://127.0.0.1:8188",
    "comfy_dir": "",                    # the existing ComfyUI folder ("" = find it automatically)
    "models_dir": "",                   # its models folder ("" = <comfy_dir>/models, or found automatically)
    "file_overrides": {},               # {"file the studio wants": "installed file to use instead"}
    "only_installed_models": True,      # default rounds skip models whose files aren't installed
    "mock_mode": False,                 # demo mode: placeholder outputs, no ComfyUI needed
    "director_provider": "auto",        # auto | claude_cli | codex_cli | claude | offline
                                        # (auto: the Claude CLI if ready, else the Codex CLI if ready, else offline)
    "director_model": "claude-opus-5",  # the API director's model (provider "claude")
    "director_cli_model": "opus",       # the Claude CLI director's model: opus | sonnet | haiku | fable | a full name
    "director_effort": "high",          # low | medium | high | xhigh | max (both Claude directors)
    "claude_cli_path": "",              # the claude program ("" = find it on PATH and in the usual places)
    "director_cli_timeout_seconds": 300,  # time limit for one CLI director call (Claude or Codex)
    "director_codex_model": "",         # ChatGPT through the Codex CLI: "" = the CLI's own default, or a model name
    "director_codex_effort": "",        # "" = the model's default | minimal | low | medium | high | xhigh
    "codex_cli_path": "",               # the codex program ("" = find it on PATH and in the usual places)
    "anthropic_api_key": "",            # used only with director_provider "claude"
    "default_image_models": None,       # None = registry defaults
    "default_video_models": None,
    "clip_seconds": 3.0,
    "variations_per_model": 1,
    "clips_per_image": 2,               # example clips per approved image (spread across the video models)
    "shot_denoise": 0.7,                # whole-video build: how much of the approved image each new shot redraws (1.0 = text only)
    "concept_count": 3,
    "auto_review": True,                # director reviews each finished image round
    "free_memory_between_stages": True,  # unload image models before video models (unified memory)
    "monthly_budget_usd": 20.0,         # limit for director spend per calendar month (0 = no limit)
    "model_params": {},                 # per video model: {"ltxv_2b": {"strength": 1.0, "img_compression": 0}}
                                        # (workflows.TUNABLE says which values and their ranges)
    "still_clip_below": 4.0,            # a clip that moves less than this (0-255) is marked "Barely moves"
    "alike_clips_below": 4.0,           # two takes closer than this (0-255) are marked as looking alike
    "heavy_image_seconds": 180,         # an image model slower than this per picture on this Mac is "heavy"
                                        # (stronger model: never in a first round with quick ones ticked)
    "review_good_enough": 7,            # a reviewed image round whose best score (1-10) is below this is
                                        # "not good enough": the screen says so and offers fixes
}
EDITABLE = set(DEFAULTS)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PROVIDERS = ("auto", "claude_cli", "codex_cli", "claude", "offline")


def _running(avg: float, runs: int, seconds: float) -> float:
    """A running average over about the last 10 values."""
    n = min(int(runs or 0), 9)
    return round((float(avg) * n + float(seconds)) / (n + 1), 1)


class SettingsError(ValueError):
    pass


class Settings:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / "settings.json"
        self._lock = threading.Lock()
        self._data = dict(DEFAULTS)
        if os.environ.get("COMFYUI_URL"):
            self._data["comfy_url"] = os.environ["COMFYUI_URL"]
        saved = json.loads(self.path.read_text() or "{}") if self.path.exists() else {}
        self._data.update({k: v for k, v in saved.items() if k in DEFAULTS})
        # Run-only values: they win over settings.json but are never saved to it.
        self._overrides: dict = {}
        # The launch scripts pass the folders they found; an explicit env var wins over settings.json.
        for key, env in (("comfy_dir", "COMFY_DIR"), ("models_dir", "COMFY_MODELS_DIR")):
            if os.environ.get(env):
                self._overrides[key] = os.environ[env]
        # Director spend: all time (cost_usd, calls) and this calendar month (month_*; local time).
        self.usage = saved.get("_usage") or {"cost_usd": 0.0, "calls": 0}
        self.usage.setdefault("month", None)
        self.usage.setdefault("month_cost_usd", 0.0)
        self.usage.setdefault("month_calls", 0)
        self.usage.setdefault("unpriced_calls", 0)
        # CLI director calls (covered by the person's Claude or ChatGPT plan, never by the budget): calls
        # and tokens, in all and per provider (``plan_by_provider``: {"claude_cli": {...}, "codex_cli": {...}}).
        for k in ("plan_calls", "plan_input_tokens", "plan_output_tokens", "month_plan_calls",
                  "month_plan_input_tokens", "month_plan_output_tokens"):
            self.usage.setdefault(k, 0)
        self.usage.setdefault("plan_by_provider", {})
        # Measured tokens per kind of director call: {"model|action|effort": {calls, avg_text_input, avg_output}}.
        self.director_stats: dict = saved.get("_director_stats") or {}
        self._held = 0.0          # estimated cost of paid calls being sent right now
        self.clock = datetime.now  # tests replace it
        if os.environ.get("VIDEO_STUDIO_MOCK") in ("1", "true", "yes"):
            self._overrides["mock_mode"] = True  # this run only
        stats_path = Path(data_dir) / "model_stats.json"
        self.stats_path = stats_path
        self.model_stats: dict = json.loads(stats_path.read_text()) if stats_path.exists() else {}

    def get(self, key, default=None):
        if key in self._overrides:
            return self._overrides[key]
        return self._data.get(key, default)

    def all(self) -> dict:
        return {**self._data, **self._overrides}

    def override(self, values: dict) -> None:
        """Use these values for this run only (nothing is written to settings.json)."""
        with self._lock:
            self._overrides.update(values)

    def public(self) -> dict:
        d = self.all()
        key = d.pop("anthropic_api_key", "") or ""
        # The key is used only with director_provider "claude" (never as a fallback).
        d["anthropic_api_key_set"] = bool(key) or bool(os.environ.get("ANTHROPIC_API_KEY"))
        d["anthropic_api_key_hint"] = f"…{key[-4:]}" if len(key) > 8 else ""
        d["director_spend_usd"] = round(self.usage.get("cost_usd", 0.0), 4)
        d["director_calls"] = self.usage.get("calls", 0)
        d["director_budget"] = self.budget_state()
        d["director_plan_usage"] = self.plan_usage()   # CLI director calls: the plan's limits, not money
        from .director import model_price
        d["director_model_priced"] = model_price(d.get("director_model")) is not None
        return d

    def update(self, patch: dict) -> dict:
        clean = {}
        for k, v in (patch or {}).items():
            if k not in EDITABLE:
                continue
            if k == "director_effort" and v not in EFFORTS:
                raise SettingsError(f"Effort must be one of: {', '.join(EFFORTS)}.")
            if k == "director_provider" and v not in PROVIDERS:
                raise SettingsError(f"Director must be one of: {', '.join(PROVIDERS)}.")
            if k == "director_cli_model":
                from .cli_director import CLI_MODELS, valid_cli_model
                v = str(v or "").strip()
                if not valid_cli_model(v):
                    raise SettingsError(f"The Claude CLI model must be one of {', '.join(CLI_MODELS)} or a full model "
                                        f"name such as claude-sonnet-5.")
            if k == "director_codex_model":
                from .codex_director import valid_codex_model
                v = str(v or "").strip()
                if not valid_codex_model(v):
                    raise SettingsError("The ChatGPT model must be empty (the Codex CLI's own default) or a plain "
                                        "model name, as codex lists them under /model.")
            if k == "director_codex_effort":
                from .codex_director import CODEX_EFFORTS
                v = str(v or "").strip()
                if v and v not in CODEX_EFFORTS:
                    raise SettingsError(f"The ChatGPT effort must be empty (the model's default) or one of: "
                                        f"{', '.join(CODEX_EFFORTS)}.")
            if k in ("claude_cli_path", "codex_cli_path"):
                v = str(v or "").strip()
                p = Path(v).expanduser() if v else None
                if p is not None and not (p.is_file() and os.access(p, os.X_OK)):
                    raise SettingsError(f"No {'Claude' if k == 'claude_cli_path' else 'Codex'} CLI program at {v}.")
            if k == "director_cli_timeout_seconds":
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    raise SettingsError("director_cli_timeout_seconds must be 30 to 1800 seconds.") from None
                if isinstance(patch[k], bool) or not 30 <= v <= 1800:
                    raise SettingsError("director_cli_timeout_seconds must be 30 to 1800 seconds.")
            if k == "clip_seconds":
                v = float(v)
                if not 1 <= v <= 10:
                    raise SettingsError("Clip length must be 1-10 seconds.")
            if k == "clips_per_image":
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    raise SettingsError("clips_per_image must be between 1 and 4.") from None
                if isinstance(patch[k], bool) or not 1 <= v <= 4:
                    raise SettingsError("clips_per_image must be between 1 and 4.")
            if k == "shot_denoise":
                try:
                    v = round(float(v), 2)
                except (TypeError, ValueError):
                    raise SettingsError("shot_denoise must be a number from 0.3 to 1.0.") from None
                if isinstance(patch[k], bool) or not 0.3 <= v <= 1.0:
                    raise SettingsError("shot_denoise must be a number from 0.3 to 1.0.")
            if k in ("variations_per_model", "concept_count"):
                v = int(v)
                if not 1 <= v <= 6:
                    raise SettingsError(f"{k} must be between 1 and 6.")
            if k == "monthly_budget_usd":
                try:
                    v = round(float(v if v is not None else 0), 2)
                except (TypeError, ValueError):
                    raise SettingsError("The monthly budget must be an amount in US dollars (0 = no limit).") from None
                if isinstance(patch[k], bool) or not 0 <= v <= 100000:
                    raise SettingsError("The monthly budget must be an amount in US dollars (0 = no limit).")
            if k == "comfy_url" and not str(v).startswith(("http://", "https://")):
                raise SettingsError("ComfyUI URL must start with http:// or https://")
            if k in ("mock_mode", "auto_review", "free_memory_between_stages", "only_installed_models"):
                v = bool(v)
            if k in ("comfy_dir", "models_dir"):
                v = str(v or "").strip()
                if v and not Path(v).expanduser().is_dir():
                    raise SettingsError(f"Folder not found: {v}")
            if k == "model_params":
                from .workflows import TUNABLE, clean_params
                if not isinstance(v, dict) or not all(isinstance(a, str) and isinstance(b, dict) for a, b in v.items()):
                    raise SettingsError('model_params must map model ids to values, e.g. {"ltxv_2b": {"strength": 0.6}}.')
                for mid, vals in v.items():
                    for name, val in vals.items():
                        if name not in TUNABLE:
                            raise SettingsError(f"model_params: {name} can't be tuned (only {', '.join(TUNABLE)}).")
                        lo, hi, _ = TUNABLE[name]
                        try:
                            ok = not isinstance(val, bool) and lo <= float(val) <= hi
                        except (TypeError, ValueError):
                            ok = False
                        if not ok:
                            raise SettingsError(f"model_params: {name} must be a number from {lo} to {hi}.")
                v = {mid.strip(): clean_params(vals) for mid, vals in v.items() if mid.strip()}
            if k == "heavy_image_seconds":
                try:
                    v = int(round(float(v)))
                except (TypeError, ValueError):
                    raise SettingsError("heavy_image_seconds must be 30 to 3600 seconds.") from None
                if isinstance(patch[k], bool) or not 30 <= v <= 3600:
                    raise SettingsError("heavy_image_seconds must be 30 to 3600 seconds.")
            if k == "review_good_enough":
                try:
                    v = round(float(v), 1)
                except (TypeError, ValueError):
                    raise SettingsError("review_good_enough must be a score from 1 to 10.") from None
                if isinstance(patch[k], bool) or not 1 <= v <= 10:
                    raise SettingsError("review_good_enough must be a score from 1 to 10.")
            if k in ("default_image_models", "default_video_models") and v is not None:
                if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                    raise SettingsError(f"{k} must be a list of model ids (or null for the defaults).")
                v = list(dict.fromkeys(x.strip() for x in v if x.strip())) or None
            if k in ("still_clip_below", "alike_clips_below"):
                try:
                    v = round(float(v), 2)
                except (TypeError, ValueError):
                    raise SettingsError(f"{k} must be a number from 0 to 255.") from None
                if isinstance(patch[k], bool) or not 0 <= v <= 255:
                    raise SettingsError(f"{k} must be a number from 0 to 255.")
            if k == "file_overrides":
                if not isinstance(v, dict) or not all(isinstance(a, str) and isinstance(b, str) for a, b in v.items()):
                    raise SettingsError('file_overrides must map file names to file names, e.g. {"a.safetensors": "b.safetensors"}.')
                v = {a.strip(): b.strip() for a, b in v.items() if a.strip() and b.strip()}
            clean[k] = v
        with self._lock:
            self._data.update(clean)
            for k in clean:  # a value set here (e.g. in the Settings screen) replaces a run-only one
                self._overrides.pop(k, None)
            self._save()
        return self.public()

    # -- director spend and the monthly budget ------------------------------------------------
    def _month(self) -> str:
        return self.clock().strftime("%Y-%m")

    def _roll(self) -> None:
        """Start the month's count again when a new calendar month begins (call under the lock)."""
        m = self._month()
        if self.usage.get("month") != m:
            self.usage.update({"month": m, "month_cost_usd": 0.0, "month_calls": 0, "unpriced_calls": 0,
                               "month_plan_calls": 0, "month_plan_input_tokens": 0, "month_plan_output_tokens": 0})

    def budget_limit(self) -> float:
        try:
            return max(0.0, float(self.get("monthly_budget_usd") or 0))
        except (TypeError, ValueError):
            return 0.0

    def budget_state(self, extra_usd: float = 0.0) -> dict:
        """This month's director spend against the budget. ``extra_usd``: a call or round about to start."""
        with self._lock:
            self._roll()
            spent = self.usage["month_cost_usd"]
            held = self._held
            calls, unpriced = self.usage["month_calls"], self.usage["unpriced_calls"]
            month = self.usage["month"]
        limit = self.budget_limit()
        remaining = max(0.0, limit - spent - held) if limit else None
        fits = not limit or spent + held + extra_usd <= limit + 1e-9
        return {"month": month, "monthly_budget_usd": limit or 0.0, "limited": bool(limit),
                "spent_usd": round(spent, 4), "in_progress_usd": round(held, 4),
                "remaining_usd": None if remaining is None else round(remaining, 4),
                "calls": calls, "unpriced_calls": unpriced, "fits": fits}

    def reserve(self, estimate_usd: float | None, model: str = "", action: str = "",
                max_usd: float | None = None) -> float:
        """Hold the most a paid call about to be sent can cost (``max_usd``: its known input plus
        max_tokens of output; ``estimate_usd`` when not given), or stop it (BudgetError) when that
        could take this month's director spend past the budget. ``estimate_usd`` is the typical
        cost, shown to people. Returns the amount held."""
        from .director import BudgetError
        limit = self.budget_limit()
        most = estimate_usd if max_usd is None else max_usd
        with self._lock:
            self._roll()
            if not limit:
                most = most or 0.0
                self._held += most
                return most
            if most is None:
                raise BudgetError(
                    f"The studio doesn't know what the director model {model or '(none set)'} costs, so it "
                    f"can't keep to your monthly budget of ${limit:.2f}. Nothing was sent. Choose a listed "
                    f"model in Settings, or set the budget to 0 for no limit.")
            spent = self.usage["month_cost_usd"] + self._held
            if spent + most > limit + 1e-9:
                left = max(0.0, limit - spent)
                cost = f"could cost up to ${most:.2f}" if estimate_usd is None or most - estimate_usd < 0.005 else \
                    f"usually costs about ${estimate_usd:.2f}, but a long answer could cost up to ${most:.2f}"
                raise BudgetError(
                    f"Stopped before asking the director: this step {cost}, and only ${left:.2f} of your "
                    f"${limit:.2f} monthly budget is left (${self.usage['month_cost_usd']:.2f} spent this month), "
                    f"so the studio won't risk going over it. Nothing was sent or charged. Raise the budget in "
                    f"Settings, switch to the free offline director, or wait until next month.")
            self._held += most
            return most

    def settle(self, hold: float | None, cost: float | None, usage: dict | None = None) -> None:
        """A paid call has ended: drop its hold and count what it really cost (None = unpriced)."""
        with self._lock:
            self._held = max(0.0, self._held - (hold or 0.0))
            if usage is None:  # never sent, or failed before an answer: nothing to count
                return
            self._roll()
            self.usage["calls"] = self.usage.get("calls", 0) + 1
            self.usage["month_calls"] += 1
            if cost is None or usage.get("priced") is False:
                self.usage["unpriced_calls"] += 1
            if cost is not None:
                self.usage["cost_usd"] = round(self.usage.get("cost_usd", 0.0) + cost, 6)
                self.usage["month_cost_usd"] = round(self.usage["month_cost_usd"] + cost, 6)
            self._learn(usage)
            self._save()

    def record_plan_call(self, usage: dict, provider: str = "claude_cli") -> None:
        """A CLI director call has ended (the Claude CLI or the Codex CLI): count it and its tokens.
        It is covered by the person's plan, so it is never added to the month's spend and never held
        against the budget. (The Claude CLI's ``api_equivalent_usd`` is only what it would cost at API
        prices: not counted as money.)"""
        with self._lock:
            self._roll()
            inp, out = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
            for pre in ("plan_", "month_plan_"):
                self.usage[pre + "calls"] += 1
                self.usage[pre + "input_tokens"] += inp
                self.usage[pre + "output_tokens"] += out
            per = self.usage["plan_by_provider"].setdefault(provider, {})
            if per.get("month") != self.usage["month"]:
                per.update(month=self.usage["month"], month_calls=0, month_input_tokens=0, month_output_tokens=0)
            for pre in ("", "month_"):
                per[pre + "calls"] = per.get(pre + "calls", 0) + 1
                per[pre + "input_tokens"] = per.get(pre + "input_tokens", 0) + inp
                per[pre + "output_tokens"] = per.get(pre + "output_tokens", 0) + out
            self._learn(usage)
            self._save()

    def plan_usage(self) -> dict:
        with self._lock:
            self._roll()
            u = self.usage
            per = {}
            for name, x in (u.get("plan_by_provider") or {}).items():
                this = x.get("month") == u["month"]
                per[name] = {"calls": x.get("calls", 0), "input_tokens": x.get("input_tokens", 0),
                             "output_tokens": x.get("output_tokens", 0),
                             "month_calls": x.get("month_calls", 0) if this else 0,
                             "month_input_tokens": x.get("month_input_tokens", 0) if this else 0,
                             "month_output_tokens": x.get("month_output_tokens", 0) if this else 0}
            return {"calls": u["plan_calls"], "input_tokens": u["plan_input_tokens"],
                    "output_tokens": u["plan_output_tokens"], "month": u["month"], "month_calls": u["month_plan_calls"],
                    "month_input_tokens": u["month_plan_input_tokens"],
                    "month_output_tokens": u["month_plan_output_tokens"], "by_provider": per}

    def add_usage(self, cost: float) -> None:
        """Count a call's cost (older callers; director calls use reserve/settle)."""
        self.settle(None, cost, {})

    def _learn(self, usage: dict) -> None:
        from .director import IMAGE_TOKENS
        if not usage.get("action"):
            return
        # Under the model that was asked for (not a fallback that answered), so estimates find it.
        key = f"{usage.get('requested_model') or usage.get('model')}|{usage['action']}|{usage.get('effort')}"
        text_in = max(0, usage.get("input_tokens", 0) - usage.get("images", 0) * IMAGE_TOKENS)
        st = self.director_stats.setdefault(key, {"calls": 0, "avg_text_input": text_in,
                                                  "avg_output": usage.get("output_tokens", 0)})
        n = min(st["calls"], 9)  # a running average over about the last 10 calls
        st["avg_text_input"] = round((st["avg_text_input"] * n + text_in) / (n + 1))
        st["avg_output"] = round((st["avg_output"] * n + usage.get("output_tokens", 0)) / (n + 1))
        st["calls"] += 1

    def director_stat(self, model: str, action: str, effort: str) -> dict | None:
        with self._lock:
            st = self.director_stats.get(f"{model}|{action}|{effort}")
            return dict(st) if st else None

    def record_time(self, model_id: str, seconds: float, cold: bool = False) -> None:
        """Keep a job's time: a running average over about the last 10 runs (``avg_seconds``, every run),
        and apart from it the warm runs (``warm_avg_seconds``) and the cold ones, whose time includes loading
        the model from disk (``cold_avg_seconds``). A model's first run after the studio starts, after
        another model or after memory was freed is cold, so one slow first picture can't make a quick model
        look heavy (``Studio.tier_seconds`` reads the warm runs only)."""
        with self._lock:
            s = self.model_stats.setdefault(model_id, {"runs": 0, "avg_seconds": seconds})
            if "warm_runs" not in s:   # kept before warm and cold were told apart: counted as warm
                s.update(warm_runs=s["runs"], warm_avg_seconds=s["avg_seconds"], cold_runs=0)
            s["avg_seconds"] = _running(s["avg_seconds"], s["runs"], seconds)
            s["runs"] += 1
            part = "cold" if cold else "warm"
            s[f"{part}_avg_seconds"] = _running(s.get(f"{part}_avg_seconds", seconds), s[f"{part}_runs"], seconds)
            s[f"{part}_runs"] += 1
            self.stats_path.write_text(json.dumps(self.model_stats, indent=2))

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**self._data, "_usage": self.usage, "_director_stats": self.director_stats},
                                  indent=2))
        tmp.replace(self.path)
