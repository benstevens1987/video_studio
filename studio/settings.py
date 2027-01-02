"""App settings persisted in ``<data_dir>/settings.json``.

``COMFY_DIR`` / ``COMFY_MODELS_DIR`` from the environment (the launch scripts set them) apply to this
run only: they win over settings.json while set, but are never written to it. Scripts can add their
own run-only values with ``Settings.override()``.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

DEFAULTS = {
    "comfy_url": "http://127.0.0.1:8188",
    "comfy_dir": "",                    # the existing ComfyUI folder ("" = find it automatically)
    "models_dir": "",                   # its models folder ("" = <comfy_dir>/models, or found automatically)
    "file_overrides": {},               # {"file the studio wants": "installed file to use instead"}
    "only_installed_models": True,      # default rounds skip models whose files aren't installed
    "mock_mode": False,                 # demo mode: placeholder outputs, no ComfyUI needed
    "director_provider": "auto",        # auto | claude | offline
    "director_model": "claude-opus-5",
    "director_effort": "high",          # low | medium | high | xhigh | max
    "anthropic_api_key": "",
    "default_image_models": None,       # None = registry defaults
    "default_video_models": None,
    "clip_seconds": 3.0,
    "variations_per_model": 1,
    "clips_per_image": 2,               # example clips per approved image (spread across the video models)
    "concept_count": 3,
    "auto_review": True,                # director reviews each finished image round
    "free_memory_between_stages": True,  # unload image models before video models (unified memory)
    "monthly_budget_usd": 20.0,         # soft limit shown in the UI for director spend
}
EDITABLE = set(DEFAULTS)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PROVIDERS = ("auto", "claude", "offline")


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
        self.usage = saved.get("_usage") or {"cost_usd": 0.0, "calls": 0}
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
        d["anthropic_api_key_set"] = bool(key) or bool(os.environ.get("ANTHROPIC_API_KEY"))
        d["anthropic_api_key_hint"] = f"…{key[-4:]}" if len(key) > 8 else ""
        d["director_spend_usd"] = round(self.usage.get("cost_usd", 0.0), 4)
        d["director_calls"] = self.usage.get("calls", 0)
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
            if k in ("variations_per_model", "concept_count"):
                v = int(v)
                if not 1 <= v <= 6:
                    raise SettingsError(f"{k} must be between 1 and 6.")
            if k == "comfy_url" and not str(v).startswith(("http://", "https://")):
                raise SettingsError("ComfyUI URL must start with http:// or https://")
            if k in ("mock_mode", "auto_review", "free_memory_between_stages", "only_installed_models"):
                v = bool(v)
            if k in ("comfy_dir", "models_dir"):
                v = str(v or "").strip()
                if v and not Path(v).expanduser().is_dir():
                    raise SettingsError(f"Folder not found: {v}")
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

    def add_usage(self, cost: float) -> None:
        with self._lock:
            self.usage["cost_usd"] = self.usage.get("cost_usd", 0.0) + cost
            self.usage["calls"] = self.usage.get("calls", 0) + 1
            self._save()

    def record_time(self, model_id: str, seconds: float) -> None:
        with self._lock:
            s = self.model_stats.setdefault(model_id, {"runs": 0, "avg_seconds": seconds})
            s["avg_seconds"] = round((s["avg_seconds"] * min(s["runs"], 9) + seconds) / (min(s["runs"], 9) + 1), 1)
            s["runs"] += 1
            self.stats_path.write_text(json.dumps(self.model_stats, indent=2))

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**self._data, "_usage": self.usage}, indent=2))
        tmp.replace(self.path)
