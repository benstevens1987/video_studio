"""Quick and heavy models: the one place that says which is which and what that means.

The same idea serves images and video (task 06c describes it for images; this module is where both
read it from):

* **quick** models make the first round by themselves: the images of a new video, the example clips.
  On Ben's M1 Max these are minutes per job (LTX-Video 2B: about 6.5 min for a 3 s clip).
* **heavy** models are much slower (LTX 2.5 22B: 25 to 80 minutes for a 5 s clip at 1024x576) or
  need most of the Mac's memory. They are **never started by themselves**: not in a default round,
  not in a round that names no models, not as the theme's video model unless the person sets it.
  They run only when the person chooses them for a round (``models`` names them) or presses
  "Try the stronger model", and the expected time is shown before (``clip_plan``).

A video model is heavy when its entry says ``"tier": "heavy"`` (``studio/models.py``, or
``data/models.json`` for one added without code). Everything else is quick.

An **image** model is quick or heavy by its time per picture on this Mac (task 06c): the average the
studio measured with the model already loaded (``Settings.record_time``; a first, cold picture that also
loaded the model from disk is kept apart and never counts) once there is one, else the model's
``est_seconds``, against the setting ``heavy_image_seconds`` (3 minutes). So a model that turns out faster on the Mac than guessed
becomes quick by itself, and one that turns out slower becomes heavy. ``image_tier`` decides it;
``Studio.model_tier`` feeds it the time.
"""
from __future__ import annotations

QUICK = "quick"
HEAVY = "heavy"
TIERS = (QUICK, HEAVY)

# Plain words for the screens and the API.
LABELS = {QUICK: "Quick", HEAVY: "Heavy: much slower, started only when you choose it"}


DEFAULT_HEAVY_IMAGE_SECONDS = 180.0


def tier(model: dict | None) -> str:
    """``"heavy"`` or ``"quick"`` for a model entry (unknown or missing: quick). For image models the
    studio uses ``image_tier`` with the measured time; this is the entry's own word (``tier``)."""
    return HEAVY if (model or {}).get("tier") == HEAVY else QUICK


def image_tier(seconds: float | None, limit_seconds: float | None = None) -> str:
    """An image model is heavy when one picture takes longer than ``limit_seconds`` on this Mac."""
    limit = float(limit_seconds or DEFAULT_HEAVY_IMAGE_SECONDS)
    return HEAVY if float(seconds or 0) > limit else QUICK


def is_heavy(model: dict | None) -> bool:
    return tier(model) == HEAVY


def split(models: list[dict]) -> tuple[list[dict], list[dict]]:
    """``(quick, heavy)``, each in the order given."""
    return [m for m in models if not is_heavy(m)], [m for m in models if is_heavy(m)]


def quick_first(models: list[dict]) -> list[dict]:
    """The same models with the quick ones first (order otherwise kept)."""
    q, h = split(models)
    return q + h


def automatic(models: list[dict]) -> list[dict]:
    """The models a round may use when the person didn't name any: the quick ones only."""
    return split(models)[0]
