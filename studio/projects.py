"""Video projects (adverts, short films, music videos, explainers...): brief -> concepts -> shots -> image candidates -> video candidates -> export.

Each project is ``<data_dir>/projects/<id>/project.json`` with generated files
in ``<data_dir>/projects/<id>/assets/``. Every change bumps a global event
sequence so the server can push live updates (Server-Sent Events).
"""
from __future__ import annotations

import copy
import json
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

ASPECTS = ("16:9", "9:16", "1:1", "4:5")
PLATFORMS = {
    "instagram_reel": {"label": "Instagram Reels / TikTok / Shorts", "aspect_ratio": "9:16"},
    "instagram_story": {"label": "Instagram / Facebook Story", "aspect_ratio": "9:16"},
    "instagram_feed": {"label": "Instagram / Facebook feed", "aspect_ratio": "4:5"},
    "square": {"label": "Square social post", "aspect_ratio": "1:1"},
    "youtube": {"label": "YouTube / website / TV", "aspect_ratio": "16:9"},
    "linkedin": {"label": "LinkedIn feed", "aspect_ratio": "1:1"},
}
TONES = ("premium", "playful", "bold", "warm", "minimal", "cinematic", "energetic", "trustworthy", "luxurious")
ACTIVE = ("queued", "running")
VIDEO_TYPES = {
    "advert": "Advert / commercial",
    "short_film": "Short film / story",
    "music_video": "Music video",
    "explainer": "Explainer / how-to",
    "documentary": "Documentary / portrait",
    "social": "Social clip",
    "other": "Something else",
}
END_CARD_SECONDS = 2.5  # length of the export end card (see media.export_ad)


class ProjectError(ValueError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


TYPE_KEYWORDS = (  # checked in order against the description when no video_type is given
    ("music_video", ("music video", "song", "lyric")),
    ("explainer", ("explainer", "how to", "how-to", "tutorial", "explain")),
    ("documentary", ("documentary", "portrait of")),
    ("short_film", ("short film", "film about", "story about", "story of", "narrative")),
    ("advert", ("advert", "commercial", "an ad ", "an ad for", "promo")),
    ("social", ("tiktok", "reel", "social clip", "social post")),
)


def infer_video_type(brief: dict) -> str:
    """Guess the kind of video when none was given: from the description's wording, else
    product/brand/CTA fields mean an advert, else 'other'."""
    text = f" {(brief.get('description') or '').lower()} "
    for kind, words in TYPE_KEYWORDS:
        if any(w in text for w in words):
            return kind
    brand = brief.get("brand") or {}
    if brief.get("product") or brand.get("name") or brand.get("cta") or brand.get("tagline"):
        return "advert"
    return "other"


def is_advert(brief: dict) -> bool:
    return (brief or {}).get("video_type", "advert") == "advert"


def wants_end_card(brief: dict) -> bool:
    b = brief or {}
    return bool(b["end_card"]) if b.get("end_card") is not None else is_advert(b)


def wants_ad_copy(brief: dict) -> bool:
    b = brief or {}
    return bool(b["ad_copy"]) if b.get("ad_copy") is not None else is_advert(b)


def upgrade_brief(b: dict) -> dict:
    """Fill fields added after a project was saved. Older projects were all adverts."""
    b.setdefault("video_type", "advert")
    b.setdefault("end_card", is_advert(b))
    b.setdefault("ad_copy", is_advert(b))
    b.setdefault("duration_seconds", 15)
    return b


def _bool(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def clean_brief(data: dict, base: dict | None = None) -> dict:
    b = copy.deepcopy(base or {})
    data = dict(data or {})
    if "idea" in data and "description" not in data:
        data["description"] = data["idea"]  # a plain description of the video
    for k in ("product", "description", "audience", "message", "tone", "style_notes", "avoid", "platform"):
        if k in data:
            b[k] = str(data[k] or "").strip()[:2000]
    if "aspect_ratio" in data or "platform" in data:
        aspect = data.get("aspect_ratio") or PLATFORMS.get(b.get("platform") or "", {}).get("aspect_ratio") \
            or b.get("aspect_ratio") or "16:9"
        if aspect not in ASPECTS:
            raise ProjectError(f"Aspect ratio must be one of: {', '.join(ASPECTS)}.")
        b["aspect_ratio"] = aspect
    b.setdefault("aspect_ratio", "16:9")
    if "brand" in data:
        brand = data.get("brand") or {}
        if not isinstance(brand, dict):
            raise ProjectError("brand must be an object.")
        colors = brand.get("colors") or []
        if isinstance(colors, str):
            colors = [c.strip() for c in colors.split(",") if c.strip()]
        b["brand"] = {"name": str(brand.get("name") or "").strip(), "tagline": str(brand.get("tagline") or "").strip(),
                      "cta": str(brand.get("cta") or "").strip(), "colors": [str(c)[:30] for c in colors][:8],
                      "logo_reference_id": brand.get("logo_reference_id") or None}
    b.setdefault("brand", {"name": "", "tagline": "", "cta": "", "colors": [], "logo_reference_id": None})
    if "reference_ids" in data:
        ids = data.get("reference_ids") or []
        if not isinstance(ids, list):
            raise ProjectError("reference_ids must be a list.")
        b["reference_ids"] = [str(i) for i in ids]
    b.setdefault("reference_ids", [])
    if "duration_seconds" in data:
        try:
            b["duration_seconds"] = max(3, min(60, int(data.get("duration_seconds") or 15)))
        except (TypeError, ValueError):
            raise ProjectError("duration_seconds must be a number.")
    b.setdefault("duration_seconds", 15)
    if data.get("video_type") is not None:
        vt = str(data.get("video_type") or "").strip().lower().replace(" ", "_").replace("-", "_")
        if vt not in VIDEO_TYPES:
            raise ProjectError(f"video_type must be one of: {', '.join(VIDEO_TYPES)}.")
        b["video_type"] = vt
    elif not b.get("video_type"):
        b["video_type"] = infer_video_type(b)
    for k in ("end_card", "ad_copy"):
        if k in data and data[k] is not None:
            b[k] = _bool(data[k])
        elif k not in b or ("video_type" in data and k not in data):
            # Default follows the kind of video: on for adverts, off for everything else.
            b[k] = is_advert(b)
    return b


def _title_from(text: str | None, words: int = 8) -> str:
    w = (text or "").split()
    return " ".join(w[:words]) + ("…" if len(w) > words else "")


def new_candidate(kind: str, model_id: str, prompt: str, negative: str = "", seed: int | None = None,
                  **extra) -> dict:
    import random
    return {
        "id": new_id(), "kind": kind, "model_id": model_id, "prompt": prompt, "negative_prompt": negative,
        "seed": random.randint(0, 2**32 - 1) if seed is None else int(seed),
        "status": "queued", "progress": 0.0, "stage": "queued", "error": None,
        "file": None, "media_type": None, "width": None, "height": None, "duration": None,
        "created_at": now(), "started_at": None, "finished_at": None, "elapsed_seconds": None,
        "review": None, "favorite": False, "source": "generated", "parent_id": None, **extra,
    }


def new_shot(index: int, description: str = "", camera: str = "") -> dict:
    return {"id": new_id(), "index": index, "description": description, "camera": camera,
            "image_prompts": {}, "video_prompts": {}, "images": [], "videos": [],
            "chosen_image_id": None, "chosen_video_id": None, "image_review": None, "video_review": None}


def shot_stage(shot: dict) -> str:
    imgs, vids = shot.get("images", []), shot.get("videos", [])
    if shot.get("chosen_video_id"):
        return "done"
    if shot.get("chosen_image_id"):
        if any(v["status"] in ACTIVE for v in vids):
            return "generating_videos"
        if any(v["status"] == "done" for v in vids):
            return "pick_video"
        return "videos_needed"
    if any(i["status"] in ACTIVE for i in imgs):
        return "generating_images"
    if any(i["status"] == "done" for i in imgs):
        return "pick_image"
    return "images_needed"


def project_stage(p: dict) -> str:
    if not p.get("concepts"):
        return "brief"
    if not p.get("concept_id"):
        return "concepts"
    shots = p.get("shots") or []
    if shots and all(s.get("chosen_video_id") for s in shots):
        return "finish"
    return shot_stage(shots[0]) if shots else "concepts"


def find_candidate(p: dict, cid: str):
    for s in p.get("shots", []):
        for c in s["images"] + s["videos"]:
            if c["id"] == cid:
                return s, c
    return None, None


class ProjectStore:
    def __init__(self, data_dir):
        self.root = Path(data_dir) / "projects"
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.seq = 0
        self.events: list[tuple[int, str]] = []
        self._projects: dict[str, dict] = {}
        for f in sorted(self.root.glob("*/project.json")):
            try:
                p = json.loads(f.read_text())
                upgrade_brief(p.setdefault("brief", {}))
                self._projects[p["id"]] = p
            except (ValueError, KeyError):
                continue

    # -- paths -------------------------------------------------------------
    def assets_dir(self, pid: str) -> Path:
        d = self.root / pid / "assets"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def asset_path(self, pid: str, name: str) -> Path | None:
        if not name or "/" in name or "\\" in name or name.startswith("."):
            return None
        return self.root / pid / "assets" / name

    # -- persistence -------------------------------------------------------
    def _save(self, p: dict, persist: bool = True) -> None:
        p["updated_at"] = now()
        self.seq += 1
        p["version"] = self.seq
        self.events.append((self.seq, p["id"]))
        del self.events[:-500]
        if persist:
            d = self.root / p["id"]
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / "project.tmp"
            tmp.write_text(json.dumps(p, indent=2))
            tmp.replace(d / "project.json")
        self.changed.notify_all()

    def wait_for_events(self, after: int, timeout: float = 15.0) -> tuple[int, list[str]]:
        with self.changed:
            if self.seq <= after:
                self.changed.wait(timeout)
            ids = sorted({pid for seq, pid in self.events if seq > after})
            return self.seq, ids

    # -- queries -----------------------------------------------------------
    def list(self) -> list[dict]:
        with self.lock:
            items = sorted(self._projects.values(), key=lambda p: p["updated_at"], reverse=True)
            return [self.summary(p) for p in items]

    def summary(self, p: dict) -> dict:
        thumb = None
        for s in p.get("shots", []):
            for cid in (s.get("chosen_image_id"),):
                c = next((c for c in s["images"] if c["id"] == cid), None)
                if c and c.get("file"):
                    thumb = f"/projects/{p['id']}/assets/{c['file']}"
                    break
            if thumb:
                break
        if not thumb:
            c = next((c for s in p.get("shots", []) for c in s["images"] if c.get("file")), None)
            thumb = f"/projects/{p['id']}/assets/{c['file']}" if c else None
        return {"id": p["id"], "name": p["name"], "created_at": p["created_at"], "updated_at": p["updated_at"],
                "stage": project_stage(p), "aspect_ratio": p["brief"].get("aspect_ratio"),
                "product": p["brief"].get("product"), "video_type": p["brief"].get("video_type", "advert"),
                "thumbnail_url": thumb, "shots": len(p.get("shots", [])),
                "busy": bool(p.get("busy")), "director_cost_usd": p["director_usage"]["cost_usd"]}

    def get(self, pid: str) -> dict | None:
        with self.lock:
            p = self._projects.get(pid)
            return self.view(p) if p else None

    def raw(self, pid: str) -> dict:
        p = self._projects.get(pid)
        if not p:
            raise KeyError(pid)
        return p

    def view(self, p: dict) -> dict:
        v = copy.deepcopy(p)
        v["stage"] = project_stage(p)
        for s in v.get("shots", []):
            s["stage"] = shot_stage(s)
            for c in s["images"] + s["videos"]:
                c["file_url"] = f"/projects/{p['id']}/assets/{c['file']}" if c.get("file") else None
        for e in v.get("exports", []):
            e["file_url"] = f"/projects/{p['id']}/assets/{e['file']}" if e.get("file") else None
        return v

    # -- mutations ---------------------------------------------------------
    def create(self, data: dict) -> dict:
        brief = clean_brief(data.get("brief") or data)
        name = str(data.get("name") or brief.get("product") or _title_from(brief.get("description"))
                   or ("Untitled ad" if is_advert(brief) else "Untitled video")).strip()[:120]
        p = {"id": new_id(), "name": name, "created_at": now(), "updated_at": now(), "version": 0,
             "brief": brief, "concepts": [], "concept_id": None, "shots": [], "copy": None, "exports": [],
             "busy": None, "last_error": None, "activity": [],
             "director_usage": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "calls": 0},
             "options": {"image_models": data.get("image_models"), "video_models": data.get("video_models")}}
        with self.lock:
            self._projects[p["id"]] = p
            self.log(p, "Project created.")
            self._save(p)
            return self.view(p)

    def mutate(self, pid: str, fn, persist: bool = True):
        """Run ``fn(project)`` under the lock and save. Returns fn's result."""
        with self.lock:
            p = self.raw(pid)
            result = fn(p)
            self._save(p, persist)
            return result

    def delete(self, pid: str) -> bool:
        with self.lock:
            if self._projects.pop(pid, None) is None:
                return False
            shutil.rmtree(self.root / pid, ignore_errors=True)
            self.seq += 1
            self.events.append((self.seq, pid))
            self.changed.notify_all()
            return True

    def duplicate(self, pid: str) -> dict:
        with self.lock:
            src = self.raw(pid)
            return self.create({"name": f"{src['name']} (copy)", "brief": src["brief"], **src.get("options", {})})

    @staticmethod
    def log(p: dict, text: str) -> None:
        p.setdefault("activity", []).append({"at": now(), "text": text})
        del p["activity"][:-200]
