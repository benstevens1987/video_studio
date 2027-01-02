"""The creative director: a frontier model that plans, writes prompts and reviews.

Pixels are cheap (local ComfyUI), words cost plan usage or money, so the director
is only used for small, high-leverage calls:

* ``concepts``      brief (+ reference images) -> 3 creative directions with shot lists
                    (enough shots to fill the requested length at the clip length)
* ``image_prompts`` one tailored prompt per image model (SDXL tags vs FLUX prose...)
* ``review``        looks at the candidates and ranks them (vision)
* ``video_prompts`` motion/camera prompts per video model, written against the chosen still
* ``refine``        rewrites one prompt from the user's feedback ("warmer, less busy")
* ``ad_copy``       headline, tagline, CTA, caption, hashtags, voiceover (adverts; for other
                    videos the same fields hold a title card, caption and narration)
* ``theme``         after the person approves images and example clips: the theme of the whole
                    video (look, lighting, camera style, recurring people/objects, the image and
                    video model, the full shot list), or a revision of it from their words

The brief says what kind of video it is (``video_type``: advert, short film, music
video, explainer...). Prompts are worded for that kind; product, brand, audience and
call to action only matter for adverts.

Four directors share the prompts and schemas (``PromptDirector``): ``ClaudeCliDirector``
(cli_director.py) runs the installed Claude CLI on the person's own Claude plan, and
``CodexCliDirector`` (codex_director.py) runs the installed Codex CLI signed in with the person's
own ChatGPT account, both with no API key; ``ClaudeDirector`` uses the Anthropic SDK
(``pip install anthropic``) with an API key, only when the person chooses it; ``OfflineDirector``
is the free, template-based director.
"""
from __future__ import annotations

import re

import base64
import json
from typing import Any

from . import motion
from .ideas import needs as idea_needs, person_action
from .projects import LOOK_FIELDS, is_advert, video_type_of

# USD per million tokens: (input, output, cache-read multiplier of the input price).
# From Anthropic's pricing page (platform.claude.com/docs/en/about-claude/pricing), checked 2027-01-02.
# Standard first-party API rates: no Batch discount, fast mode or US-only inference (``inference_geo``).
# A model that isn't listed has NO price: it is never priced as another model (see ``model_price``).
PRICING = {
    "claude-fable-5-2": (8.0, 40.0, 0.025),
    "claude-fable-5-1": (10.0, 50.0, 0.025),
    "claude-mythos-5-1": (10.0, 50.0, 0.025),
    "claude-fable-5": (10.0, 50.0, 0.1),
    "claude-opus-5-6": (4.0, 20.0, 0.05),
    "claude-opus-5-5": (4.0, 20.0, 0.05),
    "claude-opus-5": (5.0, 25.0, 0.1),
    "claude-opus-4-8": (5.0, 25.0, 0.1),
    "claude-opus-4-7": (5.0, 25.0, 0.1),
    "claude-opus-4-6": (5.0, 25.0, 0.1),
    "claude-opus-4-5": (5.0, 25.0, 0.1),
    "claude-sonnet-5-6": (2.0, 10.0, 0.05),
    "claude-sonnet-5-5": (2.0, 10.0, 0.05),
    "claude-sonnet-5": (2.0, 10.0, 0.1),
    "claude-sonnet-4-6": (3.0, 15.0, 0.1),
    "claude-haiku-5-5": (0.10, 0.50, 0.1),   # prompts up to 100,000 tokens; see LONG_PROMPT_PRICING
    "claude-haiku-4-5": (1.0, 5.0, 0.1),
}
# Models whose price goes up for long prompts: {model: (prompt tokens threshold, input, output)}.
LONG_PROMPT_PRICING = {"claude-haiku-5-5": (100_000, 0.50, 2.50)}
CACHE_WRITE_MULTIPLIER = 1.25  # 5-minute cache writes
DEFAULT_MODEL = "claude-opus-5"


def _price_key(model: str | None) -> str | None:
    """The PRICING key for a model id: exact, or a dated snapshot of a listed model
    ("claude-haiku-4-5-20251001" -> "claude-haiku-4-5"). Anything else -> None (unknown)."""
    m = str(model or "").strip()
    if m in PRICING:
        return m
    import re
    base = re.sub(r"-\d{8}$", "", m)
    return base if base != m and base in PRICING else None


def model_price(model: str | None) -> dict | None:
    """USD per million tokens for ``model``, or None when the studio doesn't know its price."""
    key = _price_key(model)
    if not key:
        return None
    inp, out, cache = PRICING[key]
    return {"model": key, "input": inp, "output": out, "cache_read": round(inp * cache, 4),
            "cache_write": round(inp * CACHE_WRITE_MULTIPLIER, 4)}


def call_cost(model: str | None, input_tokens: int = 0, output_tokens: int = 0,
              cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> float | None:
    """What one call costs in USD, or None when the model's price is unknown."""
    price = model_price(model)
    if not price:
        return None
    inp, out, cr, cw = price["input"], price["output"], price["cache_read"], price["cache_write"]
    long = LONG_PROMPT_PRICING.get(price["model"])
    if long and input_tokens + cache_read_tokens + cache_write_tokens > long[0]:
        scale = long[1] / inp
        inp, out, cr, cw = long[1], long[2], cr * scale, cw * scale
    return round((input_tokens * inp + output_tokens * out + cache_read_tokens * cr
                  + cache_write_tokens * cw) / 1e6, 6)


# -- estimates ------------------------------------------------------------------------------------
# Rough token counts for one call of each kind, before it is sent: (text input, output incl.
# thinking at effort "high"). Images add IMAGE_TOKENS each. Once calls have run, the studio uses
# the measured averages instead (Settings.director_stats).
TYPICAL_TOKENS = {
    "concepts": (2600, 6000),
    "plan_image_prompts": (2300, 4500),
    "things_plan": (1900, 2200),    # what the idea needs a picture of (task 06f)
    "image_prompts": (2100, 3200),
    "review": (1600, 2500),
    "video_prompts": (1900, 2600),
    "refine": (1300, 1600),
    "ad_copy": (1600, 2200),
    "theme": (3200, 7000),
}
DIRECTOR_MAX_TOKENS = 16000   # the output cap on every director call: the most a call can cost
IMAGE_TOKENS = 1600            # about one ~1.15 megapixel image
EFFORT_OUTPUT = {"low": 0.4, "medium": 0.7, "high": 1.0, "xhigh": 1.5, "max": 2.5}
FIXED_EFFORT = {"review": "medium", "refine": "medium", "ad_copy": "medium"}  # set in the calls below
CHARS_PER_TOKEN = 3.2


def estimate_tokens(action: str, effort: str = "high", images: int = 0, text_chars: int | None = None,
                    measured: dict | None = None) -> tuple[int, int, str]:
    """(input tokens, output tokens, basis) for one call. ``basis`` is "measured" when an average of
    real calls of this kind is known (``measured`` = {"calls", "avg_input", "avg_output", ...}),
    else "typical". ``text_chars``: the real prompt text when it is known (just before sending)."""
    base_in, base_out = TYPICAL_TOKENS.get(action, (2000, 3000))
    eff = FIXED_EFFORT.get(action, effort or "high")
    out = base_out * EFFORT_OUTPUT.get(eff, 1.0)
    inp = (text_chars / CHARS_PER_TOKEN + len(SYSTEM) / CHARS_PER_TOKEN) if text_chars is not None else base_in
    inp += images * IMAGE_TOKENS
    basis = "typical"
    if measured and measured.get("calls"):
        out = measured["avg_output"]
        if text_chars is None:
            inp = measured.get("avg_text_input", base_in) + images * IMAGE_TOKENS
        basis = "measured"
    return int(round(inp)), int(round(out)), basis

# One clear moment for SDXL: on Ben's first picture of a person ("A person eating the juiciest burger you've
# ever seen") both SDXL models drew the bite as a stiff flap of cheese from the lips to the bun, left out the
# patty, tomato and juice and hid a hand. SDXL can't draw an action half done (a mouth around food, fingers
# round a cup), and "melting" or "dripping" next to a face turns into strings joining food and face.
SDXL_MOMENT = ("Show ONE clear, still moment, never an action in the middle: for eating or drinking, the food or "
               "cup held just in front of the open mouth, about to bite or sip, not touching the lips, its layers or "
               "label facing the camera (for a burger: the bun, patty, cheese, tomato and lettuce each visible, a "
               "little juice on the patty); both hands in view, each with five fingers, holding it from below or "
               "the side. Never write 'melting', 'dripping', 'oozing' or 'stringy' next to a face or mouth: put "
               "them on the food itself ('juicy patty', 'glossy melted cheese on the patty').")
STYLE_GUIDES = {
    "sdxl": ("SDXL checkpoint. Write comma-separated descriptive phrases, most important first: subject, "
             "setting, composition, lens/camera, lighting, colour palette, mood, then quality terms such as "
             "'cinematic film still, sharp focus, high detail' (or 'professional advertising photography' for adverts). 35-70 words. Cannot render "
             "legible text, so never ask for words or logos in the image. " + SDXL_MOMENT + " Negative prompt IS used: list what "
             "to avoid (e.g. 'text, watermark, logo, blurry, deformed hands, extra fingers, fused fingers, food "
             "touching the face, oversaturated')."),
    "sdxl_anime": ("Animagine XL 4.0 (anime SDXL, trained on tags). Write comma-separated Danbooru-style tags, in "
                   "this order: the count and kind of people (1girl, 1boy, 2girls, no humans...), what they do, "
                   "then everything else (clothes, setting, lighting, camera angle), and end with exactly "
                   "'masterpiece, high score, great score, absurdres'. 25-60 words; plain sentences work badly. "
                   "Hands can go wrong: " + SDXL_MOMENT + " No text or logos. Negative prompt IS used; start "
                   "from 'lowres, bad anatomy, bad hands, text, error, missing finger, extra digits, fewer "
                   "digits, cropped, worst quality, low quality, low score, bad score, average score, signature, "
                   "watermark, username, blurry'."),
    "natural": ("FLUX model. Write one flowing natural-language paragraph, 50-100 words, like briefing a "
                "photographer: subject, setting, composition, camera/lens, lighting, palette, mood. It can "
                "render short text: put any exact on-image words in double quotes, otherwise say 'no text'. "
                "Negative prompt is ignored: return an empty string."),
    # Z-Image Turbo's model card: a natural description, photoreal people and bilingual text are its
    # strengths; it is distilled to 8 steps at guidance 0 (cfg 1 in ComfyUI), so the negative is ignored.
    "zimage": ("Z-Image Turbo (photoreal, strong at people and hands). Write one detailed natural-language "
               "description, 60-120 words, the way its model card's examples do: who is there (age, look, "
               "clothes), exactly what their hands and mouth are doing and what they hold or eat, described "
               "part by part (for food: each layer or ingredient that should show), the setting, the camera "
               "and framing, the light and the mood. Say where each hand is. It renders short text well: put "
               "exact words in double quotes, otherwise say 'no text'. Negative prompt is ignored (guidance "
               "is off): return an empty string and put anything to avoid as a positive instruction."),
    # FLUX.2 [klein]'s model card: prompt following depends heavily on the prompting style; describe the
    # scene as prose, subject first; cfg 1 (distilled) ignores the negative.
    "flux2": ("FLUX.2 klein 4B (distilled, follows prose closely). Write one natural-language paragraph, 50-100 "
              "words: the subject first and what it is doing, then the setting, composition, camera/lens, "
              "lighting, palette and mood. For people, say what each hand holds and where the food or cup is "
              "relative to the mouth. Short text can be rendered (exact words in double quotes), otherwise "
              "say 'no text'. Negative prompt is ignored: return an empty string."),
    # Qwen-Image-2512's model card: long, detailed prompts (its examples run 80-150 words) and much better
    # people, faces and hands than before; a real negative prompt (cfg 1 here with the Lightning LoRA, so
    # it matters little).
    "qwen_image": ("Qwen-Image 2512 (20B; the strongest at people, faces, hands and objects in use, and at "
                   "text). Write one long, concrete natural-language description, 80-150 words, as its model "
                   "card's examples do: the person (age, look, expression, clothes), their pose and exactly "
                   "what the hands and mouth do with the object (the bite, the sip, the grip), the object's "
                   "parts and textures, the setting and background objects, the light, the camera and the "
                   "style (e.g. 'a casual phone snapshot', 'a cinematic film still'). It renders text "
                   "accurately: put exact words in double quotes. Negative prompt is used a little: list "
                   "artefacts to avoid (e.g. 'low resolution, deformed limbs, deformed fingers, waxy skin, "
                   "oversaturated, AI look, messy composition, blurry text')."),
}
# Real LTX-Video clips barely left the start image when the prompt said the subject "stands", "holds
# still" or "slowly turns its head" and the negative banned "fast motion" and "camera shake"; with a
# walking prompt and a negative of artefacts only, the same picture and seed clearly moved.
VIDEO_GUIDE = ("Image-to-video model. The start frame is fixed (the chosen still), so do NOT re-describe "
               "everything: name the subject briefly, then describe in present tense the MAIN ACTION of the idea "
               "(what the description says is happening: 'a fox exploring' walks, sniffs and looks around), "
               "already visibly under way within the first second and carried on through the whole shot, in "
               "the order it happens, with a camera move that fits the action (tracking alongside, following "
               "behind, pushing in as it comes closer...) and the background motion that follows from it "
               "(scenery sliding past, snow, steam, reflections). The movement must be clearly visible: never "
               "write that the subject stands, holds still, pauses or only breathes or blinks, and never ask "
               "for slow, subtle or minimal motion, unless the person asked for a still scene. Keep it physically "
               "plausible and consistent with the image, and end with the look and 'natural speed'. 60-110 "
               "words. Example of the kind of prompt that works: 'A red fox walks steadily forward through fresh "
               "snow on a quiet old-town street at night, lifting each paw high and placing it down, its shoulders "
               "rolling and its bushy tail swaying behind it. It keeps walking past the camera, its head turning "
               "to follow a sound as it goes. The camera tracks sideways alongside the fox at eye level, and the "
               "stone walls slide past in the blurred background. Snowflakes fall through the cold blue light. "
               "Realistic wildlife footage, natural speed.' Negative prompt: only visual artefacts to avoid "
               "(low quality, deformed, distorted, morphing, extra limbs, flicker, text, watermark); never ban "
               "movement: no 'fast motion', 'camera shake', 'movement' or anything like them.")
# LTX 2.5 (22B) follows long prompts and moves much more than LTX-Video 2B, so the same motion rules apply
# (the main action under way from the first second, never a negative that bans movement: the 2B real test
# above), plus what its official guide and the Mac runs asked for: one continuous action (it can cut between
# shots inside one clip when asked for several), what must stay the same, and a natural pace.
LTX25_GUIDE = ("LTX 2.5 image-to-video (22B, follows long prompts closely). Start with 'Use the provided start "
               "image as the first frame.' Then describe what happens next, not what is already visible: ONE "
               "continuous action of the idea, already under way in the first second and carried through the "
               "whole clip without a cut, a new shot, a jump in time or a second scene (this model can make "
               "several shots in one clip; here it must make one). Say what must stay the same: the subject's "
               "look, clothes and colours, the setting, the light and the framing the start image sets, and "
               "any product or text exactly as it is. Give one camera move that follows the action (tracking, "
               "following, a slow push-in) and the background motion that follows from it. Natural pace: "
               "real-time speed, no slow motion, no speeding up, nothing sudden that isn't in the idea. The "
               "movement must be clearly visible: never write that the subject stands, holds still, pauses or "
               "only breathes, unless the person asked for a still scene. No dialogue or sounds: the clip is "
               "silent. One flowing paragraph in present tense, 70-130 words, ending with the look and 'natural "
               "pace'. Negative prompt: only visual artefacts (low quality, deformed, morphing, extra limbs, "
               "flicker, cartoon, text, watermark); never ban movement.")
SVD_GUIDE = ("Stable Video Diffusion ignores text. Return an empty prompt and empty negative; instead pick "
             "motion_intensity: 'medium' or 'high' for a shot with action, 'low' (subtle parallax) only for a "
             "still scene the person asked for.")
STILL_SCENE = ("The person asked for a still scene: keep the subject still and let only the camera or the "
               "atmosphere move gently. That is what they want here.")


def video_guide(model: dict) -> str:
    """The motion prompt guide for one video model."""
    style = model.get("prompt_style")
    return SVD_GUIDE if style == "none" else LTX25_GUIDE if style == "ltx25" else VIDEO_GUIDE


# What a director should aim for with each kind of video.
TYPE_GUIDES = {
    "advert": ("An advert. A single clear idea, the product as hero, strong composition with room for "
               "copy, lighting that sells, on-brand throughout, ending on the brand and call to action."),
    "short_film": ("A short narrative film. Characters, a setting and a small story with a beginning, "
                   "middle and end; shots that build emotion and continuity (establishing shot, character "
                   "beats, a turn, a resolution). No products, logos or sales copy."),
    "music_video": ("A music video. Visuals that follow the song's mood, rhythm and any lyrics or theme in "
                    "the brief: recurring motifs, performance or abstract imagery, bold camera moves, shots "
                    "that cut well on the beat. No sales copy."),
    "explainer": ("An explainer. Teach one idea clearly, step by step: an opening hook, then shots that "
                  "each show one step or point in order, then a clear summary. Simple, legible visuals."),
    "documentary": ("A documentary-style piece. Observational, authentic imagery of real places, people and "
                    "moments; natural light and texture; a quiet arc from introduction to reflection."),
    "social": ("A short social clip. Hook in the first shot, vivid and punchy visuals, quick variety, made "
               "for scrolling feeds."),
    "other": ("Follow the description. Build a coherent visual sequence with a clear start, development and "
              "ending that fits what the person asked for."),
}

SYSTEM = (
    "You are the creative director of a small video studio. You turn a person's description into "
    "professional imagery and short video of whatever kind they ask for: adverts, short films, music "
    "videos, explainers, documentaries, social clips and more. Generation runs on open-source models "
    "(SDXL, FLUX, LTX-Video, Wan, Stable Video Diffusion) in ComfyUI on a Mac, so you write prompts "
    "that play to each model's strengths and avoid its weaknesses. Work like a director of that kind of "
    "video (the brief says which kind and what it needs): one clear idea, strong composition, purposeful "
    "lighting and consistent characters, places and style from shot to shot. Only treat the work as "
    "marketing when it is an advert; otherwise never add products, logos, slogans or calls to action. "
    "Respect anything the person says to avoid. Reference images show what they want; each is labelled "
    "with how to use it."
)


# Clean nouns for prompts. The preset labels in VIDEO_TYPES ("Short film / story", "Something else")
# are for menus and must never be pasted into a prompt.
KIND_NOUNS = {"advert": "advert", "short_film": "short film", "music_video": "music video",
              "explainer": "explainer", "documentary": "documentary", "social": "social clip",
              "other": "video"}


def video_kind(brief: dict) -> str:
    return video_type_of(brief)


def kind_label(brief: dict) -> str:
    """The kind of video as a plain noun, e.g. 'short film' or 'video'."""
    return KIND_NOUNS.get(video_kind(brief), "video")


def a_kind(brief: dict) -> str:
    """kind_label with its article: 'a short film', 'an explainer'."""
    noun = kind_label(brief)
    return ("an " if noun[0] in "aeiou" else "a ") + noun


def _noun(brief: dict) -> str:
    """How prompts refer to the piece: 'ad' for adverts, otherwise the kind of video."""
    return "ad" if is_advert(brief) else kind_label(brief)


class DirectorError(RuntimeError):
    """A director call that failed. ``reason`` (optional) tells the studio what kind of failure it
    is: the whole-video build pauses on some (busy, timeout, offline...; see build.PAUSE_ON)."""

    def __init__(self, message: str = "", reason: str | None = None):
        super().__init__(message)
        if reason is not None:
            self.reason = reason


def brief_text(brief: dict, references: list[dict] | None = None) -> str:
    b = brief or {}
    brand = b.get("brand") or {}
    kind = video_kind(b)
    lines = [f"Kind of video: {'video (no set format)' if kind == 'other' else kind_label(b)}. {TYPE_GUIDES.get(kind, TYPE_GUIDES['other'])}",
             f"Description: {b.get('description') or '-'}"]
    if b.get("duration_seconds"):
        lines.append(f"Length: about {b['duration_seconds']} seconds")
    if is_advert(b):
        lines += [f"Product / subject: {b.get('product') or '(not given)'}",
                  f"Audience: {b.get('audience') or '-'}",
                  f"Key message: {b.get('message') or '-'}"]
    else:
        # Product, brand, audience and CTA are advert fields; pass them only if the person filled them in.
        for key, label in (("product", "Subject"), ("audience", "Audience"), ("message", "Key message / theme")):
            if b.get(key):
                lines.append(f"{label}: {b[key]}")
    # Page one of the idea (task 06f): the person's own words, each in its own field. They always win.
    if b.get("must_show"):
        lines.append(f"Must be shown (the person named these): {'; '.join(str(x) for x in b['must_show'])}")
    for key, label in (("setting", "Setting"), ("what_happens", "What happens")):
        if b.get(key):
            lines.append(f"{label}: {b[key]}")
    if is_advert(b) and b.get("closing_message"):
        lines.append(f"Closing message: {b['closing_message']}")
    lines += [
        f"Tone: {b.get('tone') or '-'}",
        f"Visual style notes: {b.get('style_notes') or '-'}",
        f"Platform: {b.get('platform') or '-'} (aspect ratio {b.get('aspect_ratio') or '16:9'})",
        f"Avoid: {b.get('avoid') or '-'}",
    ]
    if is_advert(b):
        lines.append(f"Brand: {brand.get('name') or '-'}; colours: {', '.join(brand.get('colors') or []) or '-'}; "
                     f"tagline: {brand.get('tagline') or '-'}; call to action: {brand.get('cta') or '-'}")
    elif brand.get("colors"):
        lines.append(f"Colours to use: {', '.join(brand['colors'])}")
    for r in references or []:
        lines.append(f"Reference [{r.get('role', 'general')}] {r.get('title', '')}"
                     f"{' - ' + r['notes'] if r.get('notes') else ''}"
                     f"{' (' + r['url'] + ')' if r.get('url') else ''}")
    return "\n".join(lines)


def _clean(v) -> str:
    return " ".join(str(v or "").split())


def _palette(v) -> list[str]:
    if isinstance(v, str):
        v = v.split(",")
    return [_clean(x) for x in (v or []) if _clean(x)]


def needs_look(concept: dict | None) -> bool:
    """True when the concept has no planned look and is missing part of one (e.g. the one-shot
    concept a new video gets from its description). Concepts from the director are complete."""
    if not concept or concept.get("look"):
        return False
    return any(not (_palette(concept.get(k)) if k == "palette" else _clean(concept.get(k)))
               for k in ("visual_style", "palette", "mood", "setting"))


def _recurring_text(rec) -> str:
    """The theme's recurring people or objects as one line: "name (description); ..."."""
    out = []
    for x in rec or []:
        x = {"name": x, "description": ""} if isinstance(x, str) else (x if isinstance(x, dict) else {})
        name, desc = _clean(x.get("name")), _clean(x.get("description"))
        if name or desc:
            out.append(f"{name} ({desc})" if name and desc else name or desc)
    return "; ".join(out)


def _concept_text(concept: dict | None, shot: dict | None) -> str:
    """The chosen concept and its look for a prompt, leaving out anything that isn't filled in."""
    parts = []
    if concept:
        c = concept
        rows = [("Chosen concept", ": ".join(x for x in (_clean(c.get("title")), _clean(c.get("logline"))) if x)),
                ("Idea for the images", _clean(c.get("idea"))),
                ("Visual style", _clean(c.get("visual_style"))),
                ("Palette", ", ".join(_palette(c.get("palette")))),
                ("Mood", _clean(c.get("mood"))),
                ("Setting", _clean(c.get("setting"))),
                # From the approved theme (shots after the first): keep every shot consistent with it.
                ("Lighting (approved theme)", _clean(c.get("lighting"))),
                ("Camera style (approved theme)", _clean(c.get("camera_style"))),
                ("Recurring people or objects (approved theme; keep them looking the same in every shot)",
                 _recurring_text(c.get("recurring")))]
        parts += [f"{k}: {v}" for k, v in rows if v]
    if shot:
        if _clean(shot.get("description")):
            parts.append(f"This shot: {_clean(shot.get('description'))}")
        parts.append(f"Camera: {_clean(shot.get('camera')) or 'your choice'}")
    return "\n".join(parts)


# -- JSON schemas for structured outputs ------------------------------------

def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


STR = {"type": "string"}
CONCEPTS_SCHEMA = _obj({"concepts": {"type": "array", "items": _obj({
    "title": STR, "logline": STR, "visual_style": STR, "palette": {"type": "array", "items": STR},
    "mood": STR, "setting": STR, "why_it_works": STR,
    "shots": {"type": "array", "items": _obj({"description": STR, "camera": STR})},
})}})


def _prompts_schema(ids: list[str], with_motion: bool = False) -> dict:
    item = {"model_id": {"type": "string", "enum": ids}, "prompt": STR, "negative_prompt": STR}
    if with_motion:
        item["motion_intensity"] = {"type": "string", "enum": ["low", "medium", "high"]}
    return _obj({"prompts": {"type": "array", "items": _obj(item)}})


def _video_prompts_schema(ids: list[str]) -> dict:
    """Motion prompts: one item per take of each model. ``take`` numbers a model's takes from 0;
    ``summary`` says in a few words what the take does (shown on the clip)."""
    item = {"model_id": {"type": "string", "enum": ids}, "take": {"type": "integer"}, "summary": STR,
            "prompt": STR, "negative_prompt": STR,
            "motion_intensity": {"type": "string", "enum": ["low", "medium", "high"]}}
    return _obj({"prompts": {"type": "array", "items": _obj(item)}})


def _review_schema(ids: list[str], kind: str = "video", thing_ids: list[str] | None = None) -> dict:
    """``main_flaw`` (images): the biggest flaw, in one short line, shown when no picture is good enough.
    ``thing_ids`` (scene pictures, task 06f): ``thing_checks``, one per scene and thing, whether the thing
    still matches its approved picture (face, clothes, label, shape) and, when not, one plain line."""
    props = {
        "reviews": {"type": "array", "items": _obj({
            "candidate_id": {"type": "string", "enum": ids}, "score": {"type": "integer"},
            "strengths": STR, "issues": STR})},
        "pick_id": {"type": "string", "enum": ids}, "summary": STR,
    }
    if kind == "image":
        props["main_flaw"] = STR
    if thing_ids:
        props["thing_checks"] = {"type": "array", "items": _obj({
            "candidate_id": {"type": "string", "enum": ids}, "thing_id": {"type": "string", "enum": thing_ids},
            "matches": {"type": "boolean"}, "problem": STR})}
    return _obj(props)


def fix_notes_text(shot: dict | None) -> str:
    """For "Try again with these fixes" and "Try the stronger model": what went wrong with the earlier
    pictures (the review's flaws and the person's own words), for the director to fix."""
    notes = [str(n) for n in ((shot or {}).get("fix_notes") or []) if str(n).strip()]
    if not notes:
        return ""
    return ("\n\nThe earlier pictures of this shot weren't good enough. Write new prompts that fix this (keep the "
            "same idea; the person's words come first):\n" + "\n".join(f"- {n}" for n in notes))


LOOK_SCHEMA = _obj({"visual_style": STR, "palette": {"type": "array", "items": STR}, "mood": STR,
                    "setting": STR, "idea": STR})


def _plan_prompts_schema(ids: list[str]) -> dict:
    """The look first, then the prompts that follow it: one call instead of two."""
    return _obj({"look": LOOK_SCHEMA, "prompts": _prompts_schema(ids)["properties"]["prompts"]})


def _theme_schema(image_ids: list[str], video_ids: list[str]) -> dict:
    """The theme: the look, then lighting, camera, recurring people/objects, models and the shot list.
    A model field is an enum of the installed models offered (an empty string when none is)."""
    pick = lambda ids: {"type": "string", "enum": list(ids) or [""]}  # noqa: E731
    return _obj({**LOOK_SCHEMA["properties"], "lighting": STR, "camera_style": STR,
                 "recurring": {"type": "array", "items": _obj({"name": STR, "description": STR})},
                 "image_model": pick(image_ids), "video_model": pick(video_ids),
                 "shots": {"type": "array", "items": _obj({"description": STR, "camera": STR})},
                 "note": STR})


# The things an idea needs (task 06f): each person, product or object, and place that must look right or
# stay the same, which shots it is in (0 = the first shot), and the scene that combines them.
THINGS_SCHEMA = _obj({"things": {"type": "array", "items": _obj({
    "name": STR, "description": STR, "why": STR, "kind": {"type": "string", "enum": ["person", "object", "place"]},
    "shots": {"type": "array", "items": {"type": "integer"}}})}, "scene": STR})

REFINE_SCHEMA = _obj({"prompt": STR, "negative_prompt": STR, "note": STR})
COPY_SCHEMA = _obj({"headline": STR, "tagline": STR, "cta": STR, "caption": STR,
                    "hashtags": {"type": "array", "items": STR}, "voiceover": STR, "end_card_color": STR})


class BudgetError(DirectorError):
    """A paid call was stopped before it was sent because it would pass the monthly budget."""
    reason = "budget"


class BaseDirector:
    name = "base"

    def __init__(self):
        self.last_usage: dict = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        # Set by the studio: checks each paid call against the monthly budget before it is sent.
        # ``budget.reserve(estimate_usd, model, action, max_usd=...)`` -> hold of the most the call
        # can cost (raises BudgetError to stop); ``budget.settle(hold, cost_usd_or_None, usage)``
        # after the call, sent or not.
        self.budget = None
        # Measured averages per call kind: ``stats(model, action, effort)`` -> dict | None.
        self.stats = None

    def info(self) -> dict:
        return {"provider": self.name}

    def plan_things(self, brief, references, ref_images):
        """What the video needs a picture of (task 06f): {"things": [...], "scene": str}. Simple word rules
        here; directors that ask a model override it (one call with THINGS_SCHEMA)."""
        from .things import offline_plan
        plan = offline_plan(brief)
        return {"things": plan["things"], "scene": plan["scene"]}

    def plan_and_image_prompts(self, brief, references, concept, shot, models, ref_images):
        """Plan the look from the description (one short plan), then write the image prompts that
        follow it. Returns {"look": {visual_style, palette, mood, setting, idea}, "prompts": [...]}."""
        look = offline_look(brief, concept)
        res = self.image_prompts(brief, references, {**(concept or {}), **look}, shot, models, ref_images)
        return {"look": look, "prompts": (res or {}).get("prompts", [])}


class PromptDirector(BaseDirector):
    """The director's prompts and answer schemas, written once and shared by every director that
    asks a model: ``ClaudeDirector`` (the Anthropic API, with a key) and ``ClaudeCliDirector``
    (the installed Claude Code CLI, on the person's Claude plan; studio/cli_director.py) and
    ``CodexCliDirector`` (ChatGPT through the installed Codex CLI; studio/codex_director.py). A
    subclass only says how one call is sent: ``_call(action, content, schema, effort)`` gets the
    content blocks (text, and images as base64 blocks) and the JSON schema of the answer, and
    returns the answer as a dict."""
    name = "prompts"
    # Directors that don't charge per call (a plan's usage limits instead) set this to True.
    plan_based = False

    def _call(self, action: str, content: list, schema: dict, effort: str | None = None,
              max_tokens: int = DIRECTOR_MAX_TOKENS) -> dict:
        raise NotImplementedError

    @staticmethod
    def _images(images: list[tuple[str, bytes, str]]) -> list:
        blocks = []
        for label, data, mtype in images:
            blocks.append({"type": "text", "text": label})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": mtype,
                                                       "data": base64.standard_b64encode(data).decode()}})
        return blocks

    def concepts(self, brief, references, ref_images, count=3, shots=3, clip_seconds=3.0):
        noun = _noun(brief)
        first = ("the first is the hero shot that everything revolves around" if is_advert(brief) else
                 "in running order, so together they tell the whole piece from opening to ending")
        why = "why it works for this audience" if is_advert(brief) else "why it works for this idea"
        content = self._images(ref_images) + [{"type": "text", "text": (
            f"Brief:\n{brief_text(brief, references)}\n\nPropose {count} distinct creative concepts for "
            f"this {noun}, all about the idea in the description. Each needs a short title, a one-sentence "
            f"logline, visual style, a 3-5 colour palette (names or hex), mood, setting, {why}, and a shot "
            f"list of exactly {shots} shots of about {clip_seconds:g} seconds each ({first}). Shot "
            f"descriptions should be visual and specific, and keep characters and places consistent between "
            f"shots; camera is the framing/move. Make the concepts genuinely different from each other.")}]
        return self._call("concepts", content, CONCEPTS_SCHEMA)

    def _image_prompts_ask(self, brief, models) -> str:
        guide = "\n".join(f"- {m['id']} ({m['name']}): {STYLE_GUIDES.get(m.get('prompt_style'), STYLE_GUIDES['natural'])}"
                          for m in models)
        return (f"Write one text-to-image prompt per model for this shot, each tailored to its model:\n{guide}\n\n"
                f"All prompts must depict the same shot and idea so the models can be compared fairly. "
                + (f"Leave natural negative space for ad copy where it suits the platform's aspect ratio "
                   f"({brief.get('aspect_ratio', '16:9')})." if is_advert(brief) else
                   f"Frame it for the {brief.get('aspect_ratio', '16:9')} aspect ratio as a still from "
                   f"{a_kind(brief)}; keep characters, wardrobe and places consistent with the concept. "
                   f"No text, logos or products unless the description asks for them."))

    def image_prompts(self, brief, references, concept, shot, models, ref_images):
        content = self._images(ref_images) + [{"type": "text", "text": (
            f"Client brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n"
            + self._image_prompts_ask(brief, models) + fix_notes_text(shot))}]
        return self._call("image_prompts", content, _prompts_schema([m["id"] for m in models]))

    def plan_things(self, brief, references, ref_images):
        """One call: the things the video needs a picture of, and the scene that combines them."""
        content = self._images(ref_images) + [{"type": "text", "text": (
            f"Client brief:\n{brief_text(brief, references)}\n\nList what this {_noun(brief)} needs a picture "
            f"of before any scene is made: each person, product or object, and place that must look right or "
            f"stay the same from shot to shot. For each: a short name, one line on how it looks (description), "
            f"why it is needed, kind (person, object or place) and the shots it is in (0 = the first shot). "
            f"Include everything the person named under 'Must be shown', with their name for it. Usually 1 to "
            f"4 things; an idea with one subject (e.g. a red fox exploring a snowy town) is one thing. People "
            f"are adults unless the brief says otherwise, and clearly adults when alcohol, gambling or similar "
            f"is shown. Keep a real brand's label or logo only when the brief names or uploads it; otherwise "
            f"describe an invented, plain label. Then 'scene': one or two sentences of the first shot with "
            f"every thing together (e.g. the person drinking from that bottle at the bar).")}]
        return self._call("things_plan", content, THINGS_SCHEMA)

    def plan_and_image_prompts(self, brief, references, concept, shot, models, ref_images):
        """One call: a short plan of the look from the description, then prompts that follow it."""
        c = concept or {}
        kept = [f"{k.replace('_', ' ')}: {', '.join(_palette(c[k])) if k == 'palette' else _clean(c[k])}"
                for k in LOOK_FIELDS if (_palette(c.get(k)) if k == "palette" else _clean(c.get(k)))]
        plan = (f"First plan the look of this {_noun(brief)} from the description, briefly, in 'look': "
                f"visual_style (one line: medium, lighting, lens, texture), palette (3-5 colours, names or hex), "
                f"mood (a few words), setting (where it happens, one line) and idea (one or two sentences: "
                f"what the images show and why). It is a starting point for the first images; it may change "
                f"after the first clips. Follow the description, tone, style notes and references"
                + ("" if not kept else "; keep what the person already chose (" + "; ".join(kept) + ")")
                + ". Then write the prompts so every one follows that look.\n\n")
        content = self._images(ref_images) + [{"type": "text", "text": (
            f"Client brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n"
            + plan + self._image_prompts_ask(brief, models) + fix_notes_text(shot))}]
        return self._call("plan_image_prompts", content, _plan_prompts_schema([m["id"] for m in models]))

    def review(self, brief, references, concept, shot, items, kind="image", things=None):
        """``items``: (candidate id, picture bytes, media type, model name) each; for clips the bytes may
        be a list of frames in order, ``[(bytes, media type, seconds), ...]``, and the model name may
        carry the measured movement. ``things`` (scene pictures, task 06f): (thing id, name, description,
        approved picture bytes, media type) each, so the review can say whether each thing still matches."""
        blocks = []
        for tid, name, desc, data, mtype in things or []:
            blocks += self._images([(f"Approved picture of thing {tid}: {name} ({desc})", data, mtype)])
        for cid, data, mtype, model_name in items:
            if isinstance(data, list):
                n = len(data)
                blocks.append({"type": "text", "text": f"Candidate {cid} (model: {model_name}): {n} frames in "
                                                       f"order, from the start of the clip to the end."})
                blocks += self._images([(f"Candidate {cid}, frame {i} of {n}" + (f" (at {t:.1f} s)" if t is not None else ""),
                                         fd, fm) for i, (fd, fm, t) in enumerate(data, 1)])
            else:
                blocks += self._images([(f"Candidate {cid} (model: {model_name})", data, mtype)])
        what = "still images" if kind == "image" else \
            "video clips (each shown as frames in order from start to end, so you can judge the movement)"
        judge = "how well it will animate" if kind == "image" else \
            ("the movement (is the main action clearly happening from the start and carried through, smooth "
             "and natural, with bodies, faces and objects staying intact? a clip that barely moves is a flaw)")
        blocks.append({"type": "text", "text": (
            f"Brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n"
            f"Review these candidate {what} as a creative director choosing the best one for this shot of "
            f"the {_noun(brief)}. Score each 1-10 on brief fit, composition, realism/craft, "
            f"{'brand fit' if is_advert(brief) else 'fit with the concept and mood'} and {judge}. Name the "
            f"best one (pick_id) and give a one-paragraph summary. Be concrete and honest about flaws "
            f"(warped hands, garbled text, plastic skin"
            f"{', wrong product details' if is_advert(brief) else ', inconsistent characters'}"
            f"{', food or drink touching the face wrongly, missing parts of the food' if kind == 'image' else ''})."
            + (" In main_flaw, name the biggest flaw the pictures share, in one short plain sentence a "
               "non-expert understands (e.g. 'The cheese runs from her lips to the bun like a tongue')."
               if kind == "image" else "")
            + (" These are scene pictures made from the approved pictures shown first. In thing_checks, for "
               "each candidate and each thing, say whether the thing still matches its approved picture "
               "(face, clothes, label, shape); when it doesn't, say what differs in one short plain line "
               "(e.g. 'The label on the bottle is green, not cream')." if things else ""))})
        return self._call("review", blocks, _review_schema([i[0] for i in items], kind, [t[0] for t in things or []] or None),
                          effort="medium")

    def video_prompts(self, brief, references, concept, shot, models, still, clip_seconds=3.0, takes=None):
        """Motion prompts for each model, in one call. ``takes``: {model id: how many takes} (default 1
        each); several takes of one model get clearly different movements, each a complete prompt."""
        takes = {m["id"]: max(1, int((takes or {}).get(m["id"], 1))) for m in models}
        guide = "\n".join(f"- {m['id']} ({m['name']}): {video_guide(m)}" for m in models)
        counts = "; ".join(f"{m['id']}: {takes[m['id']]} take{'s' if takes[m['id']] > 1 else ''}" for m in models)
        several = any(n > 1 for n in takes.values())
        ask = (f"Write image-to-video prompts to animate the start frame into a ~{clip_seconds:g} second shot of "
               f"the {_noun(brief)}. Follow any 'motion' reference notes in the brief.\n{guide}\n\n"
               f"Takes per model: {counts}. Return one item per take: model_id, take (0, 1, ... for each model), "
               f"summary (3-6 plain words on what the take does, e.g. 'Walks past the camera'), prompt, "
               f"negative_prompt and motion_intensity (your best guess for models that use text too).")
        if several:
            ask += (" Several takes of one model must show clearly different movements of the same main action, "
                    "each a complete prompt written from scratch, not the same prompt with a sentence added "
                    "(for example: take 0 walks past the camera as it tracks alongside; take 1 turns and trots "
                    "away as the camera follows behind). For Stable Video Diffusion, give each take a different "
                    "motion_intensity.")
        if motion.wants_still(brief, shot, references):
            ask += " " + STILL_SCENE
        content = (self._images([("The chosen start frame:", still[0], still[1])]) if still else []) + [
            {"type": "text", "text": f"Brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n{ask}"}]
        return self._call("video_prompts", content, _video_prompts_schema([m["id"] for m in models]))

    def refine(self, brief, model, kind, prompt, negative, feedback, image=None, concept=None):
        guide = video_guide(model) if kind == "video" else \
            STYLE_GUIDES.get(model.get("prompt_style"), STYLE_GUIDES["natural"])
        content = (self._images([("The current result:", image[0], image[1])]) if image else []) + [
            {"type": "text", "text": (
                f"Brief:\n{brief_text(brief)}\n\n"
                + (f"{_concept_text(concept, None)}\n\n" if concept else "")
                + f"Model: {model['name']}. {guide}\n\nCurrent prompt:\n"
                f"{prompt}\nCurrent negative prompt:\n{negative or '-'}\n\nThe person's feedback: {feedback}\n\n"
                f"Rewrite the prompt (and negative prompt) to address the feedback while keeping what works. "
                f"In 'note', say in one sentence what you changed.")}]
        return self._call("refine", content, REFINE_SCHEMA, effort="medium")

    def ad_copy(self, brief, references, concept):
        secs = (brief or {}).get("duration_seconds") or 15
        if is_advert(brief):
            ask = (f"Write the ad copy: a headline (max 7 words), a tagline, a call to action (2-4 words), a "
                   f"social caption (1-2 sentences), 5 hashtags without '#', a voiceover script that fits the "
                   f"ad's length of about {secs} seconds (about 2.5 words per second), and an end_card_color "
                   f"hex that suits the palette. Keep the brand's own tagline/CTA if given.")
        else:
            ask = (f"Write the words to go with this {_noun(brief)} (it is not an advert, so no selling): "
                   f"headline = its title (max 7 words), tagline = a one-line subtitle or credit, cta = an "
                   f"optional closing line for the end card (or an empty string), a social caption (1-2 "
                   f"sentences) to post it with, 5 hashtags without '#', a voiceover / narration script that "
                   f"fits about {secs} seconds (about 2.5 words per second; an empty string if narration "
                   f"would not suit it, e.g. a music video), and an end_card_color hex that suits the palette.")
        content = [{"type": "text", "text": (
            f"Brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, None)}\n\n{ask}")}]
        return self._call("ad_copy", content, COPY_SCHEMA, effort="medium")

    def theme(self, brief, references, concept, hero, images, clips, shots, clip_seconds, image_models,
              video_models, current=None, change=None, preferred=None):
        """The theme of the whole video from the idea and the approved images and clips. ``images`` /
        ``clips``: (label, bytes, media type) of the approved stills and frames of the approved clips.
        ``current`` + ``change``: revise the current theme from the person's words."""
        pref = preferred or {}

        def menu(models, kind):
            if not models:
                return f"No {kind} model is installed: set {kind}_model to an empty string."
            return "\n".join(f"- {m['id']} ({m['name']})" + (" - the person approved work from this one"
                                                             if m["id"] in pref.get(kind, []) else "")
                             for m in models)
        ask = (f"The person approved the images and example clips shown above for the first (hero) shot of "
               f"this {_noun(brief)}. Write the theme of the whole video, so every later shot matches them: "
               f"visual_style (medium, lens, texture), palette (3-5 colours), mood, setting, idea (one or two "
               f"sentences), lighting, camera_style (framing and movement across the video), recurring (the "
               f"people or objects that appear in several shots, each with a description precise enough to keep "
               f"them the same: face, hair, clothes, materials, colours), image_model and video_model (the best "
               f"for the rest of the video, from the installed ones below), and shots: exactly {shots} shots of "
               f"about {clip_seconds:g} seconds each, in running order, shot 1 being the approved hero shot "
               f"({_clean((hero or {}).get('description')) or 'as shown'}). Shot descriptions are visual and "
               f"specific; camera is the framing/move. Follow what the approved images and clips show rather "
               f"than the earlier plan where they differ. In 'note', one sentence on what the theme keeps from "
               f"the approved work.\n\nImage models:\n{menu(image_models, 'image')}\n\nVideo models:\n"
               f"{menu(video_models, 'video')}")
        if current:
            keep = {k: current.get(k) for k in LOOK_FIELDS + ("lighting", "camera_style", "recurring",
                                                               "image_model", "video_model", "shots")}
            ask += (f"\n\nThe current theme:\n{json.dumps(keep, indent=1)}\n\nThe person asks for this change: "
                    f"{change or '(write it again)'}\nRevise the theme to do that, keeping everything they didn't "
                    f"ask to change; in 'note', say in one sentence what you changed.")
        content = self._images(list(images) + list(clips)) + [{"type": "text", "text": (
            f"Brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, None)}\n\n{ask}")}]
        return self._call("theme", content, _theme_schema([m["id"] for m in image_models],
                                                          [m["id"] for m in video_models]))


class ClaudeDirector(PromptDirector):
    name = "claude"

    def __init__(self, model: str = DEFAULT_MODEL, effort: str = "high", api_key: str | None = None):
        super().__init__()
        try:
            import anthropic  # noqa: F401
        except ImportError as e:
            raise DirectorError("The 'anthropic' package is not installed (pip install anthropic).") from e
        import anthropic
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
        self.model = model or DEFAULT_MODEL
        self.effort = effort or "high"

    def info(self) -> dict:
        return {"provider": self.name, "model": self.model, "effort": self.effort,
                "priced": model_price(self.model) is not None}

    def estimate_call(self, action: str, content: list, effort: str | None = None,
                      max_tokens: int = DIRECTOR_MAX_TOKENS) -> dict:
        """Tokens and USD for this call, worked out before it is sent (cost None if unpriced).
        ``cost_usd`` is the typical cost; ``max_cost_usd`` the most it can cost: its known input
        plus ``max_tokens`` of output. The budget holds this; a dearer refusal fallback or a
        longer real input than counted can still cost slightly more (see docs/API.md, "The limit")."""
        eff = FIXED_EFFORT.get(action, effort or self.effort)
        chars = sum(len(b.get("text", "")) for b in content if b.get("type") == "text")
        images = sum(b.get("type") == "image" for b in content)
        measured = self.stats(self.model, action, eff) if self.stats else None
        inp, out, basis = estimate_tokens(action, eff, images, text_chars=chars, measured=measured)
        return {"action": action, "input_tokens": inp, "output_tokens": out, "basis": basis,
                "cost_usd": call_cost(self.model, inp, out),
                "max_output_tokens": max_tokens, "max_cost_usd": call_cost(self.model, inp, max_tokens)}

    def _call(self, action: str, content: list, schema: dict, effort: str | None = None,
              max_tokens: int = DIRECTOR_MAX_TOKENS) -> dict:
        a = self._anthropic
        est = self.estimate_call(action, content, effort, max_tokens)
        hold = self.budget.reserve(est["cost_usd"], self.model, action, max_usd=est["max_cost_usd"]) \
            if self.budget else None
        cost, usage = 0.0, None
        try:
            kwargs = dict(
                model=self.model,
                max_tokens=max_tokens,
                betas=["server-side-fallback-2026-07-01"],
                thinking={"type": "adaptive"},
                system=SYSTEM,
                messages=[{"role": "user", "content": content}],
            )
            # Refusal fallbacks route a declined request to another model server-side. These options
            # (fallbacks "default" with the server-side-fallback-2026-07-01 beta, adaptive thinking,
            # output_config effort + json_schema format) were checked against Anthropic's current
            # documentation.
            newer = {"fallbacks": "default",
                     "output_config": {"effort": effort or self.effort,
                                       "format": {"type": "json_schema", "schema": schema}}}
            try:
                try:
                    resp = self.client.beta.messages.create(**kwargs, **newer)
                except TypeError:
                    # Older SDK builds don't know these parameters yet; send them as raw body fields.
                    resp = self.client.beta.messages.create(**kwargs, extra_body=newer)
            except a.AuthenticationError as e:
                raise DirectorError("Anthropic API key was rejected. Check it in Settings.") from e
            except a.RateLimitError as e:
                raise DirectorError("The director is rate limited right now; try again in a minute.", "busy") from e
            except a.APIStatusError as e:
                busy = e.status_code == 529 or e.status_code >= 500    # overloaded, or a server error
                raise DirectorError(f"Director API error ({e.status_code}): {getattr(e, 'message', e)}",
                                    "busy" if busy else None) from e
            except a.APITimeoutError as e:
                raise DirectorError("The Anthropic API took too long to answer. Try again.", "timeout") from e
            except a.APIConnectionError as e:
                raise DirectorError("Couldn't reach the Anthropic API. Check your internet connection.", "offline") from e
            u = resp.usage
            plain = u.input_tokens or 0
            cread = getattr(u, "cache_read_input_tokens", 0) or 0
            cwrite = getattr(u, "cache_creation_input_tokens", 0) or 0
            out = u.output_tokens or 0
            # The model that answered: a refusal fallback may have served it.
            served = getattr(resp, "model", None)
            served = served if isinstance(served, str) and served else self.model
            cost = call_cost(served, plain, out, cread, cwrite)
            priced = cost is not None
            if cost is None and est["max_cost_usd"] is not None:
                # A fallback model with no known price answered: count the most the call could
                # have cost (what the budget held) rather than nothing.
                cost = est["max_cost_usd"]
            usage = {"action": action, "effort": FIXED_EFFORT.get(action, effort or self.effort),
                     "model": served, "requested_model": self.model,
                     "input_tokens": plain + cread + cwrite, "output_tokens": out,
                     "images": sum(b.get("type") == "image" for b in content),
                     "cost_usd": cost, "priced": priced}
            self.last_usage = usage
        finally:
            if self.budget:
                self.budget.settle(hold, cost, usage)
        if resp.stop_reason == "refusal":
            raise DirectorError("The director declined this request. Try rewording the brief.")
        if resp.stop_reason == "max_tokens":
            raise DirectorError("The director's answer was cut off; try again.")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            return json.loads(text)
        except ValueError as e:
            raise DirectorError("The director returned an unreadable answer; try again.") from e

# -- offline templates ------------------------------------------------------

# Story beats per kind of video; {s} is the subject taken from the description.
STORY_BEATS = {
    "short_film": ["Establishing wide shot, the world of the story: {s}", "Introducing the main character: {s}",
                   "A quiet everyday routine: {s}", "The turning point, something changes: {s}",
                   "Close on the character's face as they react: {s}", "The struggle at the heart of the story: {s}",
                   "The emotional climax: {s}", "Aftermath, the world a little different: {s}",
                   "Final image, the resolution: {s}"],
    "music_video": ["Opening image that sets the mood: {s}", "The performer or central figure: {s}",
                    "A recurring visual motif: {s}", "Bodies, light or nature moving in rhythm: {s}",
                    "An abstract, dreamlike interpretation: {s}", "A close-up detail that cuts on the beat: {s}",
                    "The energy peaks for the chorus: {s}", "The motif returns, transformed: {s}",
                    "Closing image as the song fades: {s}"],
    "explainer": ["The hook, the question behind it: {s}", "A simple overview: {s}",
                  "Step one, shown clearly: {s}", "Step two, shown clearly: {s}",
                  "Step three, shown clearly: {s}", "A close-up that makes the key detail obvious: {s}",
                  "Everything working together: {s}", "Summary shot that brings it together: {s}"],
    "documentary": ["Establishing shot of the place: {s}", "Portrait of the people: {s}",
                    "Hands at work, the daily routine: {s}", "An observational detail: {s}",
                    "A candid moment: {s}", "The wider context: {s}",
                    "A reflective, lingering shot: {s}", "Closing wide shot as the day ends: {s}"],
    "social": ["A scroll-stopping opening image: {s}", "Close-up reveal: {s}", "Quick cut, in action: {s}",
               "A surprising angle: {s}", "The payoff moment: {s}", "A final punchy frame: {s}"],
    "other": ["Opening image: {s}", "A closer look: {s}", "In motion: {s}",
              "A new perspective: {s}", "The key moment: {s}", "A revealing detail: {s}",
              "At its most striking: {s}", "Closing image: {s}"],
}
# Three looks for non-advert concepts: title, logline, style, mood, setting, palette, camera moves.
APPROACHES = [
    ("Quiet and intimate", "{s}, told up close and gently as {a_noun}.",
     "naturalistic cinematic film still, soft window light, shallow depth of field, 35mm film grain",
     "tender", "the real, lived-in places of {s}", ["warm amber", "soft grey", "muted teal"],
     ["slow push-in", "static close-up", "gentle handheld drift", "rack focus", "slow dolly out"]),
    ("Epic and atmospheric", "{s} on a grand scale, with sweeping light and weather as {a_noun}.",
     "epic widescreen cinematography, dramatic volumetric light, anamorphic lens, rich contrast",
     "awe-struck", "vast, atmospheric landscapes around {s}", ["deep navy", "storm grey", "golden light"],
     ["sweeping aerial", "slow crane up", "wide tracking shot", "slow orbit", "dramatic push-in"]),
    ("Dreamlike", "{s} reimagined as a vivid, surreal {noun}.",
     "surreal dreamlike imagery, saturated colour, soft glow, painterly composition",
     "wondrous", "a heightened, dreamlike version of {s}", ["violet", "coral", "midnight blue"],
     ["floating drift", "slow spin", "lateral glide", "slow zoom through", "tilt reveal"]),
]
_LEADS = ("a short film about", "short film about", "a music video for", "a music video about", "music video for",
          "music video about", "an explainer about", "an explainer on", "explainer about", "a documentary about",
          "a documentary on", "a video about", "a video of", "video about", "a film about", "a clip about",
          "a story about", "an advert for", "an ad for", "a commercial for")


_RUNNY = re.compile(r"\b(melting|melted|dripping|drips|dripped|oozing|oozes|stringy|gooey|runny)\b\s*", re.I)
_EAT = re.compile(r"\b(eats?|eating|ate|bites?|biting|bit into|takes? a bite of|taking a bite of|munch(?:es|ing)?|"
                  r"devour(?:s|ing)?|chew(?:s|ing)?)\b", re.I)
_DRINK = re.compile(r"\b(drinks?|drinking|drank|sips?|sipping|gulps?|gulping|slurps?|slurping)\b", re.I)
# What a drink is held in: the one the idea names, else the usual one for the drink, else "the glass".
_VESSEL = re.compile(r"\b(bottle|glass|can|mug|cup|pint|flute|tumbler|teacup|carton|jar|goblet|stein|"
                     r"coconut|thermos|flask)s?\b", re.I)
_DRINK_VESSEL = [(r"beer|lager|ale|cider|kombucha", "bottle"), (r"coffee|tea|latte|cappuccino|espresso|cocoa|"
                  r"hot chocolate|flat white|americano", "cup"), (r"cola|soda|energy drink|fizzy|lemonade", "can"),
                 (r"wine|champagne|prosecco|cocktail|whisky|whiskey|gin|juice|milk|water|smoothie", "glass")]


def _vessel(text: str) -> str:
    m = _VESSEL.search(text)
    if m:
        return m.group(1).lower()
    for words, vessel in _DRINK_VESSEL:
        if re.search(rf"\b({words})\b", text, re.I):
            return vessel
    return "glass"


def _about(m: re.Match, verb: str) -> str:
    """"about to <verb>", with "is" for a verb that said it by itself ("A man eats" -> "A man is about to")."""
    w = m.group(0).lower()
    finite = w in ("ate", "drank") or (w.endswith("s") and not w.endswith("ss"))
    return ("is about to " if finite else "about to ") + verb


def sdxl_moment(desc: str) -> str:
    """An action in the middle turned into one clear moment SDXL can draw (SDXL_MOMENT), only when a person
    does the eating or drinking (``ideas.person_action``; "The soup tastes great" stays as it is): eating
    becomes the food held just in front of the open mouth with its layers facing the camera, drinking the
    drink's own bottle, glass, can or mug just before the lips, and no 'melting' or 'dripping' words near
    the face."""
    action = person_action(desc)
    if not action:
        return str(desc or "").strip()
    d = _RUNNY.sub("", str(desc or "")).strip()
    if action == "eat" and _EAT.search(d):
        d = _EAT.sub(lambda m: _about(m, "bite into"), d, count=1)
        layers = ("bun, juicy patty, melted cheese on the patty, tomato and lettuce each visible"
                  if re.search(r"\b(burger|cheeseburger|hamburger|sandwich|sub|wrap|taco)\b", d, re.I)
                  else "every part of the food visible")
        return (d.rstrip(". ") + ", held in both hands just in front of the open mouth, not touching the lips, "
                f"its layers facing the camera, {layers}, five fingers on each hand")
    if action == "drink" and _DRINK.search(d):
        d = _DRINK.sub(lambda m: _about(m, "sip"), d, count=1)
        d = re.sub(rf"\babout to sip (?:from |out of )?(?=(?:a|an|the|her|his|their|my|your) (?:\w+ )?{_VESSEL.pattern[2:]})",
                   "about to sip from ", d, flags=re.I)
        return d.rstrip(". ") + f", the {_vessel(d)} held just below the lips, hand wrapped around it, five fingers"
    return d


def offline_fix_words(notes) -> str:
    """The person's own words from "Try again with these fixes" (the offline templates can't read a review)."""
    for n in notes or []:
        n = str(n)
        if n.startswith("The person says: "):
            return n[len("The person says: "):].strip()
    return ""


def _subject(brief: dict) -> str:
    """A short subject phrase from the description: 'a short film about a lighthouse keeper' -> 'a lighthouse keeper'."""
    text = " ".join(str((brief or {}).get("description") or "").split()).rstrip(".!")
    low = text.lower()
    for lead in _LEADS:
        if low.startswith(lead):
            text = text[len(lead):].strip(" ,:-")
            break
    first = text.split(". ")[0]
    words = first.split()
    return " ".join(words[:14]) if words else (brief or {}).get("product") or ""


# A starting look per kind of video for the offline director: (visual style, palette, mood, setting, idea).
# {s} is the subject from the description; {a_noun} is e.g. "a short film".
KIND_LOOKS = {
    "advert": ("high-end commercial product photography, clean composition, soft directional light, crisp focus",
               ["warm white", "charcoal", "a bright accent colour"], "confident and premium",
               "a minimal studio set with a soft gradient backdrop",
               "{s} as the hero of every frame, beautifully lit, with room for the headline."),
    "short_film": ("naturalistic cinematic film still, motivated window light, shallow depth of field, 35mm film grain",
                   ["warm amber", "soft grey", "muted teal"], "tender and quiet",
                   "the real, lived-in places of {s}",
                   "{s}, told up close as {a_noun}: the same characters and places from shot to shot."),
    "music_video": ("bold stylised music-video imagery, strong coloured light, high contrast, dynamic framing",
                    ["electric blue", "magenta", "deep black"], "energetic and dreamlike",
                    "a striking stage-like space built around {s}",
                    "{s} as recurring visual motifs that cut well on the beat."),
    "explainer": ("clean, simple and well-lit imagery, uncluttered backgrounds, clear focus on one thing at a time",
                  ["bright white", "friendly blue", "warm yellow"], "clear and friendly",
                  "a tidy, bright space that suits {s}",
                  "{s}, shown one clear step at a time."),
    "documentary": ("observational documentary photography, natural light, real textures, handheld feel",
                    ["earthy brown", "natural green", "soft daylight grey"], "honest and reflective",
                    "the real places where {s} happens",
                    "Authentic moments of {s}: real people, places and details."),
    "social": ("vivid, punchy social-media imagery, saturated colour, close framing, crisp light",
               ["hot coral", "sunny yellow", "bright turquoise"], "playful and punchy",
               "a bright, eye-catching setting for {s}",
               "{s} in scroll-stopping, close-up moments."),
    "other": ("cinematic imagery, considered composition, soft natural light, rich detail",
              ["warm gold", "deep blue", "soft cream"], "calm and cinematic",
              "a fitting, atmospheric place for {s}",
              "{s}, shown clearly and beautifully from opening to ending."),
}


def offline_look(brief: dict, concept: dict | None = None) -> dict:
    """A short plan of the look from the brief alone (free, no API). What the person already
    chose (on the concept, or tone / style notes / colours in the brief) wins; nothing is left empty."""
    b = brief or {}
    c = concept or {}
    kind = "advert" if is_advert(b) else video_kind(b)
    style, palette, mood, setting, idea = KIND_LOOKS.get(kind, KIND_LOOKS["other"])
    subj = (b.get("product") if kind == "advert" else None) or _subject(b) or \
        ("the product" if kind == "advert" else "the idea")
    fmt = dict(s=subj, a_noun=a_kind(b))
    look = {
        "visual_style": ", ".join(x for x in (style, _clean(b.get("style_notes"))) if x),
        "palette": _palette((b.get("brand") or {}).get("colors")) or list(palette),
        "mood": _clean(b.get("tone")) or mood,
        "setting": setting.format(**fmt),
        "idea": (lambda t: t[:1].upper() + t[1:])(idea.format(**fmt)),
    }
    for k in LOOK_FIELDS:  # keep what the person wrote on the concept
        v = _palette(c.get(k)) if k == "palette" else _clean(c.get(k))
        if v:
            look[k] = v
    return look


def fill_look(look: dict | None, brief: dict, concept: dict | None = None) -> dict:
    """The look in force: what the person already filled in on the concept wins, the director's
    look fills the gaps, and the brief fills anything still empty, so no prompt gets an empty piece."""
    base = offline_look(brief, concept)
    c = concept or {}
    out = {}
    for k in LOOK_FIELDS:
        read = _palette if k == "palette" else _clean
        out[k] = read(c.get(k)) or read((look or {}).get(k)) or base[k]
    return out


def _spread(descs: list[str], cams: list[str], n: int) -> list[dict]:
    """Stretch or squeeze a list of beats to exactly ``n`` shots, keeping their order."""
    n = max(1, int(n))
    out, seen = [], {}
    variants = ["", " (closer)", " (another angle)", " (wider)", " (later)"]
    for i in range(n):
        d = descs[round(i * (len(descs) - 1) / (n - 1)) if n > 1 else 0]
        k = seen.get(d, 0)
        seen[d] = k + 1
        out.append({"description": d + (variants[k % len(variants)] if k else ""), "camera": cams[i % len(cams)]})
    return out


# The offline director's movements, one per take: the main action already under way, carried through,
# with a camera move that follows it. {s}/{subj}: the subject; {action}: the shot's description.
OFFLINE_MOVES = (
    {"summary": "Moves past the camera", "svd": "medium", "text": (
        "{lead}{s} is already moving as the shot begins and keeps going for all {secs} seconds, travelling "
        "steadily forward through the scene and past the camera, every step and movement clearly visible. The "
        "camera tracks sideways alongside at eye level and the background slides past.")},
    {"summary": "Turns and heads away", "svd": "high", "text": (
        "{lead}From the first moment {subj} turns and heads away into the scene, moving briskly and "
        "keeping going to the end of the shot. The camera follows behind, moving with it, and the scenery "
        "opens up ahead.")},
    {"summary": "Crosses the frame", "svd": "medium", "text": (
        "{lead}{s} crosses the frame from one side to the other in one continuous movement, already in "
        "motion as the shot starts. The camera pans smoothly to keep it in frame as the setting moves "
        "behind it.")},
)
OFFLINE_PRODUCT_MOVES = (
    {"summary": "Turns as the camera orbits", "svd": "medium", "text": (
        "{lead}{s} turns steadily on its axis from the first frame, catching the light on every surface, "
        "while the camera orbits around it for all {secs} seconds and the reflections sweep across it.")},
    {"summary": "Push-in as light sweeps", "svd": "high", "text": (
        "{lead}The camera pushes in from a wide view to a close-up of {subj} in one continuous move, "
        "starting at once, as a band of light sweeps across it and the background drifts past.")},
    {"summary": "Rises into frame", "svd": "medium", "text": (
        "{lead}{s} rises smoothly into the frame from below and settles at the centre while the camera "
        "tilts up with it, the light sliding across its surfaces as it moves.")},
)
OFFLINE_STILL_MOVES = (
    {"summary": "Still, gentle push-in", "svd": "low", "text": (
        "{lead}{s} stays still, as asked, while the camera pushes in gently and the light and atmosphere "
        "drift softly through the scene.")},
    {"summary": "Still, slow drift", "svd": "low", "text": (
        "{lead}{s} stays still, as asked; the camera drifts slowly sideways and the air moves softly "
        "around it.")},
)
SVD_SUMMARIES = {"low": "Subtle movement", "medium": "Medium movement", "high": "Strong movement"}
OFFLINE_VIDEO_NEGATIVE = ("low quality, worst quality, deformed, distorted, disfigured, morphing, motion artifacts, "
                          "extra limbs, flicker, text, watermark, logo")


class OfflineDirector(BaseDirector):
    """Template-based director: no API, no cost, decent starting prompts."""
    name = "offline"

    def concepts(self, brief, references, ref_images, count=3, shots=3, clip_seconds=3.0):
        if is_advert(brief):
            return {"concepts": self._advert_concepts(brief, count, shots)}
        return {"concepts": self._story_concepts(brief, count, shots)}

    def _advert_concepts(self, brief, count, shots):
        p = brief.get("product") or _subject(brief) or "the product"
        tone = brief.get("tone") or "premium"
        style = brief.get("style_notes") or ""
        palette = (brief.get("brand") or {}).get("colors") or []
        base = [
            ("Hero on a pedestal", f"{p} as a monumental hero object, beautifully lit.",
             f"high-end studio product photography, {style}".strip(", "), "minimal studio set with soft gradient backdrop",
             [f"Hero close-up of {p} on a sculpted pedestal", f"Macro detail of {p}'s texture and materials",
              f"Wide shot of {p} with dramatic rim light"], ["slow push-in", "macro slide", "slow orbit"]),
            ("A moment of life", f"{p} in a real moment with its audience.",
             f"natural lifestyle photography, golden hour, {style}".strip(", "),
             f"an authentic everyday setting for {brief.get('audience') or 'the audience'}",
             [f"{p} in use in a warm lifestyle scene", f"Close-up of hands interacting with {p}",
              f"The audience smiling with {p} in the foreground"], ["handheld drift", "rack focus", "gentle dolly out"]),
            ("Bold graphic", f"{p} against bold colour blocks and graphic shapes.",
             f"bold graphic commercial art direction, saturated colour, hard shadows, {style}".strip(", "),
             "abstract set of colour blocks and geometric props",
             [f"{p} floating among geometric shapes", f"{p} splitting a colour field in two",
              f"{p} centred with space for the headline"], ["quick push-in", "lateral slide", "spin reveal"]),
        ]
        out = []
        for title, logline, vstyle, setting, descs, cams in base[:count]:
            out.append({"title": title, "logline": logline, "visual_style": vstyle,
                        "palette": palette or ["warm white", "charcoal", "accent from the product"],
                        "mood": tone, "setting": setting,
                        "why_it_works": f"Puts {p} front and centre with a clear {tone} feel.",
                        "shots": _spread(descs, cams, shots)})
        return out

    def _story_concepts(self, brief, count, shots):
        kind = video_kind(brief)
        subj = _subject(brief) or "the idea"
        style = brief.get("style_notes") or ""
        palette = (brief.get("brand") or {}).get("colors") or []
        beats = STORY_BEATS.get(kind, STORY_BEATS["other"])
        noun = _noun(brief)
        out = []
        for title, logline, vstyle, mood, setting, pal, cams in APPROACHES[:count]:
            descs = [b.format(s=subj) for b in beats]
            line = logline.format(s=subj, noun=noun, a_noun=a_kind(brief))
            out.append({"title": title, "logline": line[:1].upper() + line[1:],
                        "visual_style": ", ".join(x for x in (vstyle, style) if x),
                        "palette": palette or pal, "mood": brief.get("tone") or mood,
                        "setting": setting.format(s=subj),
                        "why_it_works": f"Tells {subj} as {a_kind(brief)} with a clear {mood} arc "
                                        f"from opening to ending.",
                        "shots": _spread(descs, cams, shots)})
        return out

    def image_prompts(self, brief, references, concept, shot, models, ref_images):
        ad = is_advert(brief)
        # Whatever the concept leaves out comes from the offline look, so no piece is ever empty.
        look = fill_look(concept, brief, concept)
        desc = _clean((shot or {}).get("description")) or _clean(brief.get("product")) or _subject(brief) or "the subject"
        kind_look = "professional advertising photography" if ad else f"cinematic still from {a_kind(brief)}"
        palette = ", ".join(look["palette"])
        avoid = _clean(brief.get("avoid"))
        c = concept or {}
        light = _clean(c.get("lighting"))   # from the approved theme, on shots after the first
        rec = _recurring_text(c.get("recurring"))
        prompts = []
        touch = "touch" in idea_needs(desc, brief.get("description"))
        fix = offline_fix_words((shot or {}).get("fix_notes"))
        for m in models:
            style = m.get("prompt_style")
            if style == "sdxl_anime":
                tags = [sdxl_moment(desc) if touch else desc, rec, look["setting"], f"{palette} colours",
                        f"{look['mood']} mood", light or "soft lighting", fix,
                        "masterpiece, high score, great score, absurdres"]
                prompt = ", ".join(x.strip(" ,.") for x in tags if x and x.strip(" ,."))
                neg = ", ".join(x for x in [m.get("negative") or "lowres, bad anatomy, bad hands, text, watermark", avoid] if x)
            elif style == "sdxl":
                parts = [sdxl_moment(desc) if touch else desc, rec, look["setting"], look["visual_style"],
                         f"{palette} colour palette", f"{look['mood']} mood", fix,
                         kind_look, ("85mm lens, " if ad else "35mm lens, ") + light if light else
                         ("85mm lens, softbox lighting" if ad else "35mm lens, motivated natural lighting"),
                         "sharp focus, high detail"]
                prompt = ", ".join(x.strip(" ,.") for x in parts if x and x.strip(" ,."))
                neg = ", ".join(x for x in ["text, watermark, logo, blurry, lowres, deformed, extra fingers, "
                                            "oversaturated, cluttered background"
                                            + (", fused fingers, food touching the face, cheese on the lips"
                                               if touch else ""), avoid] if x)
            else:
                prompt = (f"A {kind_look}: {desc.rstrip('.')}. The setting is {look['setting'].rstrip('.')}, "
                          f"styled as {look['visual_style'].rstrip('.')}, with a {palette} palette and a "
                          f"{look['mood'].rstrip('.')} mood. "
                          + (f"Featuring {rec.rstrip('.')}, looking the same as in the other shots. " if rec else "")
                          + (f"Shot on {'an 85mm' if ad else 'a 35mm'} lens; lighting: {light.rstrip('.')}; no text."
                             if light else
                             "Shot on an 85mm lens with soft, directional light, crisp focus on the product, no text."
                             if ad else "Shot on a 35mm lens with motivated, atmospheric light, no text.")
                          + (f" Avoid {avoid.rstrip('.')}." if avoid else "")
                          + (" Show where each hand is and exactly what it holds." if touch else "")
                          + (f" {fix.rstrip('.')}." if fix else ""))
                neg = ""
            prompts.append({"model_id": m["id"], "prompt": " ".join(prompt.split()), "negative_prompt": neg})
        return {"prompts": prompts}

    def review(self, brief, references, concept, shot, items, kind="image", things=None):
        return {"reviews": [{"candidate_id": i[0], "score": 0, "strengths": "", "issues": ""} for i in items],
                "pick_id": items[0][0] if items else "",
                "summary": "Automatic review needs the Claude director: install Claude Code, run claude in Terminal "
                           "and sign in with your Claude plan."}

    def video_prompts(self, brief, references, concept, shot, models, still, clip_seconds=3.0, takes=None):
        """A complete motion prompt per take: the main action under way from the first moment and carried
        through, a camera move that follows it, and a different movement for each take of a model."""
        ad = is_advert(brief)
        subj = (brief.get("product") or "the product") if ad else (_subject(brief) or "the subject")
        # "Opening image: the fox steps out" -> "The fox steps out" (the offline beats start with a label).
        action = _clean((shot or {}).get("description"))
        head, sep, tail = action.partition(": ")
        if sep and tail and len(head.split()) <= 4:
            action = tail[:1].upper() + tail[1:]
        action = action or subj
        look = "high-end commercial look" if ad else f"cinematic {kind_label(brief)} look"
        c = concept or {}
        mood = _clean(c.get("mood"))
        if mood:
            look = f"{mood} mood, {look}"
        # From the approved theme, on shots after the first.
        light = _clean(c.get("lighting"))
        style = _clean(c.get("camera_style"))
        rec = _recurring_text(c.get("recurring"))
        still_scene = motion.wants_still(brief, shot, references)
        moves = OFFLINE_STILL_MOVES if still_scene else (OFFLINE_PRODUCT_MOVES if ad else OFFLINE_MOVES)
        secs = f"{clip_seconds:g}"
        prompts = []
        for m in models:
            n = max(1, int((takes or {}).get(m["id"], 1)))
            for t in range(n):
                mv = moves[t % len(moves)]
                if m.get("prompt_style") == "none":
                    prompts.append({"model_id": m["id"], "take": t, "summary": SVD_SUMMARIES[mv["svd"]],
                                    "prompt": "", "negative_prompt": "",
                                    "motion_intensity": "low" if still_scene else mv["svd"]})
                    continue
                s = subj[:1].upper() + subj[1:]
                first, _, rest = subj.partition(" ")
                mid = (first.lower() + " " + rest) if first in ("A", "An", "The") and rest else subj
                lead = "" if action.rstrip(".").lower() == subj.lower() else action.rstrip(".") + ". "
                text = mv["text"].format(s=s, subj=mid, lead=lead, secs=secs)
                ltx25 = m.get("prompt_style") == "ltx25"   # LTX25_GUIDE: one action, what stays, natural pace
                prompts.append({"model_id": m["id"], "take": t, "summary": mv["summary"], "prompt": (
                    ("Use the provided start image as the first frame. " if ltx25 else "")
                    + text
                    + (f" {light.rstrip('.')}." if light else "")
                    + (f" Camera style: {style.rstrip('.')}." if style else "")
                    + (f" Keep {rec.rstrip('.')} unchanged." if rec else "")
                    + (" One continuous shot with no cuts; the look, colours, setting and light of the start "
                       "image stay the same." if ltx25 else "")
                    + f" {look[:1].upper() + look[1:]}, natural {'pace' if ltx25 else 'speed'}."),
                    "negative_prompt": "" if still_scene else OFFLINE_VIDEO_NEGATIVE,
                    "motion_intensity": "low" if still_scene else "high" if t % 2 else "medium"})
        return {"prompts": prompts}

    def refine(self, brief, model, kind, prompt, negative, feedback, image=None, concept=None):
        joiner = ", " if model.get("prompt_style") == "sdxl" else ". "
        return {"prompt": f"{prompt}{joiner}{feedback.strip()}", "negative_prompt": negative or "",
                "note": "Appended your feedback to the prompt (offline director)."}

    def ad_copy(self, brief, references, concept):
        brand = brief.get("brand") or {}
        if not is_advert(brief):
            c = concept or {}
            subj = _subject(brief) or "this video"
            title = (c.get("title") or subj)[:60]
            tags = ["".join(w.capitalize() for w in subj.split()[-3:] if w.isalnum())[:30],
                    video_kind(brief).replace("_", "")]
            return {"headline": title, "tagline": c.get("logline") or subj, "cta": "",
                    "caption": c.get("logline") or f"{a_kind(brief).capitalize()} about {subj}.",
                    "hashtags": [t for t in tags if t] + ["video"],
                    "voiceover": "" if video_kind(brief) == "music_video" else (c.get("logline") or subj),
                    "end_card_color": next((x for x in c.get("palette") or [] if str(x).startswith("#")), "#111111")}
        p = brief.get("product") or "it"
        return {"headline": (brief.get("message") or f"Meet {p}")[:60],
                "tagline": brand.get("tagline") or f"{p}. Made for you.",
                "cta": brand.get("cta") or "Shop now",
                "caption": f"{brief.get('message') or 'Something new is here.'} Discover {p} today.",
                "hashtags": ["".join((brand.get("name") or p).split()), "new", "ad"],
                "voiceover": f"{brief.get('message') or 'Something new is here.'} {p}. "
                             f"{brand.get('tagline') or ''} {brand.get('cta') or 'Shop now'}.".strip(),
                "end_card_color": next((c for c in brand.get("colors") or [] if str(c).startswith("#")), "#111111")}

    def theme(self, brief, references, concept, hero, images, clips, shots, clip_seconds, image_models,
              video_models, current=None, change=None, preferred=None):
        return offline_theme(self, brief, concept, hero, shots, image_models, video_models, current, change,
                             preferred)


# Lighting and camera style per kind of video for the offline theme.
KIND_LIGHT = {
    "advert": ("soft directional key light with a gentle rim, clean highlights on the product",
               "steady, precise moves: slow push-ins, macro slides and orbits around the hero"),
    "short_film": ("motivated natural light from windows and practical lamps, soft shadows",
                   "observational and close: slow push-ins, gentle handheld, rack focus on faces"),
    "music_video": ("bold coloured light, strong contrast and moving light sources",
                    "dynamic moves that cut on the beat: orbits, fast push-ins, lateral glides"),
    "explainer": ("bright, even, shadow-free light that keeps every detail clear",
                  "calm, centred framing; slow, steady push-ins on the thing being explained"),
    "documentary": ("available natural light, real textures, nothing staged",
                    "handheld observational camera, patient framing, slow pans"),
    "social": ("crisp, bright light with punchy highlights",
               "close, quick and varied: snap push-ins, surprising angles"),
    "other": ("soft natural light with considered contrast",
              "smooth, purposeful camera moves at a calm pace"),
}


def _theme_pick(models: list[dict], preferred: list[str]) -> str | None:
    ids = [m["id"] for m in models]
    return next((i for i in preferred if i in ids), ids[0] if ids else None)


def offline_theme(director, brief, concept, hero, shots, image_models, video_models, current=None,
                  change=None, preferred=None):
    """The theme from templates (free, no API): the look in force, lighting and camera for the kind of
    video, the subject as the recurring element, the models the approved work came from, and a shot
    list of the requested length that starts with the hero shot. A change in words is added to the
    visual style; the rest of the current theme is kept."""
    b = brief or {}
    kind = "advert" if is_advert(b) else video_kind(b)
    pref = preferred or {}
    look = fill_look(concept, b, concept)
    if current:
        light, cam = current.get("lighting") or "", current.get("camera_style") or ""
        recurring = list(current.get("recurring") or [])
        plan = [dict(x) for x in current.get("shots") or []]
    else:
        light, cam = KIND_LIGHT.get(kind, KIND_LIGHT["other"])
        subj = (b.get("product") if kind == "advert" else None) or _subject(b) or "the subject"
        recurring = [{"name": subj[:80], "description": f"{subj}, looking the same in every shot as in the "
                                                        f"approved images ({look['setting']})."}]
        plan = []
    if len(plan) != shots:
        made = director.concepts(b, [], [], count=1, shots=shots)["concepts"][0]["shots"]
        plan = (plan + made[len(plan):])[:shots]
    if plan and hero and not current:
        plan[0] = {"description": _clean(hero.get("description")) or plan[0]["description"],
                   "camera": _clean(hero.get("camera")) or plan[0]["camera"]}
    note = "Kept the look of the approved images and clips (offline director)."
    prev = (current or {}).get("offline_change") or {}
    offline_change = prev or None
    if change:
        if prev.get("style") and look["visual_style"] == prev["style"]:
            # The visual style is still what the last revision made it: take that wording out again, so
            # a new change replaces the earlier one instead of piling onto the visual style.
            look["visual_style"] = prev.get("base") or look["visual_style"]
        base = look["visual_style"].rstrip(", ")
        look["visual_style"] = f"{base}, {_clean(change)}"
        offline_change = {"base": base, "text": _clean(change), "style": look["visual_style"]}
        note = "Added your change to the visual style (offline director); it replaces any earlier change."
    return {**look, "offline_change": offline_change, "lighting": light, "camera_style": cam, "recurring": recurring,
            "image_model": (current or {}).get("image_model") if (current or {}).get("image_model") in
            [m["id"] for m in image_models] else _theme_pick(image_models, pref.get("image", [])),
            "video_model": (current or {}).get("video_model") if (current or {}).get("video_model") in
            [m["id"] for m in video_models] else _theme_pick(video_models, pref.get("video", [])),
            "shots": plan, "note": note}


CLI_PROVIDERS = ("claude_cli", "codex_cli")   # the directors on the person's own plan (no API key)


def cli_director_for(provider: str, settings: dict) -> BaseDirector:
    """The Claude CLI or the Codex CLI director, with that provider's own model and effort."""
    from . import cli_director as cli      # cli_director imports this module
    timeout = settings.get("director_cli_timeout_seconds") or cli.DEFAULT_TIMEOUT
    if provider == "codex_cli":
        from .codex_director import CodexCliDirector
        return CodexCliDirector(settings.get("director_codex_model") or "", settings.get("director_codex_effort") or "",
                                settings.get("codex_cli_path") or "", timeout)
    return cli.ClaudeCliDirector(settings.get("director_cli_model") or cli.DEFAULT_CLI_MODEL,
                                 settings.get("director_effort") or "high", settings.get("claude_cli_path") or "",
                                 timeout)


def auto_choice(settings: dict, wait: bool = False) -> str:
    """What "auto" picks now: the Claude CLI when it is installed and signed in with a Claude plan,
    else the Codex CLI when it is signed in with ChatGPT, else the offline templates."""
    from . import cli_director as cli
    from .codex_director import codex_status
    if cli.cli_status(settings.get("claude_cli_path") or "", wait=wait)["ready"]:
        return "claude_cli"
    if codex_status(settings.get("codex_cli_path") or "", wait=wait)["ready"]:
        return "codex_cli"
    return "offline"


def make_director(settings: dict, wait: bool = False, pinned: str | None = None) -> BaseDirector:
    """Pick the director from settings (``director_provider``):

    * ``claude_cli``: the installed Claude CLI on the person's Claude plan (no API key). If it isn't
      installed or signed in, each call fails with a plain message; it never switches to the templates.
    * ``codex_cli``: ChatGPT through the installed Codex CLI, signed in with the person's ChatGPT
      account (no API key). The same: it fails plainly, never switching.
    * ``claude``: the Anthropic API with the key in Settings (or ANTHROPIC_API_KEY). Only when chosen.
    * ``offline``: the free templates.
    * ``auto`` (the default): the Claude CLI when it is installed and signed in with a Claude plan,
      else the Codex CLI when it is signed in with ChatGPT, else the offline templates. Never an API
      key: that is used only when chosen.

    ``pinned``: the CLI director a video already uses (``project["director_provider"]``). With "auto"
    it is kept, so a video never switches from Claude to ChatGPT (or back) part way unless the
    person chooses it: if that CLI stops working, its calls fail plainly instead.

    ``wait``: for a real call, wait for a status check of the CLI that is running right now (see
    ``cli_director.cli_status``) instead of taking "still checking" as "not ready".
    """
    provider = settings.get("director_provider", "auto")
    if provider == "claude":
        return ClaudeDirector(settings.get("director_model") or DEFAULT_MODEL,
                              settings.get("director_effort") or "high", settings.get("anthropic_api_key") or None)
    if provider == "auto" and pinned in CLI_PROVIDERS:
        provider = pinned
    if provider == "auto":
        provider = auto_choice(settings, wait)
    if provider in CLI_PROVIDERS:
        return cli_director_for(provider, settings)
    return OfflineDirector()


def normalise_prompts(result: dict, models: list[dict]) -> dict[str, dict[str, Any]]:
    """Map director output to {model_id: {prompt, negative_prompt, motion_intensity?}}, filling gaps."""
    by_id = {p.get("model_id"): p for p in (result or {}).get("prompts", []) if isinstance(p, dict)}
    out = {}
    fallback = next((p for p in by_id.values() if p.get("prompt")), {"prompt": "", "negative_prompt": ""})
    for m in models:
        p = by_id.get(m["id"]) or fallback
        out[m["id"]] = {k: v for k, v in p.items() if k != "model_id"}
    return out


INTENSITIES = ("low", "medium", "high")


def _same_words(a: str, b: str) -> bool:
    norm = lambda t: " ".join(str(t or "").lower().split()).strip(" .")  # noqa: E731
    return bool(norm(a)) and norm(a) == norm(b)


def normalise_video_prompts(result: dict, models: list[dict], takes: dict | None = None, still: bool = False,
                            fallback: dict | None = None) -> dict[str, list[dict[str, Any]]]:
    """Map the director's motion prompts to ``{model_id: [take 0, take 1, ...]}``, each take
    ``{prompt, negative_prompt, motion_intensity, summary}``.

    Every take is a complete prompt of its own: a take that is missing, empty or word for word the same
    as an earlier take of that model is filled from ``fallback`` (the offline director's answer for the
    same takes) when given. Negative prompts lose any words that ban movement (``motion.clean_negative``)
    unless the person asked for a still scene. Stable Video Diffusion takes get different intensities."""
    items = [p for p in (result or {}).get("prompts", []) if isinstance(p, dict)]
    spare = normalise_video_prompts(fallback, models, takes, still) if fallback else {}
    first_any = next((p for p in items if p.get("prompt")), None)
    out: dict[str, list[dict]] = {}
    for m in models:
        n = max(1, int((takes or {}).get(m["id"], 1)))
        textless = m.get("prompt_style") == "none"
        mine = [p for p in items if p.get("model_id") == m["id"]]
        by_take: dict[int, dict] = {}
        loose = []
        for p in mine:
            t = p.get("take")
            if isinstance(t, int) and not isinstance(t, bool) and 0 <= t < n and t not in by_take:
                by_take[t] = p
            else:
                loose.append(p)
        for t in range(n):              # answers without a usable take number fill the gaps in order
            if t not in by_take and loose:
                by_take[t] = loose.pop(0)
        chosen: list[dict] = []
        for t in range(n):
            p = by_take.get(t)
            usable = p is not None and (textless or p.get("prompt"))
            if usable and not textless and any(_same_words(p.get("prompt"), c["prompt"]) for c in chosen):
                usable = False          # the same prompt again is not a different take
            if not usable:
                p = (spare.get(m["id"]) or [None] * n)[t] if spare else None
                if p is None:
                    p = (chosen[0] if chosen else None) or (first_any if t == 0 else None) or \
                        {"prompt": "", "negative_prompt": ""}
            intensity = p.get("motion_intensity") if p.get("motion_intensity") in INTENSITIES else "medium"
            chosen.append({"prompt": str(p.get("prompt") or "") if not textless else "",
                           "negative_prompt": motion.clean_negative(str(p.get("negative_prompt") or ""), still)
                           if not textless else "",
                           "motion_intensity": intensity,
                           "summary": " ".join(str(p.get("summary") or "").split())[:60]})
        if textless and n > 1 and not still:
            # Different intensities for different takes, but not for a still scene: there every take stays
            # "low" (subtle parallax), which is what the person asked for.
            used: set = set()
            for c in chosen:
                if c["motion_intensity"] in used:
                    c["motion_intensity"] = next((x for x in ("medium", "high", "low") if x not in used),
                                                 c["motion_intensity"])
                    c["summary"] = SVD_SUMMARIES[c["motion_intensity"]]
                used.add(c["motion_intensity"])
        out[m["id"]] = chosen
    return out


def first_takes(prompts: dict[str, list[dict]]) -> dict[str, dict]:
    """``{model_id: take 0}``, the shape ``shot["video_prompts"]`` keeps."""
    return {mid: dict(v[0]) for mid, v in prompts.items() if v}
