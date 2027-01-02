"""What an idea asks of the image models, read from its words (no director call needed).

Ben's first picture of a person, "A person eating the juiciest burger you've ever seen", went wrong on
both SDXL models: the bite (a stiff flap of cheese from the lips to the bun), the missing patty and
juice, a half-hidden hand. So an idea with people, and above all people touching things (eating,
drinking, holding), puts the models that are best at that first (``people_skill`` in models.py), and
the older SDXL models aren't ticked for it once a better model is installed (``Studio.image_choices``).

``needs(text)`` returns a set of:

* ``people``  a person is in the picture
* ``touch``   someone eats, drinks, holds, bites, pours... something (hands and mouths meet objects)
* ``anime``   the idea asks for anime, manga, cartoon or illustration
* ``text``    words should appear in the picture
"""
from __future__ import annotations

import re

_PEOPLE = re.compile(
    r"\b(person|people|persons|man|men|woman|women|girl|girls|boy|boys|child|children|kid|kids|baby|toddler|"
    r"teen|teenager|chef|cook|barista|waiter|waitress|family|friends|couple|customer|athlete|runner|dancer|"
    r"worker|student|someone|somebody|he|she|they|his|her|face|faces|portrait|selfie|hands?|fingers?|"
    r"mum|mom|dad|grandma|grandpa|model|singer|player|crowd|lady|guy|gentleman)\b", re.I)
_TOUCH = re.compile(
    r"\b(eat|eats|eating|ate|bite|bites|biting|bit|chew|chewing|munch|munching|devour|devouring|taste|tastes|"
    r"tasting|lick|licks|licking|drink|drinks|drinking|drank|sip|sips|sipping|gulp|gulping|slurp|slurping|"
    r"hold|holds|holding|held|grab|grabs|grabbing|grip|gripping|carry|carries|carrying|pour|pours|pouring|"
    r"hug|hugs|hugging|feed|feeds|feeding|cook|cooks|cooking|chop|chopping|stir|stirring|type|types|typing|"
    r"play(?:s|ing)? (?:the )?(?:guitar|piano|violin|drums)|shake hands|shaking hands|high[- ]five|"
    r"brush(?:es|ing)? (?:her|his|their) (?:teeth|hair)|apply(?:ing)? make-?up)\b",
    re.I)
_ANIME = re.compile(r"\b(anime|manga|cartoon|cartoony|illustration|illustrated|illustrative|comic|comics|"
                    r"chibi|cel[- ]shaded|hand[- ]drawn|drawing|storybook|kawaii|ghibli)\b", re.I)
_TEXT = re.compile(r"(\"[^\"]{2,}\"|“[^”]{2,}”|\b(sign|signs|says|saying|reads|logo|headline|title card|"
                   r"caption|lettering|poster with|label that)\b)", re.I)

LABELS = {"touch": "people eating, drinking or holding things", "people": "people",
          "anime": "anime or illustration", "text": "words in the picture"}


def needs(*texts) -> set[str]:
    """The needs of an idea from any of its texts (description, product, the shot's description)."""
    text = " ".join(str(t) for t in texts if t)
    out = set()
    if _TOUCH.search(text):
        out.add("touch")
        # Eating or holding is nearly always done by a person (a dog eating is still "touch").
        if _PEOPLE.search(text) or not re.search(r"\b(dog|cat|bird|fox|animal|horse|squirrel|bear)\b", text, re.I):
            out.add("people")
    if _PEOPLE.search(text):
        out.add("people")
    if _ANIME.search(text):
        out.add("anime")
    if _TEXT.search(text):
        out.add("text")
    return out


def idea_texts(p: dict) -> list[str]:
    """The words of a video that say what its first pictures show."""
    brief = (p or {}).get("brief") or {}
    shot = ((p or {}).get("shots") or [{}])[0] or {}
    return [brief.get("description"), brief.get("product"), brief.get("style_notes"), shot.get("description")]


def label(found: set[str]) -> str:
    """The main need in plain words ("people eating, drinking or holding things"), or ""."""
    for k in ("touch", "anime", "people", "text"):
        if k in found:
            return LABELS[k]
    return ""
