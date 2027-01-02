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

A model is heavy when its entry says ``"tier": "heavy"`` (``studio/models.py``, or
``data/models.json`` for one added without code). Everything else is quick.
"""
from __future__ import annotations

QUICK = "quick"
HEAVY = "heavy"
TIERS = (QUICK, HEAVY)

# Plain words for the screens and the API.
LABELS = {QUICK: "Quick", HEAVY: "Heavy: much slower, started only when you choose it"}


def tier(model: dict | None) -> str:
    """``"heavy"`` or ``"quick"`` for a model entry (unknown or missing: quick)."""
    return HEAVY if (model or {}).get("tier") == HEAVY else QUICK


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
