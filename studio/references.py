"""Storage and validation for reference material (uploaded images/videos and links).

References are stored on disk under ``<data_dir>/references/`` with a JSON
manifest at ``<data_dir>/references.json`` so the generation pipeline (or an
agent) can read them without running the web server.
"""
from __future__ import annotations

from .errors import NotFound

import json
import mimetypes
import os
import re
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

MAX_IMAGE_BYTES = 25 * 1024 * 1024      # 25 MB
MAX_VIDEO_BYTES = 500 * 1024 * 1024     # 500 MB
MAX_AUDIO_BYTES = 100 * 1024 * 1024     # 100 MB (music for the finished video)

IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/avif": ".avif",
}
VIDEO_TYPES = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi",
    "video/mpeg": ".mpeg",
}
AUDIO_TYPES = {   # music laid under the finished video (export / whole-video build)
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/wav": ".wav",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
}
_EXT_TO_TYPE = {ext: mt for mt, ext in {**IMAGE_TYPES, **VIDEO_TYPES, **AUDIO_TYPES}.items()}
_EXT_TO_TYPE.update({".jpeg": "image/jpeg", ".m4v": "video/mp4", ".mpg": "video/mpeg", ".wave": "audio/wav"})
_AUDIO_ALIASES = {"audio/mp3": "audio/mpeg", "audio/x-wav": "audio/wav", "audio/wave": "audio/wav",
                  "audio/x-m4a": "audio/mp4", "audio/m4a": "audio/mp4", "audio/x-flac": "audio/flac"}

# Hosts whose links are videos even without a file extension.
VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com", "tiktok.com", "loom.com")

ROLES = ("subject", "style", "motion", "composition", "general")


class ReferenceError(ValueError):
    """Raised when a reference is rejected (bad type, too big, bad URL...)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sniff(head: bytes) -> Optional[str]:
    """Detect media type from magic bytes so a renamed file can't lie."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "video/x-msvideo"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if head[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return "audio/aac"
    if head[:4] == b"OggS":
        return "audio/ogg"
    if head[:4] == b"fLaC":
        return "audio/flac"
    if head[:2] == b"BM":
        return "image/bmp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"heim", b"heis"):
            return "image/heic"
        if brand in (b"mif1", b"msf1"):
            return "image/heif"
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand == b"qt  ":
            return "video/quicktime"
        if brand in (b"M4A ", b"M4B "):
            return "audio/mp4"
        return "video/mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        # EBML: webm or mkv
        return "video/webm" if b"webm" in head[:64] else "video/x-matroska"
    if head[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return "video/mpeg"
    return None


def kind_for_type(media_type: str) -> Optional[str]:
    if media_type in IMAGE_TYPES:
        return "image"
    if media_type in VIDEO_TYPES:
        return "video"
    if media_type in AUDIO_TYPES:
        return "audio"
    return None


def _safe_name(name: str) -> str:
    name = os.path.basename(name or "").strip() or "upload"
    return re.sub(r"[^\w.\- ]", "_", name)[:120]


@dataclass
class Reference:
    id: str
    source: str            # "upload" | "link"
    kind: str              # "image" | "video" | "audio" | "link"
    title: str
    created_at: str
    media_type: Optional[str] = None
    size_bytes: Optional[int] = None
    filename: Optional[str] = None   # stored file name (uploads)
    url: Optional[str] = None        # original URL (links)
    notes: str = ""
    role: str = "general"

    def to_dict(self) -> dict:
        d = asdict(self)
        if self.source == "upload":
            d["file_url"] = f"/references/{self.id}/file"
        return d


class ReferenceStore:
    def __init__(self, data_dir: os.PathLike | str):
        self.data_dir = Path(data_dir)
        self.files_dir = self.data_dir / "references"
        self.manifest = self.data_dir / "references.json"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._refs: dict[str, Reference] = {}
        if self.manifest.exists():
            for item in json.loads(self.manifest.read_text() or "[]"):
                item.pop("file_url", None)
                ref = Reference(**item)
                self._refs[ref.id] = ref

    # -- persistence -------------------------------------------------------
    def _save(self) -> None:
        tmp = self.manifest.with_suffix(".tmp")
        tmp.write_text(json.dumps([r.to_dict() for r in self._refs.values()], indent=2))
        tmp.replace(self.manifest)

    # -- queries -----------------------------------------------------------
    def list(self) -> list[Reference]:
        return sorted(self._refs.values(), key=lambda r: r.created_at, reverse=True)

    def get(self, ref_id: str) -> Optional[Reference]:
        return self._refs.get(ref_id)

    def path_for(self, ref: Reference) -> Optional[Path]:
        return self.files_dir / ref.filename if ref.filename else None

    # -- mutations ---------------------------------------------------------
    def add_upload(self, data: bytes, filename: str, declared_type: str = "",
                   notes: str = "", role: str = "general") -> Reference:
        if not data:
            raise ReferenceError("The uploaded file is empty.")
        media_type = _sniff(data[:64])
        if media_type is None:
            guess = (declared_type or "").split(";")[0].strip().lower()
            guess = _AUDIO_ALIASES.get(guess, guess)
            if not kind_for_type(guess):
                guess = _EXT_TO_TYPE.get(Path(filename or "").suffix.lower(), "")
            media_type = guess or None
        kind = kind_for_type(media_type or "")
        if not kind:
            raise ReferenceError(
                "Unsupported file type. Upload an image (JPG, PNG, GIF, WebP, HEIC, AVIF), "
                "a video (MP4, MOV, WebM, MKV, AVI) or music (MP3, M4A, WAV, AAC, OGG, FLAC).")
        limit = {"image": MAX_IMAGE_BYTES, "audio": MAX_AUDIO_BYTES}.get(kind, MAX_VIDEO_BYTES)
        if len(data) > limit:
            raise ReferenceError(f"File is too large; {kind} files are limited to {limit // (1024 * 1024)} MB.")
        ref_id = uuid.uuid4().hex[:12]
        stored = f"{ref_id}{IMAGE_TYPES.get(media_type) or VIDEO_TYPES.get(media_type) or AUDIO_TYPES[media_type]}"
        (self.files_dir / stored).write_bytes(data)
        ref = Reference(
            id=ref_id, source="upload", kind=kind, title=_safe_name(filename),
            created_at=_now(), media_type=media_type, size_bytes=len(data),
            filename=stored, notes=notes.strip(), role=_role(role),
        )
        with self._lock:
            self._refs[ref_id] = ref
            self._save()
        return ref

    def add_link(self, url: str, notes: str = "", role: str = "general",
                 title: str = "") -> Reference:
        url = (url or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ReferenceError("Links must be full http:// or https:// URLs.")
        media_type = _EXT_TO_TYPE.get(Path(parsed.path).suffix.lower())
        host = parsed.netloc.lower().split(":")[0]
        if media_type:
            kind = kind_for_type(media_type)
        elif any(host == h or host.endswith("." + h) for h in VIDEO_HOSTS):
            kind = "video"
        else:
            kind = "link"
        ref_id = uuid.uuid4().hex[:12]
        ref = Reference(
            id=ref_id, source="link", kind=kind,
            title=(title.strip() or (host + parsed.path))[:200],
            created_at=_now(), media_type=media_type, url=url,
            notes=notes.strip(), role=_role(role),
        )
        with self._lock:
            self._refs[ref_id] = ref
            self._save()
        return ref

    def update(self, ref_id: str, notes: Optional[str] = None,
               role: Optional[str] = None) -> Reference:
        ref = self._refs.get(ref_id)
        if not ref:
            raise NotFound(ref_id)
        with self._lock:
            if notes is not None:
                ref.notes = notes.strip()
            if role is not None:
                ref.role = _role(role)
            self._save()
        return ref

    def delete(self, ref_id: str) -> bool:
        with self._lock:
            ref = self._refs.pop(ref_id, None)
            if not ref:
                return False
            path = self.path_for(ref)
            if path and path.exists():
                path.unlink()
            self._save()
        return True


def _role(role: Optional[str]) -> str:
    role = (role or "general").strip().lower()
    if role not in ROLES:
        raise ReferenceError(f"Role must be one of: {', '.join(ROLES)}.")
    return role


def guess_type(path: str) -> str:
    return mimetypes.guess_type(path)[0] or "application/octet-stream"
