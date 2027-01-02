"""Every picture an idea needs, then combined into scenes (task 06f).

"I want an advert showing someone drinking a bottle of beer": the director lists the things the video
needs (the drinker, the bottle, perhaps the bar), the app makes a picture of each thing alone on a
plain background (or the person uploads their own), and once each thing has an approved picture a
combining model puts them together into scene pictures: the person drinking from that bottle. The
approved pictures are kept with the theme and given to every later shot of the whole-video build that
shows that thing, so the same person and the same bottle appear throughout.

``p["things"]``::

    {"status": "planning" | "planned" | "single" | "whole_scene",
     "items": [{"id", "name", "description", "why", "kind": person|object|place, "by": director|person,
                "approved_id": candidate id | None}],
     "scene": "the person drinking from the bottle at the bar",
     "images": [candidates, each with "thing_id"],  "videos": [],
     "source": "offline" | "claude_cli" | ...}

``status`` "single": the idea needs one thing only (a red fox exploring a snowy town): no list and no
scene step, the images screen works as before. "whole_scene": no combining model is installed and the
person carried on as before, with one whole-scene prompt that describes every thing.

Combining models (``COMBINERS``), checked on 2 January 2027 from the publishers' model cards and the
ComfyUI docs (no weights were downloaded and combining was not tried on the Mac):

* FLUX.2 klein 4B (Black Forest Labs, Apache 2.0: commercial use allowed, no country limits, so UK use
  is fine). bf16 files 7.75 + 8.04 + 0.34 GB, already in models.py (task 06c); runs on PyTorch MPS in
  bf16/fp16 (fp8 doesn't run on the Mac). The ComfyUI template image_flux2_klein_image_edit_4b_distilled
  takes two pictures (one ReferenceLatent each), so it combines 2 things.
* Qwen-Image-Edit-2511 is not offered. Checked at the source on 2 January 2027 (docs.comfy.org
  tutorials/image/qwen/qwen-image-edit-2511, the template image_qwen_image_edit_2511.json in
  Comfy-Org/workflow_templates, and the Hugging Face file lists): Apache 2.0; the template loads
  qwen_image_edit_2511_fp8mixed.safetensors (20.53 GB) and qwen_2.5_vl_7b_fp8_scaled.safetensors (9.38 GB),
  both fp8, which doesn't run on this Mac; bf16 is 40.86 GB, int8_convrot 20.50 GB, the unsloth GGUF Q8_0
  22.35 GB, the VAE 0.25 GB. Its graph (TextEncodeQwenImageEditPlus with up to 3 pictures,
  FluxKontextMultiReferenceLatentMethod, CFGNorm, ModelSamplingAuraFlow shift 3.1, 40 steps cfg 4) isn't
  built in workflows.py yet and no Mac-runnable text encoder was found, so it is left out of COMBINERS
  rather than shown with numbers the app can't stand behind.

More things than a combining model takes: places are left to the words first (the scene prompt
describes the bar), then any further things are described in words too (``combine_split``).
"""
from __future__ import annotations

import re

from . import ideas
from .projects import ProjectError, new_candidate, new_id

MAX_THINGS = 6
KINDS = ("person", "object", "place")
# Each thing alone and whole, so the combining model can see all of it.
ALONE = ("shown alone and whole, centred, nothing cut off, on a plain even light grey studio background, "
         "soft even light, no other objects, no text")
ADULT = "a clearly adult person (over 25)"
PLAIN_LABEL = "with an invented plain label (no real brand or logo)"

COMBINERS = [
    {"id": "flux2_klein_4b", "name": "FLUX.2 klein 4B", "pictures": 2, "quick": True, "wired": True,
     "license": "Apache 2.0: commercial use allowed, including in the UK",
     "template": "image_flux2_klein_image_edit_4b_distilled", "mac": "bf16 runs on PyTorch MPS; fp8 doesn't",
     "size_gb": 16.13, "command": "python3 -m studio.server --download flux2_klein_4b"},
]

# Objects worth a picture of their own: "a bottle of beer", "a can of cola", "the red trainers".
_STOP = r"(?:at|in|on|with|by|from|to|into|onto|near|under|over|inside|outside|while|and|as|for|during|behind)"
_CONTAINER = re.compile(rf"\b(?:an?|the|one|his|her|their|some)?\s*((?:(?!{_STOP}\b)\w+\s)?(?:bottle|can|glass|cup|mug|pint|"
                        rf"jar|box|bag|pack|packet|tin|tub|bar|slice|bowl|plate)s?\s+of\s+(?:(?!{_STOP}\b)\w+\s)?"
                        rf"(?!{_STOP}\b)\w+)", re.I)
_TRAIL = re.compile(rf"\s+{_STOP}$", re.I)
# People the general word list doesn't know: "a bartender pours a pint".
# "player", "driver" and "host" only when no machine or thing comes first: a record player, a DVD player, a
# golf driver, a printer driver and a web host are not people.
_NOT_PLAYER = "".join(f"(?<!{w} )" for w in ("record", "dvd", "cd", "mp3", "media", "music", "video", "vinyl",
                                             "cassette", "tape", "blu-ray", "bluray", "minidisc", "audio", "disc", "game"))
_NOT_DRIVER = "".join(f"(?<!{w} )" for w in ("golf", "printer", "device", "pile", "screw", "usb", "graphics", "disk"))
_NOT_HOST = "".join(f"(?<!{w} )" for w in ("web", "server", "usb", "dns", "virtual"))
_MORE_PEOPLE = re.compile(r"\b(bartenders?|barman|barmen|barmaid|barmaids|barkeeps?|bar staff|publican|landlord|landlady|"
                          rf"drinkers?|shopper|shoppers|{_NOT_DRIVER}drivers?|riders?|{_NOT_PLAYER}players?|"
                          rf"{_NOT_HOST}host|hostess)\b", re.I)
# "bar" as a place, not a chocolate bar or a bar of soap.
_PLACE = re.compile(r"\b(?<!chocolate )(?<!candy )(?<!snack )(?<!cereal )(?<!granola )(?<!protein )(?<!energy )"
                    r"(?<!soap )(?<!gold )(?<!sweet )(?<!nut )(?<!toolbar )bar(?! of)\b|\b(pub|kitchen|street|town|city|beach|room|"
                    r"office|park|forest|shop|cafe|café|studio|garden|stadium|field|mountain|restaurant|house|home|club|"
                    r"market)\b", re.I)
# The place an idea names ("... at the bar", "in a busy pub"): the list gets it as the place.
_WHERE = re.compile(r"\b(?:at|in|inside|outside|on|by)\s+(?:the|a|an|his|her|their|our|my)\s+"
                    r"((?:(?!(?:chocolate|candy|snack|cereal|granola|protein|energy|soap|gold|sweet|nut)\b)[a-z]+\s)?"
                    r"(?:bar|pub|kitchen|street|town|city|beach|room|office|park|forest|shop|cafe|café|studio|garden|"
                    r"stadium|field|mountain|restaurant|house|home|club|market))\b(?!\s+of\b)", re.I)
_OBJECT = re.compile(r"\b(?:an?|the|one|his|her|their)\s+((?:[a-z]+\s)?(?:chocolate bar|burger|pizza|car|bike|bicycle|phone|watch|"
                     r"trainers|sneakers|shoes|handbag|bag|perfume|lipstick|laptop|headphones|guitar|camera|"
                     r"sandwich|cake|ice cream|coffee|tea|beer|wine|drink|bottle|umbrella|hat|jacket|dress))\b", re.I)
_BRANDY = re.compile(r"\b(alcohol|beer|lager|ale|wine|whisky|whiskey|vodka|gin|rum|cider|cocktail|champagne|"
                     r"gambling|casino|betting|poker|cigarettes?|vape|vaping)\b", re.I)
_SOLO_SCENE = re.compile(r"\b(exploring|walking|running|flying|sleeping|playing|swimming)\b", re.I)


def _clean(v, n: int = 300) -> str:
    return " ".join(str(v or "").split())[:n]


def must_show_list(brief: dict) -> list[str]:
    v = (brief or {}).get("must_show") or []
    if isinstance(v, str):
        v = [x for x in re.split(r"[,\n;]", v)]
    return [_clean(x, 120) for x in v if _clean(x)][:MAX_THINGS]


def guess_kind(name: str) -> str:
    text = name or ""
    if ideas._PEOPLE.search(text) or _MORE_PEOPLE.search(text):
        return "person"
    if _PLACE.search(text) and not _CONTAINER.search(text):
        return "place"
    return "object"


def mature(brief: dict) -> bool:
    """Alcohol, gambling or similar: people shown must be clearly adults."""
    b = brief or {}
    return bool(_BRANDY.search(" ".join(str(b.get(k) or "") for k in ("description", "product", "what_happens"))
                               + " " + " ".join(must_show_list(b))))


def _same(a: str, b: str) -> bool:
    """Two names of one thing: they share a main word ("bottle")."""
    words = lambda t: {w for w in re.findall(r"[a-z]{4,}", t.lower()) if w not in ("with", "that", "this")}  # noqa: E731
    return bool(words(a) & words(b))


def _within(part: str, whole: str) -> bool:
    """``part`` appears in ``whole`` as whole words ("beer" in "bottle of beer", not "bar" in "bartender")."""
    return bool(part) and re.search(rf"(?<![\w]){re.escape(part)}(?![\w])", whole) is not None


def _item(name, description="", why="", kind=None, by="director") -> dict:
    name = _clean(name, 80)
    kind = kind if kind in KINDS else guess_kind(name)
    return {"id": new_id(), "name": name, "description": _clean(description) or name, "why": _clean(why, 200),
            "kind": kind, "by": by, "approved_id": None}


def _brand_words(brief: dict) -> str:
    brand = ((brief or {}).get("brand") or {}).get("name") or ""
    return brand


def offline_plan(brief: dict) -> dict:
    """Simple word rules: a person who does something with an object, the product, the setting the person
    typed, and everything they named. Falls back to one thing when unsure."""
    b = brief or {}
    desc = " ".join(_clean(b.get(k), 600) for k in ("description", "what_happens") if b.get(k))
    items: list[dict] = []
    seen = set()

    def add(name, description="", why="", kind=None, by="director"):
        key = _clean(name).lower()
        if not key or key in seen or len(items) >= MAX_THINGS:
            return
        # "bottle of beer", "beer" and "Kestrel Lager bottle" are the same thing
        # Whole words only: "the bar" is not in "the bartender", nor "the pub" in "the publican".
        if any(_within(key, s) or _within(s, key) or _same(key, s) for s in seen):
            return
        seen.add(key)
        items.append(_item(name, description, why, kind, by))
    for n in must_show_list(b):
        add(n, n, "You asked for it to be shown.", by="person")
    action = ideas.person_action(desc)
    if ideas._PEOPLE.search(desc) or _MORE_PEOPLE.search(desc) or action:
        named = _MORE_PEOPLE.search(desc)
        who = {"drink": "The drinker", "eat": "The eater"}.get(action or "", "The person")
        if named and not named.group(1).lower().endswith("s"):
            who = "The " + named.group(1).lower()
        add(who, "an adult in their late twenties, casual clothes, natural look",
            "They appear in most shots, so they must look the same.", "person")
    product = _clean(b.get("product"), 120)
    if product:
        add(product, product + (f" by {_brand_words(b)}" if _brand_words(b) else f", {PLAIN_LABEL}"),
            "The product must look right in every shot.", "object")
    for rx in (_CONTAINER, _OBJECT):
        for m in rx.finditer(desc):
            name = re.sub(r"^(?:an?|the|one|some)\s+", "", _TRAIL.sub("", _clean(m.group(1))), flags=re.I)
            if name and guess_kind(name) != "person" and guess_kind(name) != "place":
                add(name[:1].upper() + name[1:], name + f", {PLAIN_LABEL}" if not _brand_words(b) else name,
                    "It is what the video is about.", "object")
                break
    setting = _clean(b.get("setting"), 160)
    if setting and len(items) >= 2:
        add(setting[:1].upper() + setting[1:], setting, "Where it happens; keeps the place the same.", "place")
    where = _WHERE.search(desc)
    if where and not setting and len(items) >= 2:   # the idea names the place: "... at the bar"
        spot = _clean(where.group(1)).lower()
        add("The " + spot, f"the {spot}, empty, as it looks in the video", "Where it happens; keeps the place the same.",
            "place")
    if len(items) < 2:
        # One thing (a red fox exploring a snowy town): no list and no scene step.
        only = items[0] if items else _item(_clean(b.get("description"), 60) or "The scene", desc, "", "object")
        return {"things": [only], "single": True, "scene": desc or only["description"]}
    names = " and ".join(x["name"].lower() for x in items if x["kind"] != "place")
    spot = next((x for x in items if x["kind"] == "place"), None)
    place = spot["description"] if spot else setting
    named = spot and re.sub(r"^the\s+", "", spot["name"].lower()) in desc.lower()   # "... at the bar" says it already
    scene = f"{desc.rstrip('.')}" + (f", in {place}" if place and not named and place.lower() not in desc.lower() else "")
    return {"things": items, "single": False, "scene": scene or names}


def merge_person_words(plan: dict, brief: dict) -> dict:
    """The person's own words always win: everything they named is on the list, with their name for it."""
    items = list(plan.get("things") or [])
    for n in must_show_list(brief):
        low = n.lower()
        hit = next((x for x in items if low in x["name"].lower() or x["name"].lower() in low
                    or _same(low, x["name"])), None)
        if hit:
            hit["name"], hit["by"] = n, "person"
        else:
            items.insert(0, _item(n, n, "You asked for it to be shown.", by="person"))
    items = items[:MAX_THINGS]
    single = len(items) < 2
    return {**plan, "things": items, "single": single}


def clean_plan(res: dict, brief: dict) -> dict:
    """A director's answer (PLAN_SCHEMA), made safe; falls back to the offline rules when it is empty."""
    things = []
    for x in (res or {}).get("things") or []:
        if isinstance(x, dict) and _clean(x.get("name")):
            t = _item(x.get("name"), x.get("description"), x.get("why"), x.get("kind"))
            things.append(t)
    if not things:
        return offline_plan(brief)
    plan = {"things": things[:MAX_THINGS], "scene": _clean((res or {}).get("scene"), 600) or _clean(brief.get("description"), 600)}
    return merge_person_words(plan, brief)


def thing_prompt(t: dict, brief: dict) -> str:
    """The picture of one thing alone, in the look of the video."""
    look = ", ".join(x for x in (_clean(brief.get("style_notes"), 160), _clean(brief.get("tone"), 80)) if x)
    desc = t["description"] or t["name"]
    if t["kind"] == "person":
        desc = f"{desc}; {ADULT}" if mature(brief) or "adult" not in desc.lower() else desc
        return f"Full-length photo of {desc}, standing, facing the camera, {ALONE}" + (f". Style: {look}" if look else "")
    if t["kind"] == "place":
        return f"Empty establishing photo of {desc}, no people, even light" + (f". Style: {look}" if look else "")
    brand = _brand_words(brief)
    label = "" if brand and brand.lower() in desc.lower() else ("" if "label" in desc.lower() else f", {PLAIN_LABEL}")
    return f"Product photo of {desc}{label}, {ALONE}" + (f". Style: {look}" if look else "")


THING_NEGATIVE = "cropped, cut off, busy background, several objects, text, watermark, logo, child, teenager"


def logo_allowed(brief: dict, t: dict | None = None) -> bool:
    """A real label or logo is kept only when the person named the brand or uploaded its logo."""
    b = brief or {}
    brand = b.get("brand") or {}
    if brand.get("logo_reference_id") or _clean(brand.get("name")):
        return True
    words = " ".join([*(must_show_list(b)), _clean(b.get("product"))] + ([t["name"], t["description"]] if t else []))
    return bool(re.search(r"\b(logo|brand|branded)\b", words, re.I))


def negative_for(brief: dict, t: dict | None = None, scene: bool = False) -> str:
    neg = THING_NEGATIVE
    if scene:
        neg = neg.replace(", several objects", "")
    if logo_allowed(brief, t):
        neg = neg.replace(", logo", "")
    return neg


def combine_split(items: list[dict], limit: int) -> tuple[list[dict], list[dict]]:
    """Which things go in as pictures and which are left to the words: places first, then the rest."""
    ordered = [t for t in items if t["kind"] != "place"] + [t for t in items if t["kind"] == "place"]
    return ordered[:limit], ordered[limit:]


def scene_prompt(plan: dict, pictured: list[dict], worded: list[dict], brief: dict) -> str:
    refs = "; ".join(f"picture {i + 1} is {t['name'].lower()} ({t['description']})" for i, t in enumerate(pictured))
    words = "; ".join(f"{t['name'].lower()}: {t['description']}" for t in worded)
    adult = " Every person is a clearly adult person." if mature(brief) else ""
    return (f"{plan.get('scene') or brief.get('description')}. Use the reference pictures exactly: {refs}. Keep each "
            f"one's face, clothes, label and shape the same." + (f" Also in the scene: {words}." if words else "")
            + adult + (f" Style: {brief['style_notes']}." if brief.get("style_notes") else ""))


def whole_scene_prompt(plan: dict, brief: dict) -> str:
    """No combining model: one whole-scene prompt that describes every thing (as before 06f)."""
    all_ = "; ".join(f"{t['name'].lower()}: {t['description']}" for t in plan.get("items") or [])
    return f"{plan.get('scene') or brief.get('description')}. In the scene: {all_}."


def shot_things(shot_description: str, items: list[dict]) -> list[str]:
    """Which things a shot of the build shows, from its words: every thing whose name (a word of it) is in
    the description; a shot that names none shows the people and objects (not the place)."""
    text = (shot_description or "").lower()
    hits = []
    for t in items:
        words = [w for w in re.findall(r"[a-z]{4,}", t["name"].lower()) if w not in ("the", "with")]
        if t["name"].lower() in text or any(re.search(rf"\b{re.escape(w)}", text) for w in words):
            hits.append(t["id"])
    return hits or [t["id"] for t in items if t["kind"] != "place"]


def clean_items(data, old: list[dict], uploads=()) -> list[dict]:
    """The person's edit of the list: rename, edit, remove or add. Keeps ids, pictures and approvals of
    the things that stay. ``uploads``: ids of own photos, so one approved in an older project (made before
    ``approved_upload`` was kept) is never marked stale either."""
    if not isinstance(data, list):
        raise ProjectError("things must be a list.")
    by_id = {t["id"]: t for t in old}
    if len([x for x in data if isinstance(x, dict) and _clean(x.get("name"))]) > MAX_THINGS:
        raise ProjectError(f"The list is full: a video can have up to {MAX_THINGS} things. Remove one to add another.")
    out = []
    for x in data[:MAX_THINGS]:
        if not isinstance(x, dict):
            raise ProjectError("Each thing must be an object with a name.")
        name = _clean(x.get("name"), 80)
        if not name:
            continue
        t = dict(by_id.get(x.get("id")) or _item(name, by="person"))
        changed = name != t["name"] or (_clean(x.get("description")) and _clean(x.get("description")) != t["description"])
        t["name"] = name
        if "description" in x:
            t["description"] = _clean(x.get("description")) or name
        if x.get("kind") in KINDS:
            t["kind"] = x["kind"]
        if changed:
            t["by"] = "person"
            # The approved picture is kept, but it may no longer match the new words (an own photo is
            # the real thing, so it stays as it is).
            if t.get("approved_id") and not t.get("approved_upload") and t["approved_id"] not in set(uploads):
                t["stale"] = True
        out.append(t)
    return out


def new_thing_candidate(t: dict, model_id: str, brief: dict) -> dict:
    return new_candidate("image", model_id, thing_prompt(t, brief), negative_for(brief, t), thing_id=t["id"])
