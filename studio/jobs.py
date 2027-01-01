"""Generation requests ("jobs"): what the studio should make, plus its references.

Jobs are written to ``<data_dir>/jobs.json``. Each job embeds a snapshot of
its references (with absolute file paths for uploads) so a generation
pipeline can pick it up without consulting the reference manifest.
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .references import ReferenceError, ReferenceStore

OUTPUT_TYPES = ("image", "video_clip")
ASPECTS = ("16:9", "9:16", "1:1", "4:5")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JobStore:
    def __init__(self, data_dir, references: ReferenceStore):
        self.path = Path(data_dir) / "jobs.json"
        self.references = references
        self._lock = threading.Lock()
        self._jobs: list[dict] = json.loads(self.path.read_text() or "[]") if self.path.exists() else []

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._jobs, indent=2))
        tmp.replace(self.path)

    def list(self) -> list[dict]:
        return list(reversed(self._jobs))

    def create(self, payload: dict) -> dict:
        output_type = payload.get("output_type")
        if output_type not in OUTPUT_TYPES:
            raise ReferenceError("Choose what to make: an image or a video clip.")
        prompt = (payload.get("prompt") or "").strip()
        ref_ids = payload.get("reference_ids") or []
        if not isinstance(ref_ids, list):
            raise ReferenceError("reference_ids must be a list.")
        if not prompt and not ref_ids:
            raise ReferenceError("Describe what you want or attach at least one reference.")
        aspect = payload.get("aspect_ratio") or "16:9"
        if aspect not in ASPECTS:
            raise ReferenceError(f"Aspect ratio must be one of: {', '.join(ASPECTS)}.")
        duration = None
        if output_type == "video_clip":
            try:
                duration = float(payload.get("duration_seconds") or 5)
            except (TypeError, ValueError):
                raise ReferenceError("Duration must be a number of seconds.")
            if not 1 <= duration <= 60:
                raise ReferenceError("Clip duration must be between 1 and 60 seconds.")

        refs = []
        for rid in ref_ids:
            ref = self.references.get(str(rid))
            if not ref:
                raise ReferenceError(f"Unknown reference: {rid}")
            snap = ref.to_dict()
            path = self.references.path_for(ref)
            if path:
                snap["path"] = str(path.resolve())
            refs.append(snap)

        job = {
            "id": uuid.uuid4().hex[:12],
            "created_at": _now(),
            "status": "queued",
            "output_type": output_type,
            "prompt": prompt,
            "aspect_ratio": aspect,
            "duration_seconds": duration,
            "references": refs,
        }
        with self._lock:
            self._jobs.append(job)
            self._save()
        return job
