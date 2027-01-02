"""Small media helpers: placeholder images/clips for demo mode, image size
sniffing, macOS ``sips`` conversions and ffmpeg-based export.

Standard library only. ffmpeg (``brew install ffmpeg``) is optional: without it,
exports fall back to the raw chosen clips.
"""
from __future__ import annotations

import colorsys
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

from .projects import END_CARD_SECONDS


# -- encoders -------------------------------------------------------------

def encode_png(width: int, height: int, rgb_rows) -> bytes:
    """``rgb_rows`` yields ``bytes`` of length width*3 per row."""
    raw = b"".join(b"\x00" + bytes(row) for row in rgb_rows)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _lzw_uncompressed(indices: bytes) -> bytes:
    """GIF LZW stream that never grows the code table (clear code every 250 symbols)."""
    clear, eoi, bits, nbits = 256, 257, 0, 0
    out = bytearray()

    def emit(code):
        nonlocal bits, nbits
        bits |= code << nbits
        nbits += 9
        while nbits >= 8:
            out.append(bits & 0xFF)
            bits >>= 8
            nbits -= 8

    for i, px in enumerate(indices):
        if i % 250 == 0:
            emit(clear)
        emit(px)
    emit(eoi)
    if nbits:
        out.append(bits & 0xFF)
    return bytes(out)


def encode_gif(width: int, height: int, palette: list[tuple[int, int, int]], frames: list[bytes],
               delay_cs: int = 8) -> bytes:
    pal = b"".join(bytes(c) for c in palette[:256]).ljust(768, b"\x00")
    data = bytearray(b"GIF89a" + struct.pack("<HHBBB", width, height, 0xF7, 0, 0) + pal)
    data += b"\x21\xFF\x0BNETSCAPE2.0\x03\x01\x00\x00\x00"  # loop forever
    for frame in frames:
        data += b"\x21\xF9\x04\x00" + struct.pack("<H", delay_cs) + b"\x00\x00"
        data += b"\x2C" + struct.pack("<HHHHB", 0, 0, width, height, 0) + b"\x08"
        lzw = _lzw_uncompressed(frame)
        for i in range(0, len(lzw), 255):
            block = lzw[i:i + 255]
            data += bytes([len(block)]) + block
        data += b"\x00"
    data += b"\x3B"
    return bytes(data)


# -- placeholders for demo mode --------------------------------------------

def _hue(seed: int) -> float:
    return (seed * 0.61803398875) % 1.0


def placeholder_png(width: int, height: int, seed: int) -> bytes:
    """A soft two-tone gradient with a 'subject' disc, coloured by seed."""
    h = _hue(seed)
    a = [int(c * 255) for c in colorsys.hsv_to_rgb(h, 0.55, 0.95)]
    b = [int(c * 255) for c in colorsys.hsv_to_rgb((h + 0.15) % 1, 0.75, 0.35)]
    cx, cy, r2 = width * 0.5, height * 0.55, (min(width, height) * 0.22) ** 2

    def rows():
        for y in range(height):
            t = y / max(1, height - 1)
            base = [int(a[i] * (1 - t) + b[i] * t) for i in range(3)]
            row = bytearray()
            dy2 = (y - cy) ** 2
            for x in range(width):
                if (x - cx) ** 2 + dy2 < r2:
                    row += bytes((255, 255, 255))
                else:
                    row += bytes(base)
            yield row

    return encode_png(width, height, rows())


def placeholder_gif(width: int, height: int, seed: int, frames: int = 24) -> bytes:
    """A looping clip: a disc drifting across a gradient (stands in for a real render)."""
    h = _hue(seed)
    palette = [tuple(int(c * 255) for c in colorsys.hsv_to_rgb((h + 0.15 * i / 63) % 1, 0.7, 0.95 - 0.6 * i / 63))
               for i in range(64)] + [(255, 255, 255)]
    white = 64
    rows = [bytes([min(63, y * 64 // height)]) * width for y in range(height)]
    out, r = [], min(width, height) * 0.2
    for f in range(frames):
        cx = width * (0.25 + 0.5 * f / max(1, frames - 1))
        cy = height * 0.55
        buf = bytearray(b"".join(rows))
        for y in range(max(0, int(cy - r)), min(height, int(cy + r) + 1)):
            span = max(0.0, r * r - (y - cy) ** 2) ** 0.5
            x0, x1 = max(0, int(cx - span)), min(width, int(cx + span) + 1)
            buf[y * width + x0:y * width + x1] = bytes([white]) * (x1 - x0)
        out.append(bytes(buf))
    return encode_gif(width, height, palette, out)


# -- inspection -----------------------------------------------------------

def image_size(data: bytes) -> tuple[int, int] | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return struct.unpack("<HH", data[6:10])
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                hgt, wid = struct.unpack(">HH", data[i + 5:i + 9])
                return wid, hgt
            i += 2 + struct.unpack(">H", data[i + 2:i + 4])[0]
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        if data[12:16] == b"VP8X":
            w = 1 + int.from_bytes(data[24:27], "little")
            return w, 1 + int.from_bytes(data[27:30], "little")
    return None


def which(cmd: str) -> str | None:
    return shutil.which(cmd)


def to_jpeg_for_vision(path: Path, max_edge: int = 1568) -> tuple[bytes, str] | None:
    """Image bytes suitable for a vision model (<5 MB, jpeg/png/gif/webp).

    Uses macOS ``sips`` to downscale/convert (HEIC, AVIF, huge photos) when
    available; otherwise passes small supported files through untouched.
    """
    data = path.read_bytes()
    ext = path.suffix.lower()
    supported = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".gif": "image/gif", ".webp": "image/webp"}
    if ext in supported and len(data) < 3_500_000:
        return data, supported[ext]
    sips = which("sips")
    if not sips:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        dst = Path(tmp) / "v.jpg"
        r = subprocess.run([sips, "-s", "format", "jpeg", "-Z", str(max_edge), str(path), "--out", str(dst)],
                           capture_output=True, timeout=60)
        if r.returncode == 0 and dst.exists():
            return dst.read_bytes(), "image/jpeg"
    return None


def video_frame_jpeg(path: Path, at: float = 1.5) -> bytes | None:
    ff = which("ffmpeg")
    if not ff:
        return None
    r = subprocess.run([ff, "-v", "error", "-ss", str(at), "-i", str(path), "-frames:v", "1",
                        "-vf", "scale='min(1024,iw)':-2", "-f", "image2", "-c:v", "mjpeg", "-"],
                       capture_output=True, timeout=60)
    return r.stdout if r.returncode == 0 and r.stdout else None


def frame_times(duration: float, count: int = 4) -> list[float]:
    """``count`` moments spread across a clip, in order: just after the start to just before the end."""
    duration = max(0.1, float(duration or 0))
    if count <= 1:
        return [round(duration / 2, 2)]
    start, end = 0.05 * duration, 0.92 * duration
    return [round(start + i * (end - start) / (count - 1), 2) for i in range(count)]


def video_frames_jpeg(path: Path, times: list[float], max_edge: int = 512) -> list[tuple[bytes, float]]:
    """JPEG frames of a clip at ``times`` (seconds), in that order, small enough to send several to a
    vision model. Frames that can't be read are left out; empty without ffmpeg."""
    ff = which("ffmpeg")
    if not ff:
        return []
    out = []
    for t in times:
        try:
            r = subprocess.run([ff, "-v", "error", "-ss", f"{max(0.0, float(t)):.3f}", "-i", str(path), "-frames:v", "1",
                                "-vf", f"scale='min({max_edge},iw)':-2", "-f", "image2", "-c:v", "mjpeg", "-"],
                               capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0 and r.stdout:
            out.append((r.stdout, t))
    return out


# -- export ---------------------------------------------------------------

FONT_CANDIDATES = ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/System/Library/Fonts/Helvetica.ttc",
                   "/Library/Fonts/Arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]


def _font() -> str | None:
    return next((f for f in FONT_CANDIDATES if Path(f).exists()), None)


_FILTERS: dict = {}


def has_filter(ff: str, name: str) -> bool:
    """Does this ffmpeg have the filter ``name``? (``ffmpeg -filters``, asked once per program.)
    Some builds have no ``drawtext`` (it needs libfreetype), so the end card's words are drawn
    another way there (``lettering.end_card_png``)."""
    if ff not in _FILTERS:
        try:
            r = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True, timeout=30)
            text = r.stdout.decode(errors="replace")
        except (OSError, subprocess.SubprocessError):
            text = ""
        found = {m.group(1) for m in re.finditer(r"^\s*[T.][S.][C.]\s+(\w+)\s", text, re.M)}
        # Nothing read, or a list in a form this doesn't know (nothing matched): unknown, not "none".
        _FILTERS[ff] = found or None
    found = _FILTERS[ff]
    return True if found is None else name in found     # unknown: try drawtext as before


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "’").replace("%", "\\%")


def export_ad(clips: list[Path], out_path: Path, width: int, height: int, end_card: dict | None = None,
              music: Path | None = None, fps: int = 24, shot_seconds: float | None = None,
              notes: list | None = None) -> Path:
    """Concatenate ``clips`` (scaled/padded to one size) and optionally append an end card
    (``END_CARD_SECONDS`` long) with headline + call to action. Requires ffmpeg.

    ``shot_seconds``: make every clip exactly this long (a short clip holds its last frame, a long
    one is trimmed), so the video comes out at the planned length.
    ``music``: laid under the whole video. The video sets the length: music that is shorter is
    followed by silence (it never cuts the video short), music that is longer is cut at the end.
    When a clip's length can't be read, the video is joined first and the music is fitted to the
    length of the joined file.

    With an ffmpeg that has no ``drawtext`` filter, the end card is drawn as a picture instead
    (``lettering.end_card_png``: the same colour, the words in a built-in block font) so the video is
    still made; words it can't draw are left off. ``notes`` gets a plain sentence for each of those."""
    ff = which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg is not installed (brew install ffmpeg).")
    width, height = width - width % 2, height - height % 2
    inputs, filters, labels = [], [], []
    norm = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,fps={fps},format=yuv420p,setsar=1")
    if shot_seconds:
        sec = f"{float(shot_seconds):.3f}"
        norm += f",tpad=stop_mode=clone:stop_duration={sec},trim=duration={sec},setpts=PTS-STARTPTS"
    for i, clip in enumerate(clips):
        inputs += ["-i", str(clip)]
        filters.append(f"[{i}:v]{norm}[v{i}]")
        labels.append(f"[v{i}]")
    card_file = None
    if end_card:
        n = len(clips)
        color = (end_card.get("color") or "#111111").lstrip("#")
        words = [t for t in (end_card.get("headline"), end_card.get("cta")) if t]
        if words and not has_filter(ff, "drawtext"):
            # This ffmpeg can't write text: the card is drawn here, as a picture shown for its length.
            from .lettering import end_card_png
            png, drawn = end_card_png(width, height, "#" + color, end_card.get("headline"), end_card.get("cta"))
            fd, name = tempfile.mkstemp(prefix="video-studio-end-card-", suffix=".png")
            with open(fd, "wb") as f:
                f.write(png)
            card_file = Path(name)
            inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{END_CARD_SECONDS:g}", "-i", str(card_file)]
            filters.append(f"[{n}:v]scale={width}:{height},fps={fps},format=yuv420p,setsar=1[v{n}]")
            if notes is not None:
                label = {"headline": "headline", "cta": "call to action"}
                left = [label[k] for k in drawn["left_off"]]
                short = [label[k] for k in drawn.get("shortened", [])]
                notes.append("This Mac's ffmpeg can't write text (it has no drawtext filter), so the studio drew the "
                             "end card's words itself in a simple block font"
                             + (f"; the {' and the '.join(left)} had letters that font can't draw, so "
                                f"{'they were' if len(left) > 1 else 'it was'} left off" if left else "")
                             + (f"; the {' and the '.join(short)} {'were' if len(short) > 1 else 'was'} too long to fit "
                                f"the card, so {'they were' if len(short) > 1 else 'it was'} shortened at a word and "
                                f"ends with \"...\"" if short else "")
                             + ". For the usual lettering, install an ffmpeg with drawtext (brew install ffmpeg).")
        else:
            inputs += ["-f", "lavfi", "-t", f"{END_CARD_SECONDS:g}", "-i", f"color=c=0x{color}:s={width}x{height}:r={fps}"]
            font = _font()
            parts = [f"[{n}:v]format=yuv420p,setsar=1"]
            fontarg = f"fontfile='{font}':" if font else ""
            size = max(24, height // 14)
            for text, y, scale in ((end_card.get("headline"), "(h/2)-th", 1.0),
                                   (end_card.get("cta"), "(h/2)+th*0.6", 0.6)):
                if text:
                    parts.append(f"drawtext={fontarg}text='{_esc(text)}':fontcolor=white:fontsize={int(size * scale)}:"
                                 f"x=(w-tw)/2:y={y}")
            filters.append(",".join(parts) + f"[v{n}]")
        labels.append(f"[v{n}]")
    filters.append("".join(labels) + f"concat=n={len(labels)}:v=1:a=0[outv]")
    music = music if music and music.exists() else None
    total = _video_length(clips, shot_seconds, END_CARD_SECONDS if end_card else 0.0) if music else None
    video_out = out_path
    if music and not total:
        # A clip's length can't be read: join the video first, then fit the music to that file.
        video_out = out_path.with_name(out_path.stem + ".video" + out_path.suffix)
    cmd = [ff, "-y", "-v", "error", *inputs]
    maps = ["-map", "[outv]"]
    if music and total:
        cmd += ["-i", str(music)]
        # The video sets the length (the old export ended the file with the music). The music is
        # padded with silence and trimmed to exactly the video's length. ``apad`` + ``-shortest``
        # would be simpler but never finishes in a filter graph, so the length is worked out here.
        t = f"{total:.3f}"
        filters.append(f"[{len(labels)}:a]apad=whole_dur={t},atrim=duration={t}[outa]")
        maps += ["-map", "[outa]", "-c:a", "aac", "-t", t]
    cmd += ["-filter_complex", ";".join(filters), *maps, "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(video_out)]
    try:
        _ffmpeg(cmd)
    finally:
        if card_file is not None:
            card_file.unlink(missing_ok=True)
    if video_out != out_path:
        try:
            length = duration_seconds(video_out) or _ffmpeg_length(ff, video_out)
            if not length:
                raise RuntimeError("the length of the joined video couldn't be read, so the music couldn't be fitted")
            t = f"{length:.3f}"
            _ffmpeg([ff, "-y", "-v", "error", "-i", str(video_out), "-i", str(music), "-filter_complex",
                     f"[1:a]apad=whole_dur={t},atrim=duration={t}[outa]", "-map", "0:v", "-map", "[outa]",
                     "-c:v", "copy", "-c:a", "aac", "-t", t, "-movflags", "+faststart", str(out_path)])
        finally:
            video_out.unlink(missing_ok=True)
    return out_path


def _ffmpeg(cmd: list[str]) -> None:
    r = subprocess.run(cmd, capture_output=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + r.stderr.decode(errors="replace")[-800:])


def _ffmpeg_length(ff: str, path: Path) -> float | None:
    """A file's length from ffmpeg's own report ("Duration: 00:00:12.00"), for when ffprobe can't say."""
    try:
        r = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr.decode(errors="replace"))
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None


def _video_length(clips: list[Path], shot_seconds: float | None, extra: float) -> float | None:
    """Length of the joined video in seconds, or None when a clip's length can't be read."""
    if shot_seconds:
        return len(clips) * float(shot_seconds) + extra
    total = 0.0
    for clip in clips:
        d = duration_seconds(clip)
        if not d:
            return None
        total += d
    return total + extra


def duration_seconds(path: Path) -> float | None:
    """Length of a media file in seconds (ffprobe), or None when it can't be read."""
    probe = which("ffprobe")
    if not probe:
        return None
    try:
        r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                           capture_output=True, timeout=60)
        return round(float(r.stdout.decode().strip()), 2)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
