"""The advert end card as a picture, for an ffmpeg without the ``drawtext`` filter (task 06b).

Some ffmpeg builds (e.g. one without libfreetype) have no ``drawtext``, so the end card's headline
and call to action can't be written by ffmpeg. ``end_card_png`` draws the whole card instead: the
card's colour with the words in white, in a small built-in block font (5 x 7 squares per letter,
scaled up), as a PNG that ffmpeg shows for the end card's length. Standard library only.

The font has capital letters, digits and common punctuation: lower case is drawn in capitals,
accents are dropped (é → E) and curly quotes and dashes become straight ones. A line with any other
character (another script, an emoji) is left off rather than drawn with gaps, and the caller says so.
"""
from __future__ import annotations

import unicodedata

from .media import encode_png

GLYPHS = {
    "A": ".###. #...# #...# ##### #...# #...# #...#", "B": "####. #...# #...# ####. #...# #...# ####.",
    "C": ".###. #...# #.... #.... #.... #...# .###.", "D": "####. #...# #...# #...# #...# #...# ####.",
    "E": "##### #.... #.... ####. #.... #.... #####", "F": "##### #.... #.... ####. #.... #.... #....",
    "G": ".###. #...# #.... #.### #...# #...# .####", "H": "#...# #...# #...# ##### #...# #...# #...#",
    "I": ".###. ..#.. ..#.. ..#.. ..#.. ..#.. .###.", "J": "..### ...#. ...#. ...#. ...#. #..#. .##..",
    "K": "#...# #..#. #.#.. ##... #.#.. #..#. #...#", "L": "#.... #.... #.... #.... #.... #.... #####",
    "M": "#...# ##.## #.#.# #.#.# #...# #...# #...#", "N": "#...# #...# ##..# #.#.# #..## #...# #...#",
    "O": ".###. #...# #...# #...# #...# #...# .###.", "P": "####. #...# #...# ####. #.... #.... #....",
    "Q": ".###. #...# #...# #...# #.#.# #..#. .##.#", "R": "####. #...# #...# ####. #.#.. #..#. #...#",
    "S": ".#### #.... #.... .###. ....# ....# ####.", "T": "##### ..#.. ..#.. ..#.. ..#.. ..#.. ..#..",
    "U": "#...# #...# #...# #...# #...# #...# .###.", "V": "#...# #...# #...# #...# #...# .#.#. ..#..",
    "W": "#...# #...# #...# #.#.# #.#.# #.#.# .#.#.", "X": "#...# #...# .#.#. ..#.. .#.#. #...# #...#",
    "Y": "#...# #...# .#.#. ..#.. ..#.. ..#.. ..#..", "Z": "##### ....# ...#. ..#.. .#... #.... #####",
    "0": ".###. #...# #..## #.#.# ##..# #...# .###.", "1": "..#.. .##.. ..#.. ..#.. ..#.. ..#.. .###.",
    "2": ".###. #...# ....# ...#. ..#.. .#... #####", "3": "##### ...#. ..#.. ...#. ....# #...# .###.",
    "4": "...#. ..##. .#.#. #..#. ##### ...#. ...#.", "5": "##### #.... ####. ....# ....# #...# .###.",
    "6": "..##. .#... #.... ####. #...# #...# .###.", "7": "##### ....# ...#. ..#.. .#... .#... .#...",
    "8": ".###. #...# #...# .###. #...# #...# .###.", "9": ".###. #...# #...# .#### ....# ...#. .##..",
    " ": "..... ..... ..... ..... ..... ..... .....", ".": "..... ..... ..... ..... ..... .##.. .##..",
    ",": "..... ..... ..... ..... .##.. ..#.. .#...", "!": "..#.. ..#.. ..#.. ..#.. ..#.. ..... ..#..",
    "?": ".###. #...# ....# ...#. ..#.. ..... ..#..", "'": "..#.. ..#.. .#... ..... ..... ..... .....",
    '"': ".#.#. .#.#. ..... ..... ..... ..... .....", "-": "..... ..... ..... .###. ..... ..... .....",
    ":": "..... .##.. .##.. ..... .##.. .##.. .....", ";": "..... .##.. .##.. ..... .##.. ..#.. .#...",
    "&": ".##.. #..#. #.#.. .#... #.#.# #..#. .##.#", "+": "..... ..#.. ..#.. ##### ..#.. ..#.. .....",
    "/": "....# ....# ...#. ..#.. .#... #.... #....", "(": "...#. ..#.. .#... .#... .#... ..#.. ...#.",
    ")": ".#... ..#.. ...#. ...#. ...#. ..#.. .#...", "%": "##..# ##..# ...#. ..#.. .#... #..## #..##",
    "$": "..#.. .#### #.#.. .###. ..#.# ####. ..#..", "#": ".#.#. .#.#. ##### .#.#. ##### .#.#. .#.#.",
    "@": ".###. #...# #.### #.#.# #.### #.... .####", "*": "..... ..#.. #.#.# .###. #.#.# ..#.. .....",
    "=": "..... ..... ##### ..... ##### ..... .....", "_": "..... ..... ..... ..... ..... ..... #####",
    "£": "..##. .#..# .#... ###.. .#... .#... #####", "€": "..### .#... ####. .#... ####. .#... ..###",
}
SAME = {"‘": "'", "’": "'", "‚": ",", "“": '"', "”": '"', "„": '"', "–": "-", "—": "-", "‐": "-", "…": "...",
        "×": "X", "ß": "SS", "æ": "AE", "Æ": "AE", "ø": "O", "Ø": "O", "œ": "OE", "Œ": "OE", " ": " "}
COLS, ROWS = 5, 7


def drawable(text: str) -> str | None:
    """``text`` in the characters the font has (capitals, accents dropped), or None when some
    character can't be drawn."""
    out = []
    for ch in " ".join(str(text or "").split()):
        ch = SAME.get(ch, ch)
        if len(ch) == 1 and ch.upper() not in GLYPHS:
            ch = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
        ch = ch.upper()
        if not all(c in GLYPHS for c in ch):
            return None
        out.append(ch)
    return "".join(out)


def _wrap(text: str, per_line: int) -> list[str] | None:
    lines, cur = [], ""
    for word in text.split(" "):
        if len(word) > per_line:
            return None
        if not cur:
            cur = word
        elif len(cur) + 1 + len(word) <= per_line:
            cur += " " + word
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _layout(text: str, width: int, scale: int, max_lines: int,
            min_scale: int = 2) -> tuple[int, list[str], bool]:
    """The largest square size up to ``scale`` at which ``text`` fits ``width`` in ``max_lines`` lines:
    (size, lines, shortened). Too long even at the smallest size: shortened at a word, with "...".
    """
    for s in range(max(min_scale, scale), min_scale - 1, -1):
        per_line = max(1, int(width * 0.88) // ((COLS + 1) * s))
        lines = _wrap(text, per_line)
        if lines is not None and len(lines) <= max_lines:
            return s, lines, False
    s = min_scale
    per_line = max(4, int(width * 0.88) // ((COLS + 1) * s))
    lines, dropped = _shorten(text, per_line, max_lines)
    return s, lines, dropped


def _shorten(text: str, per_line: int, max_lines: int) -> tuple[list[str], bool]:
    """As many whole words as fit in ``max_lines`` lines of ``per_line`` letters, then "...":
    ``(lines, dropped)``. Only a single word longer than a whole line is cut inside the word (carried on
    to the next line). When every word fits after all, nothing is dropped and no "..." is added."""
    lines, cur = [], ""
    for word in text.split(" "):
        while len(word) > per_line:            # one word wider than a line: cut, then go on
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(word[:per_line])
            word = word[per_line:]
        if not word:
            continue
        if not cur:
            cur = word
        elif len(cur) + 1 + len(word) <= per_line:
            cur += " " + word
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    if len(lines) <= max_lines:
        return lines, False                    # all there, only a long word wrapped: no dots
    kept = lines[:max_lines]
    last = kept[-1]
    while len(last) + 3 > per_line and " " in last:
        last = last.rsplit(" ", 1)[0]          # drop whole words to make room for the dots
    if len(last) + 3 > per_line:
        last = last[:per_line - 3]
    kept[-1] = last.rstrip(" .,;:-") + "..."
    return kept, True


def _hex(color: str) -> bytes:
    c = str(color or "#111111").lstrip("#")
    try:
        if len(c) == 3:
            c = "".join(x * 2 for x in c)
        return bytes(int(c[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, IndexError):
        return b"\x11\x11\x11"


def end_card_png(width: int, height: int, color: str, headline: str | None, cta: str | None) -> tuple[bytes, dict]:
    """The end card as a PNG and what was drawn:
    ``{"headline": drawn?, "cta": drawn?, "left_off": [...], "shortened": [...]}``.
    ``left_off``: "headline" / "cta" that had characters the font can't draw (so weren't drawn).
    ``shortened``: the ones too long for the card even at the smallest size (cut at a word, with "...")."""
    bg, fg = _hex(color), b"\xff\xff\xff"
    buf = bytearray(bg * (width * height))
    blocks, info = [], {"headline": False, "cta": False, "left_off": [], "shortened": []}
    base = max(2, round(max(24, height // 14) * 0.72 / ROWS))
    for key, text, scale, max_lines in (("headline", headline, base, 3), ("cta", cta, max(2, round(base * 0.6)), 2)):
        if not text or not str(text).strip():
            continue
        t = drawable(text)
        if t is None or not t.strip():
            info["left_off"].append(key)
            continue
        s, lines, short = _layout(t, width, scale, max_lines)
        if short:
            info["shortened"].append(key)
        blocks.append((s, lines))
        info[key] = True
    gap_lines = lambda s: 3 * s                      # noqa: E731  between lines of one block
    total = sum(len(ls) * ROWS * s + (len(ls) - 1) * gap_lines(s) for s, ls in blocks) + \
        (5 * blocks[0][0] if len(blocks) > 1 else 0)
    y = max(0, (height - total) // 2)
    for bi, (s, lines) in enumerate(blocks):
        for line in lines:
            x = max(0, (width - (len(line) * (COLS + 1) - 1) * s) // 2)
            for ch in line:
                rows = GLYPHS[ch].split(" ")
                for r, row in enumerate(rows):
                    for c, on in enumerate(row):
                        if on != "#":
                            continue
                        x0, y0 = x + c * s, y + r * s
                        if x0 + s > width or y0 + s > height:
                            continue
                        for yy in range(y0, y0 + s):
                            off = (yy * width + x0) * 3
                            buf[off:off + 3 * s] = fg * s
                x += (COLS + 1) * s
            y += ROWS * s + gap_lines(s)
        y += (5 * blocks[0][0] - gap_lines(s)) if bi == 0 else 0
    row_len = width * 3
    png = encode_png(width, height, (buf[i * row_len:(i + 1) * row_len] for i in range(height)))
    return png, info
