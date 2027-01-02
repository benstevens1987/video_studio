"""Video projects (adverts, short films, music videos, explainers...): brief -> concepts -> shots -> image candidates -> video candidates -> export.

Each project is ``<data_dir>/projects/<id>/project.json`` with generated files
in ``<data_dir>/projects/<id>/assets/``. Every change bumps a global event
sequence so the server can push live updates (Server-Sent Events).
"""
from __future__ import annotations

from .errors import NotFound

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


def end_card_choice(payload: dict) -> bool | None:
    """``end_card`` from a request: True, False, or None when it isn't given. Anything else (a
    string, a number, null) is refused, so "false" can never turn the end card on."""
    if "end_card" not in (payload or {}):
        return None
    v = payload["end_card"]
    if not isinstance(v, bool):
        raise ProjectError("end_card must be true or false.")
    return v


class ProjectError(ValueError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


# Words that name the kind of video, matched as whole words/phrases against the description
# when no video_type is given (hyphens count as spaces, so "short-film" matches "short film").
# Order:
#   1. a kind word used to describe an advert ("an explainer ad", "a documentary-style commercial")
#      means an advert;
#   2. STRONG phrases name the kind outright, so "a documentary about a commercial fishing crew" is
#      a documentary;
#   3. advert words, so "a lyrical ad for X" or "a 15s TikTok ad" is an advert. An advert word that
#      is negated ("no ads", "ad-free", "non-commercial", "not an advert") doesn't count;
#   4. a filled-in product or brand means an advert;
#   5. WEAK words only hint at the kind (a platform such as TikTok is one), so a brief with a product
#      set and "the story of our brand" stays an advert.
ADVERT_WORDS = ("advert", "adverts", "advertisement", "advertisements", "advertising", "commercial",
                "commercials", "ad", "ads", "promo", "promos", "promotional")
STRONG_TYPE_WORDS = (
    ("music_video", ("music video",)),
    ("explainer", ("explainer", "how to", "tutorial")),
    ("documentary", ("documentary",)),
    ("short_film", ("short film",)),
    ("social", ("social clip", "social post")),
)
WEAK_TYPE_WORDS = (
    ("music_video", ("song", "lyric", "lyrics", "lyrical")),
    ("explainer", ("explain", "explains", "explaining")),
    ("documentary", ("portrait of",)),
    ("short_film", ("film about", "story about", "story of", "narrative")),
    ("social", ("tiktok", "reel", "reels")),
)
# Words between a kind word and the advert word it describes ("explainer video ad").
_KIND_MODIFIERS = r"(?:\s+(?:style|styled|type|video|videos|clip|film))*"
# Before an advert word: "no ads", "non commercial", "not an ad", "without adverts", "zero ads".
_NEGATED_BEFORE = re.compile(r"(?<!\w)(?:no|non|not|without|zero|never|anti)(?:\s+(?:an?|any|the))?\s+$")
# After an advert word: "ad free", "commercial free".
_NEGATED_AFTER = re.compile(r"^\s+free(?!\w)")


def _match_text(text: str) -> str:
    """Lower-case, with hyphens treated as spaces."""
    return (text or "").lower().replace("-", " ")


def _word_rx(words) -> str:
    return r"(?<!\w)(?:" + "|".join(re.escape(_match_text(w)) for w in sorted(words, key=len, reverse=True)) + r")(?!\w)"


def _has_word(text: str, words) -> bool:
    return bool(re.search(_word_rx(words), _match_text(text)))


def _advert_words_at(text: str) -> list[re.Match]:
    """Every advert word in ``text`` that isn't negated."""
    return [m for m in re.finditer(_word_rx(ADVERT_WORDS), text)
            if not _NEGATED_BEFORE.search(text[:m.start()]) and not _NEGATED_AFTER.match(text[m.end():])]


def _kind_describes_advert(text: str) -> bool:
    """A kind word right before an advert word: "an explainer ad", "a short film style commercial"."""
    kinds = [w for _, words in STRONG_TYPE_WORDS for w in words]
    rx = re.compile(_word_rx(kinds) + _KIND_MODIFIERS + r"\s+$")
    return any(rx.search(text[:m.start()]) for m in _advert_words_at(text))


def _has_advert_fields(brief: dict) -> bool:
    brand = brief.get("brand") or {}
    return bool(brief.get("product") or brand.get("name") or brand.get("cta") or brand.get("tagline"))


def infer_video_type(brief: dict) -> str:
    """Guess the kind of video when none was given (see the order above ADVERT_WORDS)."""
    text = _match_text(brief.get("description") or "")
    if _kind_describes_advert(text):
        return "advert"
    for kind, words in STRONG_TYPE_WORDS:
        if _has_word(text, words):
            return kind
    if _advert_words_at(text):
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
    for k in ("product", "description", "audience", "message", "tone", "style_notes", "avoid", "platform",
              "setting", "what_happens", "closing_message"):
        if k in data:
            b[k] = str(data[k] or "").strip()[:2000]
    if "must_show" in data:   # page one: "Who or what must be shown?", one item each (task 06f)
        items = data.get("must_show") or []
        if isinstance(items, str):
            items = [x for x in re.split(r"[\n;,]", items)]
        if not isinstance(items, list):
            raise ProjectError("must_show must be a list of names.")
        b["must_show"] = [str(x).strip()[:120] for x in items if str(x).strip()][:6]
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
        "review": None, "favorite": False, "approval": None, "source": "generated", "parent_id": None, **extra,
    }


APPROVALS = (None, "approved", "rejected")


def is_rejected(c: dict) -> bool:
    return (c or {}).get("approval") == "rejected"


def upgrade_project(p: dict) -> dict:
    """Fill fields added after a project was saved, so older projects still open.

    Approvals used to live only in ``favorite``; ``approval`` now says approved / rejected / neither,
    and ``favorite`` is kept equal to "approved" for older screens. ``pending`` (director work waiting
    its turn) and ``clip_rounds`` (example-clip rounds) are new lists."""
    upgrade_brief(p.setdefault("brief", {}))
    for s in p.get("shots", []):
        for c in s.get("images", []) + s.get("videos", []):
            a = c.get("approval")
            if a not in ("approved", "rejected"):
                a = "approved" if c.get("favorite") else None
            c["approval"] = a
            c["favorite"] = a == "approved"
    p.setdefault("pending", [])
    p.setdefault("clip_rounds", [])
    p.setdefault("theme", None)
    if "theme_required" not in p:
        # Projects saved before the theme step whose later shots already have work carry on as they
        # were; every other project agrees its theme before the rest of the video is made.
        later = (p.get("shots") or [])[1:]
        p["theme_required"] = not any(s.get("images") or s.get("videos") for s in later)
    if p.get("shots") and not any(s.get("id") == p.get("hero_shot_id") for s in p["shots"]):
        p["hero_shot_id"] = p["shots"][0].get("id")   # the first shot is the hero (projects saved before the id)
    return p


# The look of a video, kept on its concept: planned from the description before the first images
# (stage "start"); the theme agreed after the first clips replaces it (stage "theme", task 04).
LOOK_FIELDS = ("visual_style", "palette", "mood", "setting", "idea")
LOOK_STAGES = ("start", "theme")
MAX_LOOK_HISTORY = 20


def apply_look(concept: dict, look: dict, stage: str = "start", source: str = "director",
               model: str | None = None, note: str | None = None) -> dict:
    """Make ``look`` the concept's look in force. The flat fields (visual_style, palette, mood,
    setting, idea) that every prompt reads are set from it; ``concept["look"]`` records where it came
    from; the look it replaces is kept in ``concept["look_history"]`` (oldest first)."""
    if stage not in LOOK_STAGES:
        raise ProjectError(f"stage must be one of: {', '.join(LOOK_STAGES)}.")
    prev = concept.get("look")
    if prev:
        concept["look_history"] = (concept.get("look_history") or [])[-(MAX_LOOK_HISTORY - 1):] + [prev]
    entry = {k: (list(look.get(k) or []) if k == "palette" else str(look.get(k) or "")) for k in LOOK_FIELDS}
    entry.update({"stage": stage, "source": source, "model": model, "note": note, "at": now(),
                  "version": (prev or {}).get("version", 0) + 1})
    concept["look"] = entry
    for k in LOOK_FIELDS:
        concept[k] = entry[k]
    return entry


def new_shot(index: int, description: str = "", camera: str = "", by: str | None = None) -> dict:
    """``by``: "person" when the person wrote the description (their own concept, a shot they added or
    edited); otherwise the director did. Only the person's words can make a scene still (motion.wants_still)."""
    s = {"id": new_id(), "index": index, "description": description, "camera": camera,
         "image_prompts": {}, "video_prompts": {}, "images": [], "videos": [],
         "chosen_image_id": None, "chosen_video_id": None, "image_review": None, "video_review": None}
    if by:
        s["description_by"] = by
    return s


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
    # Example clips made from approved images (clip rounds) don't need a chosen image first.
    live = [v for v in vids if not is_rejected(v)]
    if any(v["status"] in ACTIVE for v in live):
        return "generating_videos"
    if any(v["status"] == "done" for v in live):
        return "pick_video"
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
    if needs_theme(p):
        return "theme"
    if shots and all(s.get("chosen_video_id") for s in shots):
        return "finish"
    return shot_stage(shots[0]) if shots else "concepts"


# -- the theme of the whole video ------------------------------------------------------------------
# Agreed after the person approves images and example clips on the hero shot. Its look (visual_style,
# palette, mood, setting, idea) is the concept's look in force, set with apply_look(stage="theme"), so
# there is one place for the look; ``p["theme"]`` holds the rest and the approval.
THEME_FIELDS = ("lighting", "camera_style", "recurring", "image_model", "video_model", "shots")
THEME_EDITABLE = LOOK_FIELDS + THEME_FIELDS
THEME_STATUSES = ("none", "writing", "failed", "proposed", "approved", "needs_approval", "needs_proposal")


def hero_shot(p: dict) -> dict | None:
    """The hero shot (where images and example clips are explored), remembered by id so moving shots
    around can't make another shot the hero. Falls back to the first shot."""
    shots = p.get("shots") or []
    hid = p.get("hero_shot_id")
    return next((s for s in shots if hid and s.get("id") == hid), shots[0] if shots else None)


def hero_clips_approved(p: dict) -> bool:
    """The person approved at least one finished image and one finished clip on the hero shot."""
    shot = hero_shot(p)
    if not shot:
        return False
    ok = lambda cs: any(c.get("approval") == "approved" and c.get("status") == "done" for c in cs)  # noqa: E731
    return ok(shot.get("images", [])) and ok(shot.get("videos", []))


def theme_concept(p: dict) -> dict | None:
    return next((c for c in p.get("concepts", []) if c["id"] == p.get("concept_id")), None)


def theme_status(p: dict) -> str:
    """none | writing | failed | proposed | approved | needs_approval | needs_proposal (computed, never
    stored). needs_proposal: the theme was written for another concept; ask the director for a new one."""
    t = p.get("theme")
    if any(x.get("t") == "theme" for x in p.get("pending", [])):
        return "writing"
    if not t or not t.get("version"):
        return "failed" if t and t.get("error") else "none"
    if t.get("needs_proposal") or (t.get("concept_id") and t["concept_id"] != p.get("concept_id")):
        return "needs_proposal"
    a = t.get("approved")
    if not a:
        return "proposed"
    look = (theme_concept(p) or {}).get("look") or {}
    same = a.get("version") == t["version"] and a.get("look_version") == look.get("version") \
        and a.get("concept_id") == p.get("concept_id")
    return "approved" if same else "needs_approval"


def theme_approved(p: dict) -> bool:
    return theme_status(p) == "approved"


def needs_theme(p: dict) -> bool:
    """The theme step is where the project is: clips approved, theme not (or no longer) approved."""
    return bool(p.get("theme_required", True)) and hero_clips_approved(p) and not theme_approved(p)


def theme_view(p: dict) -> dict | None:
    """The theme as the screens see it: its own fields plus the look in force from the concept."""
    t = p.get("theme")
    status = theme_status(p)
    if not t and status == "none":
        return None
    t = copy.deepcopy(t or {})
    c = theme_concept(p) or {}
    look = c.get("look") or {}
    out = {"status": status, "version": t.get("version", 0)}
    for k in LOOK_FIELDS:
        out[k] = list(c.get(k) or []) if k == "palette" else str(c.get(k) or "")
    for k in THEME_FIELDS:
        out[k] = t.get(k, [] if k in ("recurring", "shots") else ("" if k in ("lighting", "camera_style") else None))
    out.update({k: t.get(k) for k in ("note", "source", "model", "proposed_at", "edited_at", "error",
                                       "approved", "requests", "edited", "model_choices", "concept_id",
                                       "offline_change")})
    out["needs_proposal"] = bool(t.get("needs_proposal")) or bool(t.get("version") and t.get("concept_id")
                                                                   and t["concept_id"] != p.get("concept_id"))
    out["look_version"] = look.get("version")
    out["writing"] = status == "writing"
    out["pending"] = [copy.deepcopy(x) for x in p.get("pending", []) if x.get("t") == "theme"]
    return out


def _all_stopped(cands: list) -> dict | None:
    """The first failed candidate when none of them finished or is still on its way, else None."""
    if not cands or any(c["status"] in ACTIVE or c["status"] == "done" for c in cands):
        return None
    return next((c for c in cands if c["status"] == "failed"), None)


def project_failure(p: dict) -> dict | None:
    """``{"step": "images" | "clips", "error": str}`` when the hero shot's work all stopped, so the
    project can't go on by itself (every image failed, every clip of the chosen image failed, or the
    director failed before any image was made). None otherwise, and never while the director works."""
    if p.get("busy"):
        return None
    shot = hero_shot(p)
    if shot and shot.get("chosen_image_id") and not shot.get("chosen_video_id"):
        failed = _all_stopped([v for v in shot.get("videos", []) if v.get("source_image_id") == shot["chosen_image_id"]])
        if failed:
            return {"step": "clips", "error": failed.get("error") or ""}
    if shot and not shot.get("chosen_image_id") and not shot.get("chosen_video_id") and not p.get("pending"):
        live = [v for v in shot.get("videos", []) if not is_rejected(v) and v.get("status") != "cancelled"]
        failed = _all_stopped(live)
        if failed:
            return {"step": "clips", "error": failed.get("error") or ""}
    if shot and not shot.get("chosen_image_id") and not [v for v in shot.get("videos", []) if v.get("status") != "cancelled"]:
        failed = _all_stopped(shot.get("images", []))
        if failed:
            return {"step": "images", "error": failed.get("error") or ""}
    err = p.get("last_error")
    if err and err.get("action") in ("concepts", "image_prompts") and (not shot or (not shot.get("images") and not shot.get("image_prompts"))):
        return {"step": "images", "error": err.get("message") or ""}
    return None


def round_state(p: dict, r: dict) -> dict:
    """Progress of one example-clip round (computed, never stored)."""
    shot = next((s for s in p.get("shots", []) if s["id"] == r.get("shot_id")), None) or {}
    ids = set(r.get("candidate_ids") or [])
    clips = [v for v in shot.get("videos", []) if v["id"] in ids]
    waiting = [x["image_id"] for x in p.get("pending", []) if x.get("t") == "clips" and x.get("round_id") == r["id"]]
    count = {k: sum(v["status"] == k for v in clips) for k in ("queued", "running", "done", "failed", "cancelled")}
    failures = r.get("failures") or {}
    failed_images = [{"image_id": i, **failures[i]} for i in r.get("image_ids", []) if i in failures]
    if r.get("status") == "cancelled":
        status = "cancelled"
    elif waiting:
        status = "planning"
    elif count["queued"] or count["running"]:
        status = "making"
    elif not clips and failed_images and len(failed_images) == len(r.get("image_ids", [])):
        status = "failed"  # the director failed for every image: no clips were made
    else:
        status = "done"
    return {"status": status, "images_waiting": waiting, "failed_images": failed_images, "clips": count,
            "clips_made": len(clips), "clips_left": count["queued"] + count["running"]}


def exploration_view(p: dict) -> dict:
    """The exploration round on the hero (first) shot: approved images and clips, director work
    waiting its turn and the example-clip rounds. Computed for GET /api/projects/{id}."""
    shot = hero_shot(p)
    if not shot:
        return {"shot_id": None, "approved_image_ids": [], "approved_clip_ids": [], "rejected_ids": [],
                "pending": list(p.get("pending", [])), "clips_waiting": 0, "clip_rounds": []}
    cands = shot["images"] + shot["videos"]
    rounds = [{**copy.deepcopy(r), **round_state(p, r)} for r in p.get("clip_rounds", [])]
    return {
        "shot_id": shot["id"],
        "approved_image_ids": [c["id"] for c in shot["images"] if c.get("approval") == "approved" and c["status"] == "done"],
        "approved_clip_ids": [c["id"] for c in shot["videos"] if c.get("approval") == "approved" and c["status"] == "done"],
        "rejected_ids": [c["id"] for c in cands if is_rejected(c)],
        "pending": copy.deepcopy(p.get("pending", [])),
        "clips_waiting": sum(1 for x in p.get("pending", []) if x.get("t") == "clips"),
        "clip_rounds": rounds,
    }


def find_candidate(p: dict, cid: str):
    """The shot (or, for a picture of one thing the video needs, ``p["things"]``: task 06f) and the
    candidate with this id."""
    groups = list(p.get("shots", []))
    if isinstance(p.get("things"), dict):
        groups.append(p["things"])
    for s in groups:
        for c in s.get("images", []) + s.get("videos", []):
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
                upgrade_project(p)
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
                "busy": bool(p.get("busy")), "failed": project_failure(p), "theme_status": theme_status(p),
                "build_status": (p.get("build") or {}).get("status"),
                "director_cost_usd": p["director_usage"]["cost_usd"]}

    def get(self, pid: str) -> dict | None:
        with self.lock:
            p = self._projects.get(pid)
            return self.view(p) if p else None

    def raw(self, pid: str) -> dict:
        p = self._projects.get(pid)
        if not p:
            raise NotFound(pid)
        return p

    def view(self, p: dict) -> dict:
        v = copy.deepcopy(p)
        v["stage"] = project_stage(p)
        for s in v.get("shots", []):
            s["stage"] = shot_stage(s)
            for c in s["images"] + s["videos"]:
                c["file_url"] = f"/projects/{p['id']}/assets/{c['file']}" if c.get("file") else None
        if isinstance(v.get("things"), dict):   # pictures of each thing (task 06f)
            for c in v["things"].get("images", []):
                c["file_url"] = f"/projects/{p['id']}/assets/{c['file']}" if c.get("file") else None
        for e in v.get("exports", []):
            e["file_url"] = f"/projects/{p['id']}/assets/{e['file']}" if e.get("file") else None
        v["exploration"] = exploration_view(p)
        v["theme"] = theme_view(p)
        v["theme_required"] = bool(p.get("theme_required", True))
        if p.get("build"):
            from .build import build_state   # build imports this module
            b = {k: copy.deepcopy(val) for k, val in p["build"].items() if k != "shots"}
            v["build"] = {**b, **build_state(p)}
        else:
            v["build"] = None
        return v

    # -- mutations ---------------------------------------------------------
    def create(self, data: dict) -> dict:
        brief = clean_brief(data.get("brief") or data)
        name = str(data.get("name") or brief.get("product") or _title_from(brief.get("description"))
                   or ("Untitled ad" if is_advert(brief) else "Untitled video")).strip()[:120]
        p = {"id": new_id(), "name": name, "created_at": now(), "updated_at": now(), "version": 0,
             "brief": brief, "concepts": [], "concept_id": None, "shots": [], "copy": None, "exports": [],
             "busy": None, "last_error": None, "activity": [], "pending": [], "clip_rounds": [],
             "theme": None, "theme_required": True,
             "director_usage": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "calls": 0},
             # The CLI director this video uses (claude_cli | codex_cli), set by its first answer: with
             # the setting "auto" it is kept, so a video never switches between Claude and ChatGPT part way.
             "director_provider": None,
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
