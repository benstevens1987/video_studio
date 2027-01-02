"""ComfyUI backends.

``ComfyClient`` talks to a real ComfyUI server over its HTTP API (default
http://127.0.0.1:8188). ``MockComfy`` produces placeholder images/clips so the
whole studio (and its UI) can be developed and demoed without ComfyUI.

Both expose the same small interface used by the pipeline:

* ``health() -> dict``
* ``installed_files(folders) -> {folder: set(names)} | None``
* ``upload_image(path) -> str``           name to feed into a LoadImage node
* ``run(graph, on_progress, cancelled) -> list[(bytes, filename)]``
* ``free()``                              unload models to release unified memory
* ``memory()``                            free / total memory ComfyUI reports (None = unknown)
* ``interrupt()``

Long jobs (LTX 2.5: up to 80 minutes, 40 of them in a decode that sends no progress) are followed to the
end: the history is polled with a short time limit per request, and ComfyUI not answering for a while
(it can be slow to answer while a big decode holds the Mac) is waited out for ``unreachable_limit``
seconds before the job is given up. ``timeout`` (the job's time limit) counts from when ComfyUI starts
running the job, not from when it was queued, and when it is reached ComfyUI is asked to stop the job.
"""
from __future__ import annotations

import json
import mimetypes
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

from . import media


class ComfyError(RuntimeError):
    pass


class ComfyValidationError(ComfyError):
    def __init__(self, message: str, node_errors: dict | None = None):
        super().__init__(message)
        self.node_errors = node_errors or {}


DEFAULT_TIME_LIMIT = 3 * 3600     # one job (a model can set its own: models.py time_limit_seconds)
UNREACHABLE_LIMIT = 10 * 60       # ComfyUI not answering for this long during a job: give up on it
POLL_SECONDS = 2.0
# After ComfyUI was unreachable and answers again, a job in neither its queue nor its history for this long
# was lost (ComfyUI restarted). The wait covers the moment between leaving the queue and the history.
LOST_JOB_GRACE = 20.0
LOST_JOB_MESSAGE = ("ComfyUI restarted during this job, so the job was lost. If it closed or ran out of memory, "
                    "start it again (the studio doesn't restart it by itself), then try again.")


def plain_duration(seconds: float) -> str:
    """"2 h 5 min", "45 min", "30 s"."""
    s = int(round(seconds))
    if s < 60:
        return f"{s} s"
    m = round(s / 60)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


class ComfyClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8188", timeout: float = DEFAULT_TIME_LIMIT):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.unreachable_limit = UNREACHABLE_LIMIT
        self.poll_seconds = POLL_SECONDS
        self.client_id = uuid.uuid4().hex
        self._current: str | None = None

    # -- http helpers ------------------------------------------------------
    def _req(self, method: str, path: str, body=None, headers=None, timeout: float = 30):
        data = None
        headers = dict(headers or {})
        if body is not None and not isinstance(body, bytes):
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif body is not None:
            data = body
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                ctype = r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                err = json.loads(raw)
            except ValueError:
                err = {"error": raw.decode(errors="replace")[:500]}
            msg = err.get("error")
            if isinstance(msg, dict):
                msg = msg.get("message") or msg.get("type") or json.dumps(msg)
            details = []
            for nid, ne in (err.get("node_errors") or {}).items():
                for e2 in ne.get("errors", []):
                    details.append(f"{ne.get('class_type', nid)}: {e2.get('message')} {e2.get('details', '')}".strip())
            text = f"ComfyUI rejected the request: {msg}" + (f" ({'; '.join(details)})" if details else "")
            raise ComfyValidationError(text, err.get("node_errors"))
        except (urllib.error.URLError, OSError) as e:
            raise ComfyError(f"Can't reach ComfyUI at {self.base} ({e}). Is it running?")
        if "json" in ctype:
            return json.loads(raw or b"null")
        return raw

    # -- interface ---------------------------------------------------------
    def health(self) -> dict:
        try:
            stats = self._req("GET", "/system_stats", timeout=4)
        except ComfyError as e:
            return {"ok": False, "error": str(e), "url": self.base}
        devices = stats.get("devices") or []
        dev = devices[0] if devices else {}
        return {
            "ok": True, "url": self.base,
            "comfyui_version": (stats.get("system") or {}).get("comfyui_version"),
            "device": dev.get("name") or dev.get("type"),
            "vram_total_gb": round((dev.get("vram_total") or 0) / 1e9, 1),
            "vram_free_gb": round((dev.get("vram_free") or 0) / 1e9, 1),
            "ram_total_gb": round(((stats.get("system") or {}).get("ram_total") or 0) / 1e9, 1),
        }

    def memory(self) -> dict | None:
        """``{"free_gb", "total_gb", "device"}`` as ComfyUI reports it (``/system_stats``), or None when it
        can't be asked. On a Mac (MPS) the GPU shares the unified memory, so the device's free memory is
        what a model can use; on a CPU-only ComfyUI it is the RAM."""
        try:
            stats = self._req("GET", "/system_stats", timeout=10)
        except ComfyError:
            return None
        return memory_from_stats(stats)

    def installed_files(self, folders) -> dict | None:
        found = {}
        try:
            for folder in folders:
                names = set()
                extra = {"unet": ["unet_gguf", "diffusion_models"], "text_encoders": ["clip"]}.get(folder, [])
                for f in [folder] + extra:
                    try:
                        names |= set(self._req("GET", f"/models/{f}", timeout=5) or [])
                    except ComfyValidationError:
                        pass
                found[folder] = names
            try:
                info = self._req("GET", "/object_info/UnetLoaderGGUF", timeout=5)
                found["_nodes"] = set(info.keys()) if isinstance(info, dict) else set()
            except ComfyValidationError:
                found["_nodes"] = set()
        except ComfyError:
            return None
        return found

    def has_node(self, class_type: str) -> bool:
        """Whether the running ComfyUI has this node type (``/object_info/<name>`` is empty when it
        doesn't). Remembered per run; False when ComfyUI can't be asked."""
        cache = self.__dict__.setdefault("_nodes_seen", {})
        if class_type not in cache:
            try:
                info = self._req("GET", f"/object_info/{class_type}", timeout=5)
                cache[class_type] = isinstance(info, dict) and class_type in info
            except ComfyError:
                return False
        return cache[class_type]

    def nodes_missing(self, names) -> list[str] | None:
        """The node types of ``names`` the running ComfyUI doesn't have, or None when it can't be asked."""
        cache = self.__dict__.setdefault("_nodes_seen", {})
        out = []
        for n in names:
            if n not in cache:
                try:
                    info = self._req("GET", f"/object_info/{n}", timeout=5)
                except ComfyError:
                    return None
                cache[n] = isinstance(info, dict) and n in info
            if not cache[n]:
                out.append(n)
        return out

    def upload_image(self, path: Path) -> str:
        boundary = uuid.uuid4().hex
        name = f"vs_{uuid.uuid4().hex[:8]}_{Path(path).name}"
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        body = b"".join([
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{name}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n".encode(), Path(path).read_bytes(), b"\r\n",
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"subfolder\"\r\n\r\nvideo_studio\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n".encode(),
            f"--{boundary}--\r\n".encode(),
        ])
        res = self._req("POST", "/upload/image", body,
                        {"Content-Type": f"multipart/form-data; boundary={boundary}"}, timeout=120)
        return f"{res['subfolder']}/{res['name']}" if res.get("subfolder") else res["name"]

    def run(self, graph: dict, on_progress: Callable[[float, str], None] | None = None,
            cancelled: Callable[[], bool] | None = None) -> list[tuple[bytes, str]]:
        res = self._req("POST", "/prompt", {"prompt": graph, "client_id": self.client_id})
        pid = res["prompt_id"]
        self._current = pid
        progress = _WsProgress(self.base, self.client_id, pid, graph)
        progress.start()
        sent = time.time()
        last_answer = time.time()
        was_down = False          # ComfyUI didn't answer for a while: it may have restarted and lost the job
        missing_since = None      # when the job was first seen in neither ComfyUI's queue nor its history
        try:
            while True:
                if cancelled and cancelled():
                    self.cancel(pid)
                    raise ComfyError("Cancelled.")
                try:
                    hist = self._req("GET", f"/history/{pid}", timeout=20) or {}
                    last_answer = time.time()
                except ComfyValidationError:
                    raise
                except ComfyError:
                    # Busy with a big decode, or restarting: wait, but not for ever.
                    if time.time() - last_answer > self.unreachable_limit:
                        raise ComfyError(f"ComfyUI stopped answering for {plain_duration(self.unreachable_limit)} "
                                         f"during this job. If it closed or ran out of memory, start it again "
                                         f"(the studio doesn't restart it by itself), then try again.")
                    was_down = True
                    hist = None
                entry = (hist or {}).get(pid)
                if hist is not None and not entry and was_down:
                    # Answering again after a gap: a restarted ComfyUI has an empty history for good.
                    queued = self._in_queue(pid)
                    if queued is False:
                        missing_since = missing_since or time.time()
                        if time.time() - missing_since > LOST_JOB_GRACE:
                            raise ComfyError(LOST_JOB_MESSAGE)
                    elif queued:
                        was_down, missing_since = False, None   # still there: it didn't restart
                if entry:
                    status = entry.get("status") or {}
                    if status.get("status_str") == "error":
                        msg = next((m[1].get("exception_message") for m in status.get("messages", [])
                                    if m and m[0] == "execution_error"), "generation failed")
                        raise ComfyError(f"ComfyUI error: {str(msg).strip()[:400]}")
                    if status.get("completed", True) or entry.get("outputs"):
                        return self._collect(entry.get("outputs") or {})
                if on_progress:
                    on_progress(progress.fraction, progress.stage)
                # The time limit counts from when ComfyUI started this job (a job waiting behind others in
                # ComfyUI's own queue isn't charged for it); without the websocket, from when it was sent.
                began = progress.started_at or sent
                if time.time() - began > self.timeout:
                    self.cancel(pid)
                    raise ComfyError(f"Stopped after {plain_duration(time.time() - began)}: that is this job's "
                                     f"time limit ({plain_duration(self.timeout)}), so ComfyUI was asked to stop it.")
                time.sleep(self.poll_seconds)
        finally:
            progress.stop()
            self._current = None

    def _in_queue(self, prompt_id: str) -> bool | None:
        """Whether ComfyUI's queue (running or waiting) has this job; None when it can't be asked."""
        try:
            q = self._req("GET", "/queue", timeout=20)
        except ComfyError:
            return None
        if not isinstance(q, dict):
            return None
        for key in ("queue_running", "queue_pending"):
            for item in q.get(key) or []:
                if isinstance(item, (list, tuple)) and len(item) > 1 and item[1] == prompt_id:
                    return True
        return False

    def _collect(self, outputs: dict) -> list[tuple[bytes, str]]:
        files = []
        for node_out in outputs.values():
            for key, items in node_out.items():
                if not isinstance(items, list):
                    continue
                for it in items:
                    if isinstance(it, dict) and it.get("filename") and it.get("type", "output") == "output":
                        q = urllib.parse.urlencode({"filename": it["filename"], "subfolder": it.get("subfolder", ""),
                                                    "type": it.get("type", "output")})
                        files.append((self._req("GET", f"/view?{q}", timeout=120), it["filename"]))
        if not files:
            raise ComfyError("ComfyUI finished but produced no output files.")
        return files

    def cancel(self, prompt_id: str) -> None:
        for call in (lambda: self._req("POST", "/queue", {"delete": [prompt_id]}),
                     lambda: self._req("POST", "/interrupt", {"prompt_id": prompt_id})):
            try:
                call()
            except ComfyError:
                pass

    def interrupt(self) -> None:
        if self._current:
            self.cancel(self._current)

    def free(self) -> bool:
        """Ask ComfyUI to unload its models and free memory. True when it accepted."""
        try:
            self._req("POST", "/free", {"unload_models": True, "free_memory": True})
            return True
        except ComfyError:
            return False


def memory_from_stats(stats: dict | None) -> dict | None:
    if not isinstance(stats, dict):
        return None
    devices = stats.get("devices") or []
    dev = devices[0] if devices else {}
    system = stats.get("system") or {}
    if dev and dev.get("type") != "cpu" and dev.get("vram_total"):
        free, total = dev.get("vram_free") or 0, dev.get("vram_total") or 0
    else:
        free, total = system.get("ram_free") or 0, system.get("ram_total") or 0
    if not total:
        return None
    return {"free_gb": round(free / 1e9, 1), "total_gb": round(total / 1e9, 1),
            "device": dev.get("name") or dev.get("type") or "cpu"}


class Phases:
    """The job's progress across several nodes, from the ``_meta`` phases the workflow put on them
    (``workflows.Graph.add(_phase=...)``): the share of the whole job done so far, and what it is doing.
    A graph without phases gives ``None`` (the caller keeps the old step-based progress)."""

    def __init__(self, graph: dict | None):
        self.node_phase: dict[str, str] = {}
        self.order: list[str] = []
        self.weight: dict[str, float] = {}
        for nid, n in (graph or {}).items():
            meta = n.get("_meta") or {} if isinstance(n, dict) else {}
            ph = meta.get("phase")
            if not ph:
                continue
            self.node_phase[str(nid)] = ph
            if ph not in self.weight:
                self.order.append(ph)
                self.weight[ph] = float(meta.get("weight") or 0.0)
        total = sum(self.weight.values()) or 1.0
        self.weight = {k: v / total for k, v in self.weight.items()}
        self.current: str | None = None
        self.step = 0.0

    def __bool__(self):
        return bool(self.order)

    def executing(self, node) -> None:
        ph = self.node_phase.get(str(node))
        if ph and (self.current is None or self.order.index(ph) > self.order.index(self.current)):
            self.current, self.step = ph, 0.0

    def progress(self, node, value: float, top: float) -> None:
        self.executing(node)
        if self.node_phase.get(str(node)) == self.current and top:
            self.step = max(self.step, min(1.0, value / top))

    @property
    def fraction(self) -> float:
        if not self.current:
            return 0.0
        i = self.order.index(self.current)
        done = sum(self.weight[p] for p in self.order[:i])
        return min(0.98, done + self.weight[self.current] * self.step)


class _WsProgress(threading.Thread):
    """Minimal websocket reader for ComfyUI step progress (best effort)."""

    def __init__(self, base: str, client_id: str, prompt_id: str, graph: dict | None = None):
        super().__init__(daemon=True)
        self.url = urllib.parse.urlparse(base)
        self.client_id, self.prompt_id = client_id, prompt_id
        self.fraction, self.stage = 0.0, "queued"
        self.started_at: float | None = None     # when ComfyUI started running this job
        self.phases = Phases(graph)
        self._stop = threading.Event()
        self._sock = None
        self._nodes_done = 0

    def stop(self):
        self._stop.set()
        try:
            if self._sock:
                self._sock.close()
        except OSError:
            pass

    def run(self):
        import base64
        import os
        import socket
        import struct
        try:
            host, port = self.url.hostname, self.url.port or (443 if self.url.scheme == "https" else 80)
            if self.url.scheme == "https":
                return  # keep it simple: progress falls back to estimates
            s = socket.create_connection((host, port), timeout=5)
            self._sock = s
            key = base64.b64encode(os.urandom(16)).decode()
            s.sendall((f"GET /ws?clientId={self.client_id} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                       f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                       "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    return
                buf += chunk
            buf = buf.split(b"\r\n\r\n", 1)[1]
            s.settimeout(1.0)

            def read(n):
                nonlocal buf
                while len(buf) < n:
                    if self._stop.is_set():
                        raise OSError("stopped")
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        raise OSError("closed")
                    buf += chunk
                out, buf = buf[:n], buf[n:]
                return out

            while not self._stop.is_set():
                b1, b2 = read(2)
                opcode, ln = b1 & 0x0F, b2 & 0x7F
                if ln == 126:
                    ln = struct.unpack(">H", read(2))[0]
                elif ln == 127:
                    ln = struct.unpack(">Q", read(8))[0]
                payload = read(ln)
                if opcode == 8:
                    return
                if opcode != 1:
                    continue
                try:
                    msg = json.loads(payload)
                except ValueError:
                    continue
                data = msg.get("data") or {}
                if data.get("prompt_id") not in (None, self.prompt_id):
                    continue
                self.handle(msg.get("type"), data)
        except OSError:
            return

    def handle(self, kind, data: dict) -> None:
        """One websocket message (also called by the tests)."""
        if kind in ("execution_start", "executing", "progress") and data.get("prompt_id") == self.prompt_id \
                and self.started_at is None:
            self.started_at = time.time()
        if self.phases:
            if kind == "progress" and data.get("max"):
                self.phases.progress(data.get("node"), data.get("value") or 0, data["max"])
            elif kind == "executing" and data.get("node"):
                self.phases.executing(data["node"])
            if self.phases.current:
                self.fraction = max(self.fraction, self.phases.fraction)
                self.stage = self.phases.current
            return
        if kind == "progress" and data.get("max"):
            self.fraction = max(self.fraction, min(0.98, data["value"] / data["max"]))
            self.stage = "sampling"
        elif kind == "executing" and data.get("node"):
            self._nodes_done += 1
            if self.stage == "queued":
                self.stage = "loading models"
            elif self.fraction >= 0.98:
                self.stage = "decoding"

class MockComfy:
    """Stands in for ComfyUI: returns placeholder PNGs / animated GIFs quickly."""

    def __init__(self, delay: float = 1.5, installed: dict | None = None):
        self.delay = delay
        # Demo mode normally knows nothing about the Mac (every model "available"). ``installed`` pretends
        # these files are installed instead (VIDEO_STUDIO_DEMO_MODELS, for trying the model chooser).
        self._installed = installed

    def health(self) -> dict:
        return {"ok": True, "mock": True, "url": "mock://comfyui", "device": "Demo mode (no GPU work)",
                "comfyui_version": None, "vram_total_gb": 0, "vram_free_gb": 0, "ram_total_gb": 0}

    def installed_files(self, folders):
        if self._installed is None:
            return None  # unknown: treat all models as available in demo mode
        return {k: set(v) for k, v in self._installed.items()}

    def upload_image(self, path: Path) -> str:
        return Path(path).name

    def has_node(self, class_type: str) -> bool:
        return True   # demo mode: every node "exists" (nothing runs)

    def nodes_missing(self, names) -> list[str]:
        return []

    def memory(self) -> dict | None:
        return None   # demo mode: nothing is loaded, so there is nothing to check

    def run(self, graph: dict, on_progress=None, cancelled=None) -> list[tuple[bytes, str]]:
        nodes = graph.values()
        classes = {n["class_type"] for n in nodes}
        seed = next((n["inputs"].get("seed", n["inputs"].get("noise_seed")) for n in nodes
                     if n["class_type"] in ("KSampler", "SamplerCustom", "RandomNoise")), None)
        seed = random.randint(0, 2**31) if seed is None else int(seed)
        phases = Phases(graph)
        steps = 6
        for i in range(steps):
            if cancelled and cancelled():
                raise ComfyError("Cancelled.")
            time.sleep(self.delay / steps)
            if on_progress:
                if phases:   # walk through the workflow's phases, as a real run would show them
                    phases.current = phases.order[min(len(phases.order) - 1, i * len(phases.order) // steps)]
                    phases.step = 0.5
                    on_progress(phases.fraction, phases.current)
                else:
                    on_progress((i + 1) / steps, "sampling")
        if "SaveVideo" in classes:
            w, h = _graph_size(graph, default=(480, 272))
            scale = max(1, max(w, h) // 320)
            return [(media.placeholder_gif(w // scale, h // scale, seed), f"mock_{seed}.gif")]
        w, h = _graph_size(graph, default=(1024, 576))
        if "ImageUpscaleWithModel" in classes:
            w, h = 1024, 1024
        scale = max(1, max(w, h) // 512)
        return [(media.placeholder_png(w // scale, h // scale, seed), f"mock_{seed}.png")]

    def free(self):
        pass

    def interrupt(self):
        pass


def _graph_size(graph: dict, default):
    for n in graph.values():
        i = n["inputs"]
        if "width" in i and "height" in i and isinstance(i["width"], int):
            return i["width"], i["height"]
    return default
