"""The creative director: a frontier model that plans, writes prompts and reviews.

Pixels are cheap (local ComfyUI), words are paid for (API), so the director
is only used for small, high-leverage calls:

* ``concepts``      brief (+ reference images) -> 3 creative directions with shot lists
                    (enough shots to fill the requested length at the clip length)
* ``image_prompts`` one tailored prompt per image model (SDXL tags vs FLUX prose...)
* ``review``        looks at the candidates and ranks them (vision)
* ``video_prompts`` motion/camera prompts per video model, written against the chosen still
* ``refine``        rewrites one prompt from the user's feedback ("warmer, less busy")
* ``ad_copy``       headline, tagline, CTA, caption, hashtags, voiceover (adverts; for other
                    videos the same fields hold a title card, caption and narration)

The brief says what kind of video it is (``video_type``: advert, short film, music
video, explainer...). Prompts are worded for that kind; product, brand, audience and
call to action only matter for adverts.

``ClaudeDirector`` uses the Anthropic SDK (``pip install anthropic``) with
structured JSON outputs. ``OfflineDirector`` is a free, template-based
fallback so the studio also works with no API key.
"""
from __future__ import annotations

import base64
import json
from typing import Any

from .projects import is_advert, video_type_of

PRICING = {  # USD per million tokens (input, output)
    "claude-opus-5": (5.0, 25.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-fable-5-1": (10.0, 50.0),
}
DEFAULT_MODEL = "claude-opus-5"

STYLE_GUIDES = {
    "sdxl": ("SDXL checkpoint. Write comma-separated descriptive phrases, most important first: subject, "
             "setting, composition, lens/camera, lighting, colour palette, mood, then quality terms such as "
             "'cinematic film still, sharp focus, high detail' (or 'professional advertising photography' for adverts). 35-70 words. Cannot render "
             "legible text, so never ask for words or logos in the image. Negative prompt IS used: list what "
             "to avoid (e.g. 'text, watermark, logo, blurry, deformed hands, extra fingers, oversaturated')."),
    "natural": ("FLUX model. Write one flowing natural-language paragraph, 50-100 words, like briefing a "
                "photographer: subject, setting, composition, camera/lens, lighting, palette, mood. It can "
                "render short text: put any exact on-image words in double quotes, otherwise say 'no text'. "
                "Negative prompt is ignored: return an empty string."),
}
VIDEO_GUIDE = ("Image-to-video model. The start frame is fixed (the chosen still), so do NOT re-describe "
               "everything: briefly name the subject, then describe in present tense ONE clear motion for "
               "a short shot (length given below): subject action, camera move (slow push-in, orbit, dolly, rack focus...), "
               "and any light/atmosphere change (steam, reflections, particles). Keep it physically plausible "
               "and consistent with the image. 40-80 words. Negative prompt: artefacts to avoid (morphing, "
               "jitter, warped text, extra limbs, flicker).")
SVD_GUIDE = ("Stable Video Diffusion ignores text. Return an empty prompt and empty negative; instead pick "
             "motion_intensity: 'low' (subtle parallax, calm or premium shots), 'medium', or 'high'.")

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
    pass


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


def _concept_text(concept: dict | None, shot: dict | None) -> str:
    parts = []
    if concept:
        parts.append(f"Chosen concept: {concept.get('title')}: {concept.get('logline')}\n"
                     f"Visual style: {concept.get('visual_style')}\nPalette: {', '.join(concept.get('palette') or [])}\n"
                     f"Mood: {concept.get('mood')}\nSetting: {concept.get('setting')}")
    if shot:
        parts.append(f"This shot: {shot.get('description')}\nCamera: {shot.get('camera') or '-'}")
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


def _review_schema(ids: list[str]) -> dict:
    return _obj({
        "reviews": {"type": "array", "items": _obj({
            "candidate_id": {"type": "string", "enum": ids}, "score": {"type": "integer"},
            "strengths": STR, "issues": STR})},
        "pick_id": {"type": "string", "enum": ids}, "summary": STR,
    })


REFINE_SCHEMA = _obj({"prompt": STR, "negative_prompt": STR, "note": STR})
COPY_SCHEMA = _obj({"headline": STR, "tagline": STR, "cta": STR, "caption": STR,
                    "hashtags": {"type": "array", "items": STR}, "voiceover": STR, "end_card_color": STR})


class BaseDirector:
    name = "base"

    def __init__(self):
        self.last_usage: dict = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}

    def info(self) -> dict:
        return {"provider": self.name}


class ClaudeDirector(BaseDirector):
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
        return {"provider": self.name, "model": self.model, "effort": self.effort}

    def _call(self, content: list, schema: dict, effort: str | None = None, max_tokens: int = 16000) -> dict:
        a = self._anthropic
        kwargs = dict(
            model=self.model,
            max_tokens=max_tokens,
            betas=["server-side-fallback-2026-07-01"],
            thinking={"type": "adaptive"},
            system=SYSTEM,
            messages=[{"role": "user", "content": content}],
        )
        # Refusal fallbacks route a declined request to another model server-side.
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
            raise DirectorError("The director is rate limited right now; try again in a minute.") from e
        except a.APIStatusError as e:
            raise DirectorError(f"Director API error ({e.status_code}): {getattr(e, 'message', e)}") from e
        except a.APIConnectionError as e:
            raise DirectorError("Couldn't reach the Anthropic API. Check your internet connection.") from e
        u = resp.usage
        inp = (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0) + \
            (getattr(u, "cache_creation_input_tokens", 0) or 0)
        price_in, price_out = PRICING.get(self.model, PRICING[DEFAULT_MODEL])
        self.last_usage = {"input_tokens": inp, "output_tokens": u.output_tokens or 0,
                           "cost_usd": round(inp / 1e6 * price_in + (u.output_tokens or 0) / 1e6 * price_out, 5)}
        if resp.stop_reason == "refusal":
            raise DirectorError("The director declined this request. Try rewording the brief.")
        if resp.stop_reason == "max_tokens":
            raise DirectorError("The director's answer was cut off; try again.")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            return json.loads(text)
        except ValueError as e:
            raise DirectorError("The director returned an unreadable answer; try again.") from e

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
        return self._call(content, CONCEPTS_SCHEMA)

    def image_prompts(self, brief, references, concept, shot, models, ref_images):
        guide = "\n".join(f"- {m['id']} ({m['name']}): {STYLE_GUIDES.get(m.get('prompt_style'), STYLE_GUIDES['natural'])}"
                          for m in models)
        content = self._images(ref_images) + [{"type": "text", "text": (
            f"Client brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n"
            f"Write one text-to-image prompt per model for this shot, each tailored to its model:\n{guide}\n\n"
            f"All prompts must depict the same shot and idea so the models can be compared fairly. "
            + (f"Leave natural negative space for ad copy where it suits the platform's aspect ratio "
               f"({brief.get('aspect_ratio', '16:9')})." if is_advert(brief) else
               f"Frame it for the {brief.get('aspect_ratio', '16:9')} aspect ratio as a still from "
               f"{a_kind(brief)}; keep characters, wardrobe and places consistent with the concept. "
               f"No text, logos or products unless the description asks for them."))}]
        return self._call(content, _prompts_schema([m["id"] for m in models]))

    def review(self, brief, references, concept, shot, items, kind="image"):
        blocks = []
        for cid, data, mtype, model_name in items:
            blocks += self._images([(f"Candidate {cid} (model: {model_name})", data, mtype)])
        what = "still images" if kind == "image" else "video clips (shown as a middle frame)"
        blocks.append({"type": "text", "text": (
            f"Brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n"
            f"Review these candidate {what} as a creative director choosing the best one for this shot of "
            f"the {_noun(brief)}. Score each 1-10 on brief fit, composition, realism/craft, "
            f"{'brand fit' if is_advert(brief) else 'fit with the concept and mood'} and how well it will animate. Name the "
            f"best one (pick_id) and give a one-paragraph summary. Be concrete and honest about flaws "
            f"(warped hands, garbled text, plastic skin"
            f"{', wrong product details' if is_advert(brief) else ', inconsistent characters'}).")})
        return self._call(blocks, _review_schema([i[0] for i in items]), effort="medium")

    def video_prompts(self, brief, references, concept, shot, models, still, clip_seconds=3.0):
        guide = "\n".join(f"- {m['id']} ({m['name']}): {SVD_GUIDE if m.get('prompt_style') == 'none' else VIDEO_GUIDE}"
                          for m in models)
        content = (self._images([("The chosen start frame:", still[0], still[1])]) if still else []) + [
            {"type": "text", "text": (
                f"Brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n"
                f"Write an image-to-video prompt per model to animate the start frame into a "
                f"~{clip_seconds:g} second shot of the {_noun(brief)}. Follow any 'motion' reference notes in the brief.\n{guide}\n"
                f"For models that use text, set motion_intensity to your best guess as well.")}]
        return self._call(content, _prompts_schema([m["id"] for m in models], with_motion=True))

    def refine(self, brief, model, kind, prompt, negative, feedback, image=None):
        guide = (SVD_GUIDE if model.get("prompt_style") == "none" else VIDEO_GUIDE) if kind == "video" else \
            STYLE_GUIDES.get(model.get("prompt_style"), STYLE_GUIDES["natural"])
        content = (self._images([("The current result:", image[0], image[1])]) if image else []) + [
            {"type": "text", "text": (
                f"Brief:\n{brief_text(brief)}\n\nModel: {model['name']}. {guide}\n\nCurrent prompt:\n"
                f"{prompt}\nCurrent negative prompt:\n{negative or '-'}\n\nThe person's feedback: {feedback}\n\n"
                f"Rewrite the prompt (and negative prompt) to address the feedback while keeping what works. "
                f"In 'note', say in one sentence what you changed.")}]
        return self._call(content, REFINE_SCHEMA, effort="medium")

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
        return self._call(content, COPY_SCHEMA, effort="medium")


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
        desc = (shot or {}).get("description") or brief.get("product") or _subject(brief) or "the subject"
        c = concept or {}
        look = "professional advertising photography" if ad else f"cinematic still from {a_kind(brief)}"
        palette = ", ".join(c.get("palette") or [])
        avoid = brief.get("avoid") or ""
        prompts = []
        for m in models:
            if m.get("prompt_style") == "sdxl":
                prompt = (f"{desc}, {c.get('setting', '')}, {c.get('visual_style', '')}, {palette} colour palette, "
                          f"{c.get('mood', '')} mood, {look}, "
                          + ("85mm lens, softbox lighting" if ad else "35mm lens, motivated natural lighting")
                          + ", sharp focus, high detail")
                neg = ", ".join(x for x in ["text, watermark, logo, blurry, lowres, deformed, extra fingers, "
                                            "oversaturated, cluttered background", avoid] if x)
            else:
                prompt = (f"A {look}: {desc}. The setting is {c.get('setting', 'a clean set' if ad else 'a fitting location')}, "
                          f"styled as {c.get('visual_style', 'premium commercial photography' if ad else 'cinematic film')} "
                          f"with a {palette or 'harmonious'} palette and a {c.get('mood', 'confident')} mood. "
                          + ("Shot on an 85mm lens with soft, directional light, crisp focus on the product, no text."
                             if ad else "Shot on a 35mm lens with motivated, atmospheric light, no text.")
                          + (f" Avoid {avoid}." if avoid else ""))
                neg = ""
            prompts.append({"model_id": m["id"], "prompt": " ".join(prompt.split()), "negative_prompt": neg})
        return {"prompts": prompts}

    def review(self, brief, references, concept, shot, items, kind="image"):
        return {"reviews": [{"candidate_id": i[0], "score": 0, "strengths": "", "issues": ""} for i in items],
                "pick_id": items[0][0] if items else "",
                "summary": "Automatic review needs the Claude director (add an Anthropic API key in Settings)."}

    def video_prompts(self, brief, references, concept, shot, models, still, clip_seconds=3.0):
        cam = (shot or {}).get("camera") or "slow push-in"
        ad = is_advert(brief)
        subj = (brief.get("product") or "the product") if ad else (_subject(brief) or "the subject")
        look = "high-end commercial look" if ad else f"cinematic {kind_label(brief)} look"
        prompts = []
        for m in models:
            if m.get("prompt_style") == "none":
                prompts.append({"model_id": m["id"], "prompt": "", "negative_prompt": "", "motion_intensity": "low"})
            else:
                prompts.append({"model_id": m["id"], "prompt": (
                    f"{subj} stays the focus of the frame. Over about {clip_seconds:g} seconds the camera "
                    f"performs a smooth {cam} while soft light glides across the surfaces and subtle atmosphere "
                    f"drifts through the scene. Cinematic, steady, {look}."),
                    "negative_prompt": "morphing, warping, jitter, flicker, distorted text, extra limbs, low quality",
                    "motion_intensity": "medium"})
        return {"prompts": prompts}

    def refine(self, brief, model, kind, prompt, negative, feedback, image=None):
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


def make_director(settings: dict) -> BaseDirector:
    """Pick the director from settings; falls back to offline if Claude isn't usable."""
    provider = settings.get("director_provider", "auto")
    if provider in ("claude", "auto"):
        key = settings.get("anthropic_api_key") or None
        try:
            import os
            if provider == "auto" and not (key or os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
                raise DirectorError("no key")
            return ClaudeDirector(settings.get("director_model") or DEFAULT_MODEL,
                                  settings.get("director_effort") or "high", key)
        except DirectorError:
            if provider == "claude":
                raise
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
