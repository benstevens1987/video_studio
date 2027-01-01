"""HTTP server for Video Studio (standard library only).

Run:  python -m studio.server [--port 8000] [--data-dir data]
"""
from __future__ import annotations

import argparse
import json
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .jobs import JobStore
from .references import MAX_VIDEO_BYTES, ReferenceError, ReferenceStore, guess_type

STATIC_DIR = Path(__file__).parent / "static"
CHUNK = 1024 * 1024


def make_handler(refs: ReferenceStore, jobs: JobStore):
    class Handler(BaseHTTPRequestHandler):
        server_version = "VideoStudio/1.0"

        def log_message(self, fmt, *args):  # quieter logs
            pass

        # -- helpers ---------------------------------------------------------
        def _json(self, status: int, body) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _error(self, status: int, message: str) -> None:
            self._json(status, {"error": message})

        def _body(self, limit: int) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            if length > limit:
                raise ReferenceError(f"Upload is too large (limit {limit // (1024 * 1024)} MB).")
            return self.rfile.read(length) if length else b""

        def _json_body(self) -> dict:
            try:
                data = json.loads(self._body(1024 * 1024) or b"{}")
            except json.JSONDecodeError:
                raise ReferenceError("Request body must be JSON.")
            if not isinstance(data, dict):
                raise ReferenceError("Request body must be a JSON object.")
            return data

        def _send_file(self, path: Path, content_type: str) -> None:
            size = path.stat().st_size
            start, end = 0, size - 1
            rng = self.headers.get("Range")
            m = re.match(r"bytes=(\d*)-(\d*)$", rng or "")
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            with path.open("rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        # -- routes ----------------------------------------------------------
        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/api/references":
                return self._json(200, [r.to_dict() for r in refs.list()])
            if path == "/api/jobs":
                return self._json(200, jobs.list())
            m = re.fullmatch(r"/references/([0-9a-f]+)/file", path)
            if m:
                ref = refs.get(m.group(1))
                file = refs.path_for(ref) if ref else None
                if not file or not file.exists():
                    return self._error(404, "Reference file not found.")
                return self._send_file(file, ref.media_type or guess_type(file.name))
            name = "index.html" if path in ("/", "") else path.lstrip("/")
            file = (STATIC_DIR / name).resolve()
            if STATIC_DIR.resolve() in file.parents and file.is_file():
                return self._send_file(file, guess_type(file.name))
            self._error(404, "Not found.")

        def do_POST(self):
            url = urlparse(self.path)
            try:
                if url.path == "/api/references/upload":
                    # Raw file body; metadata in the query string.
                    q = {k: v[0] for k, v in parse_qs(url.query).items()}
                    data = self._body(MAX_VIDEO_BYTES)
                    ref = refs.add_upload(
                        data, unquote(q.get("filename", "upload")),
                        declared_type=self.headers.get("Content-Type", ""),
                        notes=q.get("notes", ""), role=q.get("role", "general"))
                    return self._json(201, ref.to_dict())
                if url.path == "/api/references/link":
                    body = self._json_body()
                    ref = refs.add_link(body.get("url", ""), notes=body.get("notes", ""),
                                        role=body.get("role", "general"),
                                        title=body.get("title", ""))
                    return self._json(201, ref.to_dict())
                if url.path == "/api/jobs":
                    return self._json(201, jobs.create(self._json_body()))
            except ReferenceError as e:
                return self._error(400, str(e))
            self._error(404, "Not found.")

        def do_PATCH(self):
            m = re.fullmatch(r"/api/references/([0-9a-f]+)", urlparse(self.path).path)
            if not m:
                return self._error(404, "Not found.")
            try:
                body = self._json_body()
                ref = refs.update(m.group(1), notes=body.get("notes"), role=body.get("role"))
            except KeyError:
                return self._error(404, "Reference not found.")
            except ReferenceError as e:
                return self._error(400, str(e))
            self._json(200, ref.to_dict())

        def do_DELETE(self):
            m = re.fullmatch(r"/api/references/([0-9a-f]+)", urlparse(self.path).path)
            if m and refs.delete(m.group(1)):
                self.send_response(204)
                self.end_headers()
                return
            self._error(404, "Reference not found.")

    return Handler


def create_server(host: str, port: int, data_dir) -> ThreadingHTTPServer:
    refs = ReferenceStore(data_dir)
    jobs = JobStore(data_dir, refs)
    return ThreadingHTTPServer((host, port), make_handler(refs, jobs))


def main() -> None:
    ap = argparse.ArgumentParser(description="Run the Video Studio web app.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--data-dir", default="data")
    args = ap.parse_args()
    srv = create_server(args.host, args.port, args.data_dir)
    print(f"Video Studio running at http://{args.host}:{srv.server_port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
