"""How much a clip really moves, and the words that keep motion prompts moving.

* ``measure(path)``: decodes a clip with ffmpeg at a tiny size in grey (standard library + ffmpeg, no
  new packages) and measures the movement between sampled frames, on a 0-255 scale: the mean
  absolute difference of each sampled frame from the first, and the largest of those. A real clip
  that barely left its start image (LTX-Video 2B with a "holds still" prompt) measured about 1.5 of
  255 from the first to the last frame; the same picture with a walking prompt measured about 48.
* ``compare(a, b)``: how different two clips are (the same sampled moments of both), to mark two
  takes that look alike.
* ``check(...)``: the label for a finished clip. It is only a label: nothing is redone by itself.
* ``wants_still(...)``: the person asked for a still scene, so a still clip is what they want.
* ``clean_negative(...)``: drops words from a negative prompt that ban movement.

The thresholds are plain numbers in ``THRESHOLDS`` (the settings ``still_clip_below`` and
``alike_clips_below`` change them without code).
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import media

# On a 0-255 scale (mean absolute difference of small grey frames). Easy to change: the settings
# ``still_clip_below`` and ``alike_clips_below`` override these.
THRESHOLDS = {
    "still_below": 4.0,    # a clip whose frames stay this close to its first frame "barely moves"
    "alike_below": 4.0,    # two takes whose frames are this close to each other "look alike"
}
SAMPLES = 8                # frames sampled across the clip, first and last included
SIZE = (96, 54)            # frames are decoded this small (the shape doesn't matter for a difference)


def _frames(path: Path, size=SIZE, timeout: float = 60) -> list[bytes] | None:
    """Every frame of the clip as raw grey bytes (``size``), or None without ffmpeg or on an error."""
    ff = media.which("ffmpeg")
    if not ff or not Path(path).exists():
        return None
    w, h = size
    try:
        r = subprocess.run([ff, "-v", "error", "-i", str(path), "-vf", f"scale={w}:{h},format=gray",
                            "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    n = w * h
    data = r.stdout
    if r.returncode != 0 or len(data) < n:
        return None
    return [data[i:i + n] for i in range(0, len(data) - n + 1, n)]


def sample(frames: list[bytes], count: int = SAMPLES) -> list[bytes]:
    """``count`` frames spread evenly across the clip, in order, first and last included."""
    if len(frames) <= count:
        return list(frames)
    return [frames[round(i * (len(frames) - 1) / (count - 1))] for i in range(count)]


def diff(a: bytes, b: bytes) -> float:
    """Mean absolute difference of two grey frames, 0-255."""
    n = min(len(a), len(b))
    if not n:
        return 0.0
    return sum(abs(x - y) for x, y in zip(a[:n], b[:n])) / n


def samples_of(path: Path) -> list[bytes] | None:
    frames = _frames(path)
    return sample(frames) if frames else None


def movement(samples: list[bytes]) -> dict:
    """``{"first_to_last", "max_from_first", "between_samples", "movement"}`` on a 0-255 scale.
    ``movement`` (the one the label uses) is the largest change from the first frame, so a move that
    comes back (a head turning and turning back) still counts."""
    if len(samples) < 2:
        return {"first_to_last": 0.0, "max_from_first": 0.0, "between_samples": 0.0, "movement": 0.0}
    first = samples[0]
    from_first = [diff(first, s) for s in samples[1:]]
    steps = [diff(a, b) for a, b in zip(samples, samples[1:])]
    out = {"first_to_last": from_first[-1], "max_from_first": max(from_first),
           "between_samples": sum(steps) / len(steps)}
    out["movement"] = out["max_from_first"]
    return {k: round(v, 2) for k, v in out.items()}


def measure(path: Path) -> dict | None:
    """The movement of the clip at ``path`` (see ``movement``), plus ``frames`` (how many were decoded).
    None when it can't be measured (no ffmpeg, an unreadable file)."""
    frames = _frames(path)
    if not frames:
        return None
    return {**movement(sample(frames)), "frames": len(frames)}


def compare(a: list[bytes], b: list[bytes]) -> float:
    """How different two clips are: the mean difference of the same sampled moments, start frame left
    out (takes from one image share it). 0-255."""
    pairs = list(zip(a[1:], b[1:])) or list(zip(a, b))
    if not pairs:
        return 0.0
    return round(sum(diff(x, y) for x, y in pairs) / len(pairs), 2)


def thresholds(settings=None) -> dict:
    t = dict(THRESHOLDS)
    if settings is not None:
        for key, name in (("still_below", "still_clip_below"), ("alike_below", "alike_clips_below")):
            try:
                v = settings.get(name)
                if v is not None:
                    t[key] = float(v)
            except (TypeError, ValueError):
                pass
    return t


def check(measured: dict | None, still_wanted: bool, limits: dict | None = None) -> dict | None:
    """The label for one finished clip. ``barely_moves`` is never set for a still scene the person
    asked for. Nothing is redone by itself: the screen shows the label and a button."""
    if not measured:
        return None
    limits = limits or THRESHOLDS
    barely = measured["movement"] < limits["still_below"]
    return {"movement": measured["movement"], "first_to_last": measured["first_to_last"],
            "still_below": limits["still_below"], "still_wanted": bool(still_wanted),
            "barely_moves": bool(barely and not still_wanted), "alike": []}


# -- still scenes ---------------------------------------------------------------------------------
_STILL = re.compile(
    r"\b(still (scene|shot|life|frame)s?|static (shot|scene|camera|frame)s?|"
    r"motionless|no (movement|motion)|without (any )?(movement|motion)|(stays?|stand(s|ing)?|hold(s|ing)?|"
    r"sit(s|ting)?|remain(s|ing)?) (completely |perfectly |very )?still|frozen (moment|in time|scene)|"
    r"freeze[- ]frames?|cinemagraphs?|locked[- ]off|tableaux?)\b", re.I)


# Movement that follows a still moment in the same sentence: "a fox standing still, then bolting away".
# Then the scene isn't a still scene (the stillness is only its start), so "Barely moves" still shows.
_MOVES_AFTER = re.compile(
    r"\b(then|before|until|till|suddenly|abruptly|when|as soon as|only to|(?:starts?|begins?|breaks?) (?:to|into)|"
    r"bolt(s|ing)?|run(s|ning)?|ran|dart(s|ing)?|dash(es|ing)?|leap(s|ing)?|jump(s|ing)?|spring(s|ing)?|"
    r"sprint(s|ing)?|rush(es|ing)?|flee(s|ing)?|burst(s|ing)?|explode(s|ing)?|take(s)? off|walk(s|ing)?|"
    r"turn(s|ing)?|spin(s|ning)?|fl(y|ies|ying)|charg(e|es|ing)|lunge(s|ing)?|pounce(s|ing)?)\b", re.I)
_SENTENCE_END = re.compile(r"[.!?;\n]")


def still_text(text: str) -> bool:
    """The words ask for a still scene: a still phrase that no movement follows in the same sentence."""
    text = text or ""
    for m in _STILL.finditer(text):
        rest = text[m.end():]
        end = _SENTENCE_END.search(rest)
        if not _MOVES_AFTER.search(rest[:end.start()] if end else rest):
            return True
    return False


def wants_still(brief: dict | None, shot: dict | None = None, references: list[dict] | None = None) -> bool:
    """The person asked for a still scene: in the description or style notes, in a shot description
    they wrote themselves (``description_by`` "person": their own concept, a shot they added or
    edited), or in a 'motion' reference note. Then a still clip is what they want. A shot description
    the director wrote never makes a scene still on its own: the person didn't ask for it."""
    b = brief or {}
    texts = [b.get("description"), b.get("style_notes")]
    if (shot or {}).get("description_by") == "person":
        texts += [(shot or {}).get("description")]
    texts += [r.get("notes") for r in (references or []) if (r.get("role") or "") == "motion"]
    return any(still_text(str(t)) for t in texts if t)


# -- negative prompts ----------------------------------------------------------------------------
# Terms in a negative prompt that ban movement itself (not an artefact of it): dropped, unless the
# person asked for a still scene. "motion smear", "motion artifacts", "jitter", "flicker" stay.
# "shaky" and "handheld" count only as the whole term ("shaky camera", "handheld footage"), so artefact
# terms such as "shaky hands" or "handheld device" stay.
_BANS_MOTION = re.compile(
    r"^(?:(?:too much|excessive|fast|rapid|quick|sudden|big|large|strong|heavy|dynamic|any|a lot of|lots of)\s+)?"
    r"(?:motion|movements?|moving|action)$|"
    r"camera (?:shake|shaking|movements?|motion|moves?)|"
    r"^(?:shaky|shaking)(?: camera| cam| footage| video| shot)?$|^handheld(?: camera| cam| footage| video| shot| look)?$|"
    r"(?:fast|rapid|quick|sudden|speedy) (?:camera|pan|pans|panning|zoom|zooms|cuts?)|"
    r"^(?:walking|running|moving subject|subject movement|body movement)$", re.I)


def clean_negative(negative: str, still: bool = False) -> str:
    """A negative prompt without terms that ban movement (``still``: leave it as it is)."""
    if still or not negative:
        return negative or ""
    parts = [p.strip() for p in re.split(r"[,;\n]", negative)]
    keep = [p for p in parts if p and not _BANS_MOTION.search(p.strip(" .").lower())]
    return ", ".join(keep)


# Words in a motion prompt that keep the subject still (used by tests and the offline director).
STILL_WORDS = re.compile(r"\b(stands?|standing|holds? still|holding still|stays? still|motionless|"
                         r"only breath(es|ing)|pauses?)\b", re.I)
