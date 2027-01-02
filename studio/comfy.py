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
* ``interrupt()``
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


class ComfyClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8188", timeout: float = 3 * 3600):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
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
        progress = _WsProgress(self.base, self.client_id, pid)
        progress.start()
        started = time.time()
        try:
            while True:
                if cancelled and cancelled():
                    self.cancel(pid)
                    raise ComfyError("Cancelled.")
                hist = self._req("GET", f"/history/{pid}", timeout=10) or {}
                entry = hist.get(pid)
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
                if time.time() - started > self.timeout:
                    self.cancel(pid)
                    raise ComfyError("Timed out waiting for ComfyUI.")
                time.sleep(1.0)
        finally:
            progress.stop()
            self._current = None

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

    def free(self) -> None:
        try:
            self._req("POST", "/free", {"unload_models": True, "free_memory": True})
        except ComfyError:
            pass


class _WsProgress(threading.Thread):
    """Minimal websocket reader for ComfyUI step progress (best effort)."""

    def __init__(self, base: str, client_id: str, prompt_id: str):
        super().__init__(daemon=True)
        self.url = urllib.parse.urlparse(base)
        self.client_id, self.prompt_id = client_id, prompt_id
        self.fraction, self.stage = 0.0, "queued"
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
                if msg.get("type") == "progress" and data.get("max"):
                    self.fraction = max(self.fraction, min(0.98, data["value"] / data["max"]))
                    self.stage = "sampling"
                elif msg.get("type") == "executing" and data.get("node"):
                    self._nodes_done += 1
                    if self.stage == "queued":
                        self.stage = "loading models"
                    elif self.fraction >= 0.98:
                        self.stage = "decoding"
        except OSError:
            return


class MockComfy:
    """Stands in for ComfyUI: returns placeholder PNGs / animated GIFs quickly."""

    def __init__(self, delay: float = 1.5):
        self.delay = delay

    def health(self) -> dict:
        return {"ok": True, "mock": True, "url": "mock://comfyui", "device": "Demo mode (no GPU work)",
                "comfyui_version": None, "vram_total_gb": 0, "vram_free_gb": 0, "ram_total_gb": 0}

    def installed_files(self, folders):
        return None  # unknown: treat all models as available in demo mode

    def upload_image(self, path: Path) -> str:
        return Path(path).name

    def has_node(self, class_type: str) -> bool:
        return True   # demo mode: every node "exists" (nothing runs)

    def run(self, graph: dict, on_progress=None, cancelled=None) -> list[tuple[bytes, str]]:
        nodes = graph.values()
        classes = {n["class_type"] for n in nodes}
        seed = next((n["inputs"].get("seed", n["inputs"].get("noise_seed")) for n in nodes
                     if n["class_type"] in ("KSampler", "SamplerCustom")), None)
        seed = random.randint(0, 2**31) if seed is None else int(seed)
        steps = 6
        for i in range(steps):
            if cancelled and cancelled():
                raise ComfyError("Cancelled.")
            time.sleep(self.delay / steps)
            if on_progress:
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
