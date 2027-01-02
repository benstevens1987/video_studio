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

from .projects import hero_shot   # the shot on screen, even after shots are moved (not shots[0])

# Words that name a person. Left out because they misfire on ideas without people: he/she/they/his/her
# (only as the one doing an action, see _DOER), "model" (a car model), "player" (a record player),
# "fingers" (fish fingers), and "face" or "baby" in "clock face" or "baby spinach".
_PEOPLE_WORDS = (
    r"person|people|persons|man|men|woman|women|girl|girls|boy|boys|child|children|kid|kids|toddler|"
    r"baby(?! (?:carrots?|spinach|corn|potatoe?s?|food|leaf|leaves|shampoo|oil|wipes|bottle|monitor|grand))|"
    r"babies|teen|teens|teenager|teenagers|chef|chefs|cook|cooks|barista|waiter|waitress|family|friends|couple|"
    r"customer|customers|athlete|athletes|runner|runners|dancer|dancers|worker|workers|student|students|someone|"
    r"somebody|everyone|(?<!clock )(?<!watch )(?<!rock )(?<!cliff )(?<!font )faces?|portrait|selfie|hand|hands|"
    r"mum|mom|dad|grandma|grandpa|(?:fashion|runway|catwalk|female|male) models?|singer|singers|"
    r"(?:football|basketball|tennis|rugby|cricket|golf|soccer|hockey|piano|guitar|chess) players?|"
    r"crowd|lady|ladies|guy|guys|gentleman|gentlemen|mother|father|son|daughter|grandmother|grandfather|"
    r"boyfriend|girlfriend|husband|wife|shopper|shoppers|diner|diners|tourist|tourists|traveller|traveler")
_PEOPLE = re.compile(rf"\b(?:{_PEOPLE_WORDS})\b", re.I)
# Actions that are nearly always someone's hands or mouth on something, on their own.
_ACTION = (
    r"eating|ate|biting|bit into|takes? a bite|taking a bite|chewing|munching|devouring|licking|drinking|drank|"
    r"sipping|gulping|slurping|holding|holds up|grabbing|gripping|carrying|pouring|hugging|chopping|stirring|"
    r"typing|play(?:s|ing)? (?:the )?(?:guitar|piano|violin|drums)|shake hands|shaking hands|high[- ]five|"
    r"brush(?:es|ing)? (?:her|his|their) (?:teeth|hair)|apply(?:ing)? make-?up")
# The same actions in short words that are also nouns or other senses ("energy drinks", "a bite-sized
# snack", "hold music", "the soup tastes great"): they count only right after a person word (_DOER).
_SHORT_ACTION = (r"eats?|bites?|chews?|munch(?:es)?|devours?|licks?|drinks?|sips?|gulps?|slurps?|holds?|grabs?|"
                 r"grips?|carr(?:y|ies)|pours?|hugs?|feeds?|feeding|cooks?|cooking|chops?|stirs?|tastes?|tasting")
# A person (or he, she, they...) then at most two words ("a man happily eats", "she slowly sips").
_DOER = rf"\b(?:{_PEOPLE_WORDS}|he|she|they|we)\b(?:\s+(?:who|that|is|are|was|were|\w+ly))?(?:\s+\w+)?\s+"
_TOUCH = re.compile(rf"\b(?:{_ACTION})\b|(?P<doer>{_DOER})(?:{_SHORT_ACTION})\b", re.I)
_ANIME = re.compile(r"\b(anime|manga|cartoon|cartoony|illustration|illustrated|illustrative|comic book|comic strip|"
                    r"comics|chibi|cel[- ]shaded|hand[- ]drawn|drawings? of|"
                    r"(?:pencil|ink|line|crayon|chalk|charcoal|cartoon) drawings?|storybook|kawaii|ghibli)\b", re.I)
_TEXT = re.compile(r"(\"[^\"]{2,}\"|“[^”]{2,}”|\b(sign|signs|says|saying|reads|logo|headline|title card|"
                   r"caption|lettering|poster with|label that)\b)", re.I)
_ANIMAL = re.compile(r"\b(dog|dogs|puppy|cat|cats|kitten|bird|birds|fox|animal|animals|horse|squirrel|bear|"
                     r"cow|cows|goat|sheep|rabbit|hamster|parrot|monkey|panda)\b", re.I)


def person_action(*texts) -> str | None:
    """``"eat"`` or ``"drink"`` when a person in the idea eats or drinks ("A person eating the juiciest
    burger", "someone drinking a bottle of beer"), else None ("The soup tastes great", "energy drinks")."""
    text = " ".join(str(t) for t in texts if t)
    m = _TOUCH.search(text)
    while m:
        w = m.group(0).lower()
        if re.search(r"\b(eat|ate|bit|bite|chew|munch|devour|lick)", w):
            kind = "eat"
        elif re.search(r"\b(drink|drank|sip|gulp|slurp)", w):
            kind = "drink"
        else:
            kind = None
        # Said of a person (or he, she...), or with a person in the idea, or nobody else who could.
        if kind and (m.group("doer") or _PEOPLE.search(text) or not _ANIMAL.search(text)):
            return kind
        m = _TOUCH.search(text, m.end())
    return None


LABELS = {"touch": "people eating, drinking or holding things", "people": "people",
          "anime": "anime or illustration", "text": "words in the picture"}


def needs(*texts) -> set[str]:
    """The needs of an idea from any of its texts (description, product, the shot's description)."""
    text = " ".join(str(t) for t in texts if t)
    out = set()
    if _TOUCH.search(text):
        out.add("touch")
        # Eating or holding is nearly always done by a person (a dog eating is still "touch").
        if _PEOPLE.search(text) or not _ANIMAL.search(text):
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
    shot = hero_shot(p or {}) or {}
    return [brief.get("description"), brief.get("product"), brief.get("style_notes"), shot.get("description")]


def label(found: set[str]) -> str:
    """The main need in plain words ("people eating, drinking or holding things"), or ""."""
    for k in ("touch", "anime", "people", "text"):
        if k in found:
            return LABELS[k]
    return ""
