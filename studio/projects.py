"""Video projects (adverts, short films, music videos, explainers...): brief -> concepts -> shots -> image candidates -> video candidates -> export.

Each project is ``<data_dir>/projects/<id>/project.json`` with generated files
in ``<data_dir>/projects/<id>/assets/``. Every change bumps a global event
sequence so the server can push live updates (Server-Sent Events).
"""
from __future__ import annotations

import copy
import json
import re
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


# Words that name the kind of video, matched as whole words/phrases against the description
# when no video_type is given (hyphens count as spaces, so "short-film" matches "short film").
# STRONG phrases name the kind outright and are checked first, so "a documentary about a
# commercial fishing crew" is a documentary. Advert words come next, so "a lyrical ad for X" stays
# an advert. Then a filled-in product or brand means an advert; WEAK words only hint at the kind,
# so a brief with a product set and "the story of our brand" stays an advert.
ADVERT_WORDS = ("advert", "adverts", "advertisement", "advertising", "commercial", "ad", "ads", "promo",
                "promotional")
STRONG_TYPE_WORDS = (
    ("music_video", ("music video",)),
    ("explainer", ("explainer", "how to", "tutorial")),
    ("documentary", ("documentary",)),
    ("short_film", ("short film",)),
    ("social", ("tiktok", "social clip", "social post")),
)
WEAK_TYPE_WORDS = (
    ("music_video", ("song", "lyric", "lyrics", "lyrical")),
    ("explainer", ("explain", "explains", "explaining")),
    ("documentary", ("portrait of",)),
    ("short_film", ("film about", "story about", "story of", "narrative")),
    ("social", ("reel", "reels")),
)


def _match_text(text: str) -> str:
    """Lower-case, with hyphens treated as spaces."""
    return (text or "").lower().replace("-", " ")


def _has_word(text: str, words) -> bool:
    text = _match_text(text)
    return any(re.search(r"(?<!\w)" + re.escape(_match_text(w)) + r"(?!\w)", text) for w in words)


def _has_advert_fields(brief: dict) -> bool:
    brand = brief.get("brand") or {}
    return bool(brief.get("product") or brand.get("name") or brand.get("cta") or brand.get("tagline"))


def infer_video_type(brief: dict) -> str:
    """Guess the kind of video when none was given (see ADVERT_WORDS / STRONG_TYPE_WORDS /
    WEAK_TYPE_WORDS): strong words, then advert words, then a filled-in product or brand means an
    advert, then weak words, else 'other'."""
    text = _match_text(brief.get("description") or "")
    for kind, words in STRONG_TYPE_WORDS:
        if _has_word(text, words):
            return kind
    if _has_word(text, ADVERT_WORDS):
        return "advert"
    if _has_advert_fields(brief):
        return "advert"
    for kind, words in WEAK_TYPE_WORDS:
        if _has_word(text, words):
            return kind
    return "other"


def normalise_video_type(value) -> str:
    """'Short film' / 'short-film' -> 'short_film'; empty or None -> ''."""
    return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


def video_type_of(brief: dict) -> str:
    """The brief's kind of video. An empty or missing video_type means an advert (projects saved
    before video types existed were all adverts)."""
    vt = normalise_video_type((brief or {}).get("video_type"))
    return vt if vt in VIDEO_TYPES else "advert"


def is_advert(brief: dict) -> bool:
    return video_type_of(brief) == "advert"


def wants_end_card(brief: dict) -> bool:
    b = brief or {}
    return bool(b["end_card"]) if b.get("end_card") is not None else is_advert(b)


def upgrade_brief(b: dict) -> dict:
    """Fill fields added after a project was saved. Older projects were all adverts."""
    b["video_type"] = video_type_of(b)
    for k in ("end_card", "ad_copy"):
        if b.get(k) is None:
            b[k] = is_advert(b)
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
    # An empty or null video_type counts as "not given": keep the current type on an update
    # (empty on an old project = advert), or guess it from the description for a new project.
    old_type = video_type_of(base) if base is not None else None
    vt = normalise_video_type(data.get("video_type"))
    if vt:
        if vt not in VIDEO_TYPES:
            raise ProjectError(f"video_type must be one of: {', '.join(VIDEO_TYPES)}.")
        b["video_type"] = vt
    elif old_type:
        b["video_type"] = old_type
    else:
        b["video_type"] = infer_video_type(b)
    type_changed = old_type is not None and b["video_type"] != old_type
    for k in ("end_card", "ad_copy"):
        if data.get(k) is not None:
            b[k] = _bool(data[k])
        elif b.get(k) is None or type_changed:
            # Default follows the kind of video: on for adverts, off for everything else. It is
            # reset only when the type really changes, so the person's own choice survives.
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
                "product": p["brief"].get("product"), "video_type": video_type_of(p["brief"]),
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
