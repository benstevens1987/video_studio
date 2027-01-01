"""The creative director: a frontier model that plans, writes prompts and reviews.

Pixels are cheap (local ComfyUI), words are paid for (API), so the director
is only used for small, high-leverage calls:

* ``concepts``      brief (+ reference images) -> 3 creative directions with shot lists
* ``image_prompts`` one tailored prompt per image model (SDXL tags vs FLUX prose...)
* ``review``        looks at the candidates and ranks them (vision)
* ``video_prompts`` motion/camera prompts per video model, written against the chosen still
* ``refine``        rewrites one prompt from the user's feedback ("warmer, less busy")
* ``ad_copy``       headline, tagline, CTA, caption, hashtags, voiceover

``ClaudeDirector`` uses the Anthropic SDK (``pip install anthropic``) with
structured JSON outputs. ``OfflineDirector`` is a free, template-based
fallback so the studio also works with no API key.
"""
from __future__ import annotations

import base64
import json
from typing import Any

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
             "'professional advertising photography, sharp focus, high detail'. 35-70 words. Cannot render "
             "legible text, so never ask for words or logos in the image. Negative prompt IS used: list what "
             "to avoid (e.g. 'text, watermark, logo, blurry, deformed hands, extra fingers, oversaturated')."),
    "natural": ("FLUX model. Write one flowing natural-language paragraph, 50-100 words, like briefing a "
                "photographer: subject, setting, composition, camera/lens, lighting, palette, mood. It can "
                "render short text: put any exact on-image words in double quotes, otherwise say 'no text'. "
                "Negative prompt is ignored: return an empty string."),
}
VIDEO_GUIDE = ("Image-to-video model. The start frame is fixed (the chosen still), so do NOT re-describe "
               "everything: briefly name the subject, then describe in present tense ONE clear motion for "
               "a ~3 second shot: subject action, camera move (slow push-in, orbit, dolly, rack focus...), "
               "and any light/atmosphere change (steam, reflections, particles). Keep it physically plausible "
               "and consistent with the image. 40-80 words. Negative prompt: artefacts to avoid (morphing, "
               "jitter, warped text, extra limbs, flicker).")
SVD_GUIDE = ("Stable Video Diffusion ignores text. Return an empty prompt and empty negative; instead pick "
             "motion_intensity: 'low' (subtle parallax, premium products), 'medium', or 'high'.")

SYSTEM = (
    "You are the creative director of a small advertising studio. You turn a client's brief into "
    "professional, on-brand advertising imagery and short video. Generation runs on open-source models "
    "(SDXL, FLUX, LTX-Video, Wan, Stable Video Diffusion) in ComfyUI on a Mac, so you write prompts "
    "that play to each model's strengths and avoid its weaknesses. Think like a commercial director: "
    "a single clear idea, strong composition with room for copy, the product as hero, lighting that "
    "sells, and nothing off-brand. Respect anything the client says to avoid. Reference images show "
    "what the client wants; each is labelled with how to use it."
)


class DirectorError(RuntimeError):
    pass


def brief_text(brief: dict, references: list[dict] | None = None) -> str:
    b = brief or {}
    brand = b.get("brand") or {}
    lines = [
        f"Product / subject: {b.get('product') or '(not given)'}",
        f"Description: {b.get('description') or '-'}",
        f"Audience: {b.get('audience') or '-'}",
        f"Key message: {b.get('message') or '-'}",
        f"Tone: {b.get('tone') or '-'}",
        f"Visual style notes: {b.get('style_notes') or '-'}",
        f"Platform: {b.get('platform') or '-'} (aspect ratio {b.get('aspect_ratio') or '16:9'})",
        f"Avoid: {b.get('avoid') or '-'}",
        f"Brand: {brand.get('name') or '-'}; colours: {', '.join(brand.get('colors') or []) or '-'}; "
        f"tagline: {brand.get('tagline') or '-'}; call to action: {brand.get('cta') or '-'}",
    ]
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

    def concepts(self, brief, references, ref_images, count=3, shots=3):
        content = self._images(ref_images) + [{"type": "text", "text": (
            f"Client brief:\n{brief_text(brief, references)}\n\nPropose {count} distinct creative concepts for "
            f"this ad. Each needs a short title, a one-sentence logline, visual style, a 3-5 colour palette "
            f"(names or hex), mood, setting, why it works for this audience, and a shot list of {shots} shots "
            f"of about 3 seconds each (the first is the hero shot that everything revolves around). Shot "
            f"descriptions should be visual and specific; camera is the framing/move. Make the concepts "
            f"genuinely different from each other.")}]
        return self._call(content, CONCEPTS_SCHEMA)

    def image_prompts(self, brief, references, concept, shot, models, ref_images):
        guide = "\n".join(f"- {m['id']} ({m['name']}): {STYLE_GUIDES.get(m.get('prompt_style'), STYLE_GUIDES['natural'])}"
                          for m in models)
        content = self._images(ref_images) + [{"type": "text", "text": (
            f"Client brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n"
            f"Write one text-to-image prompt per model for this shot, each tailored to its model:\n{guide}\n\n"
            f"All prompts must depict the same shot and idea so the client can compare models fairly. "
            f"Leave natural negative space for ad copy where it suits the platform's aspect ratio "
            f"({brief.get('aspect_ratio', '16:9')}).")}]
        return self._call(content, _prompts_schema([m["id"] for m in models]))

    def review(self, brief, references, concept, shot, items, kind="image"):
        blocks = []
        for cid, data, mtype, model_name in items:
            blocks += self._images([(f"Candidate {cid} (model: {model_name})", data, mtype)])
        what = "still images" if kind == "image" else "video clips (shown as a middle frame)"
        blocks.append({"type": "text", "text": (
            f"Client brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n"
            f"Review these candidate {what} as a creative director choosing the hero for the ad. Score each "
            f"1-10 on brief fit, composition, realism/craft, brand fit and how well it will animate. Name the "
            f"best one (pick_id) and give a one-paragraph summary. Be concrete and honest about flaws "
            f"(warped hands, garbled text, plastic skin, wrong product details).")})
        return self._call(blocks, _review_schema([i[0] for i in items]), effort="medium")

    def video_prompts(self, brief, references, concept, shot, models, still):
        guide = "\n".join(f"- {m['id']} ({m['name']}): {SVD_GUIDE if m.get('prompt_style') == 'none' else VIDEO_GUIDE}"
                          for m in models)
        content = (self._images([("The chosen start frame:", still[0], still[1])]) if still else []) + [
            {"type": "text", "text": (
                f"Client brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, shot)}\n\n"
                f"Write an image-to-video prompt per model to animate the start frame into a ~3 second ad "
                f"shot. Follow any 'motion' reference notes in the brief.\n{guide}\n"
                f"For models that use text, set motion_intensity to your best guess as well.")}]
        return self._call(content, _prompts_schema([m["id"] for m in models], with_motion=True))

    def refine(self, brief, model, kind, prompt, negative, feedback, image=None):
        guide = (SVD_GUIDE if model.get("prompt_style") == "none" else VIDEO_GUIDE) if kind == "video" else \
            STYLE_GUIDES.get(model.get("prompt_style"), STYLE_GUIDES["natural"])
        content = (self._images([("The current result:", image[0], image[1])]) if image else []) + [
            {"type": "text", "text": (
                f"Client brief:\n{brief_text(brief)}\n\nModel: {model['name']}. {guide}\n\nCurrent prompt:\n"
                f"{prompt}\nCurrent negative prompt:\n{negative or '-'}\n\nThe client's feedback: {feedback}\n\n"
                f"Rewrite the prompt (and negative prompt) to address the feedback while keeping what works. "
                f"In 'note', say in one sentence what you changed.")}]
        return self._call(content, REFINE_SCHEMA, effort="medium")

    def ad_copy(self, brief, references, concept):
        content = [{"type": "text", "text": (
            f"Client brief:\n{brief_text(brief, references)}\n\n{_concept_text(concept, None)}\n\n"
            f"Write the ad copy: a headline (max 7 words), a tagline, a call to action (2-4 words), a social "
            f"caption (1-2 sentences), 5 hashtags without '#', a voiceover script that fits the ad's length "
            f"(about 2.5 words per second), and an end_card_color hex that suits the palette. Keep the "
            f"brand's own tagline/CTA if given.")}]
        return self._call(content, COPY_SCHEMA, effort="medium")


class OfflineDirector(BaseDirector):
    """Template-based director: no API, no cost, decent starting prompts."""
    name = "offline"

    def concepts(self, brief, references, ref_images, count=3, shots=3):
        p = brief.get("product") or "the product"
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
                        "shots": [{"description": d, "camera": c} for d, c in zip(descs[:shots], cams)]})
        return {"concepts": out}

    def image_prompts(self, brief, references, concept, shot, models, ref_images):
        desc = (shot or {}).get("description") or brief.get("product") or "product"
        c = concept or {}
        palette = ", ".join(c.get("palette") or [])
        avoid = brief.get("avoid") or ""
        prompts = []
        for m in models:
            if m.get("prompt_style") == "sdxl":
                prompt = (f"{desc}, {c.get('setting', '')}, {c.get('visual_style', '')}, {palette} colour palette, "
                          f"{c.get('mood', '')} mood, professional advertising photography, 85mm lens, softbox "
                          f"lighting, sharp focus, high detail")
                neg = ", ".join(x for x in ["text, watermark, logo, blurry, lowres, deformed, extra fingers, "
                                            "oversaturated, cluttered background", avoid] if x)
            else:
                prompt = (f"A professional advertising photograph: {desc}. The setting is {c.get('setting', 'a clean set')}, "
                          f"styled as {c.get('visual_style', 'premium commercial photography')} with a "
                          f"{palette or 'harmonious'} palette and a {c.get('mood', 'confident')} mood. Shot on an "
                          f"85mm lens with soft, directional light, crisp focus on the product, no text."
                          + (f" Avoid {avoid}." if avoid else ""))
                neg = ""
            prompts.append({"model_id": m["id"], "prompt": " ".join(prompt.split()), "negative_prompt": neg})
        return {"prompts": prompts}

    def review(self, brief, references, concept, shot, items, kind="image"):
        return {"reviews": [{"candidate_id": i[0], "score": 0, "strengths": "", "issues": ""} for i in items],
                "pick_id": items[0][0] if items else "",
                "summary": "Automatic review needs the Claude director (add an Anthropic API key in Settings)."}

    def video_prompts(self, brief, references, concept, shot, models, still):
        cam = (shot or {}).get("camera") or "slow push-in"
        subj = brief.get("product") or "the product"
        prompts = []
        for m in models:
            if m.get("prompt_style") == "none":
                prompts.append({"model_id": m["id"], "prompt": "", "negative_prompt": "", "motion_intensity": "low"})
            else:
                prompts.append({"model_id": m["id"], "prompt": (
                    f"{subj} stays the hero of the frame. The camera performs a smooth {cam} while soft light "
                    f"glides across the surfaces and subtle atmosphere drifts through the scene. Cinematic, "
                    f"steady, high-end commercial look."),
                    "negative_prompt": "morphing, warping, jitter, flicker, distorted text, extra limbs, low quality",
                    "motion_intensity": "medium"})
        return {"prompts": prompts}

    def refine(self, brief, model, kind, prompt, negative, feedback, image=None):
        joiner = ", " if model.get("prompt_style") == "sdxl" else ". "
        return {"prompt": f"{prompt}{joiner}{feedback.strip()}", "negative_prompt": negative or "",
                "note": "Appended your feedback to the prompt (offline director)."}

    def ad_copy(self, brief, references, concept):
        brand = brief.get("brand") or {}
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
