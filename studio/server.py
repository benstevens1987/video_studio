"""HTTP server for Video Studio (standard library only).

Run:  python -m studio.server [--port 8000] [--data-dir data] [--mock]

The JSON API is documented in docs/API.md. The browser UI lives in
``studio/static/`` and only talks to this API.
"""
from __future__ import annotations

import argparse
import json
import re
import signal
import sys
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .ai_connect import ConnectError
from .comfy import ComfyError
from .cli_director import CLI_MODELS
from .codex_director import CODEX_EFFORTS
from .director import DirectorError
from .errors import NotFound
from .jobs import JobStore
from .pipeline import Studio
from .projects import PLATFORMS, TONES, VIDEO_TYPES, ProjectError
from .references import MAX_VIDEO_BYTES, ROLES, ReferenceError, ReferenceStore, guess_type
from .settings import SettingsError

STATIC_DIR = Path(__file__).parent / "static"
CHUNK = 1024 * 1024
DRAIN_LIMIT = 64 * 1024 * 1024   # an unread body up to this size is read and dropped
ID = r"([0-9a-f]+)"

ROUTES: list[tuple[str, re.Pattern, str]] = []
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")


class Forbidden(Exception):
    """A request the studio refuses (403): a route that starts a program, not sent by the studio's own page."""


def allowed_host(host_header: str, bind_host: str, port: int) -> bool:
    """Is ``host_header`` this studio (localhost, or the address it was started on, with its port)?
    Refuses a page of another site that reaches the studio through a name of its own (DNS rebinding)."""
    m = re.fullmatch(r"(\[[0-9a-fA-F:.]+\]|[A-Za-z0-9.-]+)(?::(\d{1,5}))?", (host_header or "").strip())
    if not m or not m.group(2) or int(m.group(2)) != int(port):
        return False
    name = m.group(1).lower()
    names = set(LOCAL_HOSTS)
    if bind_host and bind_host not in ("0.0.0.0", "::", ""):
        names.add(f"[{bind_host}]" if ":" in bind_host else bind_host.lower())
    return name in names


def route(method: str, pattern: str):
    def deco(fn):
        ROUTES.append((method, re.compile(pattern + r"$"), fn.__name__))
        return fn
    return deco


def make_handler(refs: ReferenceStore, jobs: JobStore, studio: Studio | None = None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "VideoStudio/2.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quieter logs
            pass

        # -- helpers ---------------------------------------------------------
        def _json(self, status: int, body) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _error(self, status: int, message: str) -> None:
            self._json(status, {"error": message})

        def _no_content(self) -> None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _body(self, limit: int) -> bytes:
            try:
                length = max(0, int(self.headers.get("Content-Length") or 0))   # a negative length reads nothing
            except ValueError:
                raise ReferenceError("Content-Length must be a number.")
            if length > limit:
                raise ReferenceError(f"Upload is too large (limit {limit // (1024 * 1024)} MB).")
            self._unread = 0
            return self.rfile.read(length) if length else b""

        def _drain(self) -> None:
            """Read a body the route didn't need, before answering. The connection is kept alive, so a
            body left in the stream would be read as the start of the next request (a 501)."""
            left, self._unread = getattr(self, "_unread", 0), 0
            if left > DRAIN_LIMIT:   # too big to read for nothing: answer, then close the connection
                self.close_connection = True
                return
            while left > 0:
                chunk = self.rfile.read(min(CHUNK, left))
                if not chunk:
                    break
                left -= len(chunk)

        def send_response(self, code, message=None):
            self._drain()
            self._answered = True
            super().send_response(code, message)

        def _json_body(self) -> dict:
            """The request's JSON body, read once (a second read would wait for bytes that never come)."""
            if getattr(self, "_json_cache", None) is not None:
                return self._json_cache
            try:
                data = json.loads(self._body(1024 * 1024) or b"{}")
            except json.JSONDecodeError:
                raise ReferenceError("Request body must be JSON.")
            if not isinstance(data, dict):
                raise ReferenceError("Request body must be a JSON object.")
            self._json_cache = data
            return data

        def _query(self) -> dict:
            return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

        def _send_file(self, path: Path, content_type: str, download: str | None = None) -> None:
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
                    self.send_header("Content-Length", "0")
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
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            self.end_headers()
            if self.command == "HEAD":
                return
            with path.open("rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def _need_studio(self):
            if studio is None:
                raise ProjectError("The studio pipeline is not running.")
            return studio

        def _from_the_app(self, what: str = "connect your AI") -> dict:
            """For routes that start a program (task 06b), or that change which program the studio runs
            (PATCH /api/settings: claude_cli_path, codex_cli_path, comfy_url, the ComfyUI folders):
            accept them only from the studio's own page, so another website open in the browser can't
            trigger them. A JSON POST only (a form or an
            image from another site can't send one without the browser asking first, and the studio
            never says yes to that), to this studio's own address (Host), from its own page (Origin and,
            when the browser sends it, Sec-Fetch-Site). Returns the JSON body."""
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                raise Forbidden("This needs a JSON request from the studio's own page.")
            host = self.headers.get("Host") or ""
            bind, port = self.server.server_address[:2]
            if not allowed_host(host, str(bind), port):
                raise Forbidden(f"Open the studio at http://localhost:{port} on this Mac to {what}.")
            if (self.headers.get("Origin") or "") != f"http://{host}":
                raise Forbidden("Refused: this request didn't come from the studio's own page.")
            site = self.headers.get("Sec-Fetch-Site")
            if site is not None and site != "same-origin":
                raise Forbidden("Refused: this request didn't come from the studio's own page.")
            return self._json_body()

        def _program(self) -> str:
            name = self._from_the_app().get("program")
            if name not in ("claude", "chatgpt"):
                raise ConnectError("program must be claude or chatgpt.")
            return name

        # -- dispatch --------------------------------------------------------
        def _dispatch(self, method: str):
            self._json_cache = None   # one handler may serve several requests on a kept-alive connection
            self._answered = False
            try:
                self._unread = max(0, int(self.headers.get("Content-Length") or 0))
            except ValueError:
                self._unread, self.close_connection = 0, True
            path = urlparse(self.path).path
            for m, pattern, name in ROUTES:
                if m != method:
                    continue
                match = pattern.match(path)
                if match:
                    try:
                        return getattr(self, name)(*match.groups())
                    except NotFound:   # a missing project, shot, candidate or reference
                        return self._error(404, "Not found.")
                    except Forbidden as e:
                        return self._error(403, str(e))
                    except (ReferenceError, ProjectError, SettingsError, ConnectError) as e:
                        return self._error(400, str(e))
                    except DirectorError as e:
                        return self._error(502, str(e))
                    except ComfyError as e:
                        return self._error(502, str(e))
                    except (BrokenPipeError, ConnectionResetError):
                        return None
                    except Exception:  # noqa: BLE001  a bug (a stray KeyError too): 500, traceback in the log
                        print(f"Error in {method} {path}:", file=sys.stderr)
                        traceback.print_exc()
                        if self._answered:
                            self.close_connection = True   # half an answer went out: don't reuse the line
                            return None
                        return self._error(500, "Something went wrong inside the studio. The log has the details.")
            if method in ("GET", "HEAD"):
                return self._static(path)
            self._error(404, "Not found.")

        def do_GET(self):
            self._dispatch("GET")

        def do_HEAD(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PATCH(self):
            self._dispatch("PATCH")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_DELETE(self):
            self._dispatch("DELETE")

        def _static(self, path: str):
            name = "index.html" if path in ("/", "") else path.lstrip("/")
            file = (STATIC_DIR / name).resolve()
            if STATIC_DIR.resolve() in file.parents and file.is_file():
                return self._send_file(file, guess_type(file.name))
            # Single-page app: unknown non-API paths fall back to index.html.
            index = STATIC_DIR / "index.html"
            if not path.startswith(("/api/", "/references/", "/projects/")) and "." not in Path(path).name and index.exists():
                return self._send_file(index, "text/html")
            self._error(404, "Not found.")

        # -- references (uploads & links) ------------------------------------
        @route("GET", r"/api/references")
        def list_refs(self):
            self._json(200, [r.to_dict() for r in refs.list()])

        @route("GET", rf"/references/{ID}/file")
        def ref_file(self, rid):
            ref = refs.get(rid)
            file = refs.path_for(ref) if ref else None
            if not file or not file.exists():
                return self._error(404, "Reference file not found.")
            self._send_file(file, ref.media_type or guess_type(file.name))

        @route("POST", r"/api/references/upload")
        def upload_ref(self):
            q = self._query()
            data = self._body(MAX_VIDEO_BYTES)
            ref = refs.add_upload(data, unquote(q.get("filename", "upload")),
                                  declared_type=self.headers.get("Content-Type", ""),
                                  notes=q.get("notes", ""), role=q.get("role", "general"))
            self._json(201, ref.to_dict())

        @route("POST", r"/api/references/link")
        def link_ref(self):
            body = self._json_body()
            ref = refs.add_link(body.get("url", ""), notes=body.get("notes", ""),
                                role=body.get("role", "general"), title=body.get("title", ""))
            self._json(201, ref.to_dict())

        @route("PATCH", rf"/api/references/{ID}")
        def patch_ref(self, rid):
            body = self._json_body()
            self._json(200, refs.update(rid, notes=body.get("notes"), role=body.get("role")).to_dict())

        @route("DELETE", rf"/api/references/{ID}")
        def delete_ref(self, rid):
            if not refs.delete(rid):
                return self._error(404, "Reference not found.")
            self._no_content()

        # -- legacy simple requests --------------------------------------------
        @route("GET", r"/api/jobs")
        def list_jobs(self):
            self._json(200, jobs.list())

        @route("POST", r"/api/jobs")
        def create_job(self):
            self._json(201, jobs.create(self._json_body()))

        # -- studio: system ----------------------------------------------------
        @route("GET", r"/api/health")
        def health(self):
            # ?refresh=1 checks the Claude CLI and the Codex CLI again now; otherwise their status is cached
            # (cli_director) and a check that is running never holds this up.
            self._json(200, self._need_studio().health(refresh=self._query().get("refresh") in ("1", "true")))

        # -- studio: connect your AI (task 06b) -----------------------------------------
        @route("GET", r"/api/ai")
        def ai_status(self):
            s = self._need_studio()
            self._json(200, s.signins.status(s.settings.all(), refresh=self._query().get("refresh") in ("1", "true")))

        @route("POST", r"/api/ai/sign-in")
        def ai_sign_in(self):
            s = self._need_studio()
            self._json(202, s.signins.start(self._program()))

        @route("POST", r"/api/ai/sign-in/cancel")
        def ai_sign_in_cancel(self):
            s = self._need_studio()
            self._json(200, s.signins.cancel(self._program()))

        @route("POST", r"/api/ai/terminal")
        def ai_terminal(self):
            s = self._need_studio()
            self._json(200, s.signins.open_terminal(self._program()))

        @route("GET", r"/api/settings")
        def get_settings(self):
            self._json(200, self._need_studio().settings.public())

        @route("PATCH", r"/api/settings")
        def patch_settings(self):
            s = self._need_studio()
            # Settings name programs and folders the studio runs (the CLI paths, ComfyUI's address and
            # folders): changed only from the studio's own page, with the same checks as signing in.
            out = s.settings.update(self._from_the_app("change its settings"))
            s._installed_cache = (0.0, None)
            self._json(200, out)

        @route("GET", r"/api/presets")
        def presets(self):
            self._json(200, {"platforms": [{"id": k, **v} for k, v in PLATFORMS.items()], "tones": list(TONES),
                             "video_types": [{"id": k, "label": v} for k, v in VIDEO_TYPES.items()],
                             "reference_roles": list(ROLES) + ["logo"], "aspect_ratios": ["16:9", "9:16", "1:1", "4:5"],
                             "director_efforts": ["low", "medium", "high", "xhigh", "max"],
                             "director_providers": ["auto", "claude_cli", "codex_cli", "claude", "offline"],
                             "director_provider_labels": {"auto": "Auto", "claude_cli": "Claude (your Claude plan)",
                                                          "codex_cli": "ChatGPT (your ChatGPT plan)",
                                                          "claude": "Claude API (API key, billed per use)",
                                                          "offline": "Offline templates (free)"},
                             "director_cli_models": list(CLI_MODELS),
                             "director_codex_efforts": [""] + list(CODEX_EFFORTS)})

        @route("GET", r"/api/models")
        def models(self):
            self._json(200, self._need_studio().models(refresh=self._query().get("refresh") == "1"))

        @route("GET", r"/api/queue")
        def queue(self):
            self._json(200, self._need_studio().queue())

        @route("POST", r"/api/comfyui/check")
        def check_comfyui(self):
            # "Check again" on "ComfyUI isn't running": ask it now; waiting work starts at once if it answers.
            self._json(200, self._need_studio().check_comfy())

        @route("POST", r"/api/queue/cancel")
        def cancel_queue(self):
            self._json(200, self._need_studio().cancel_all(self._json_body().get("project_id")))

        @route("GET", r"/api/events")
        def events(self):
            """Server-Sent Events: ``change`` events list project ids whose data changed."""
            s = self._need_studio()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.close_connection = True
            last = int(self._query().get("after") or s.projects.seq)
            try:
                self.wfile.write(f"event: hello\ndata: {json.dumps({'seq': last})}\n\n".encode())
                self.wfile.flush()
                while True:
                    seq, ids = s.projects.wait_for_events(last, timeout=15)
                    if ids:
                        payload = {"seq": seq, "project_ids": ids, "queue": s.queue()}
                        self.wfile.write(f"event: change\ndata: {json.dumps(payload)}\n\n".encode())
                    else:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last = seq
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        # -- studio: projects ------------------------------------------------------
        @route("GET", r"/api/projects")
        def list_projects(self):
            self._json(200, self._need_studio().projects.list())

        @route("POST", r"/api/projects")
        def create_project(self):
            s = self._need_studio()
            body = self._json_body()
            p = s.projects.create(body)
            if body.get("auto_concepts"):
                p = s.generate_concepts(p["id"])
            self._json(201, p)

        @route("GET", rf"/api/projects/{ID}")
        def get_project(self, pid):
            p = self._need_studio().projects.get(pid)
            if not p:
                return self._error(404, "Project not found.")
            self._json(200, p)

        @route("PATCH", rf"/api/projects/{ID}")
        def patch_project(self, pid):
            from .projects import clean_brief
            s = self._need_studio()
            body = self._json_body()

            def fn(p):
                if "name" in body:
                    p["name"] = str(body["name"] or p["name"]).strip()[:120]
                if "brief" in body:
                    p["brief"] = clean_brief(body["brief"] or {}, p["brief"])
                for k in ("image_models", "video_models"):
                    if k in body:
                        p.setdefault("options", {})[k] = body[k]
            s.projects.mutate(pid, fn)
            self._json(200, s.projects.get(pid))

        @route("DELETE", rf"/api/projects/{ID}")
        def delete_project(self, pid):
            s = self._need_studio()
            s.cancel_all(pid)
            s.stop_director(pid)      # a director call still running for it (its Claude CLI process) stops
            if not s.projects.delete(pid):
                return self._error(404, "Project not found.")
            self._no_content()

        @route("POST", rf"/api/projects/{ID}/duplicate")
        def duplicate(self, pid):
            self._json(201, self._need_studio().projects.duplicate(pid))

        @route("GET", rf"/projects/{ID}/assets/([\w.\-]+)")
        def asset(self, pid, name):
            s = self._need_studio()
            path = s.projects.asset_path(pid, name)
            if not path or not path.exists():
                return self._error(404, "File not found.")
            download = None
            if self._query().get("download") == "1":
                p = s.projects.get(pid)
                base = re.sub(r"[^\w\-]+", "_", (p or {}).get("name") or "video_studio").strip("_") or "video_studio"
                download = f"{base}_{name}"
            self._send_file(path, guess_type(path.name), download)

        @route("POST", rf"/api/projects/{ID}/concepts")
        def concepts(self, pid):
            body = self._json_body()
            self._json(202, self._need_studio().generate_concepts(pid, body.get("count")))

        @route("POST", rf"/api/projects/{ID}/concepts/custom")
        def custom_concept(self, pid):
            self._json(201, self._need_studio().add_custom_concept(pid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/concepts/{ID}/select")
        def select_concept(self, pid, cid):
            self._json(200, self._need_studio().select_concept(pid, cid))

        @route("POST", rf"/api/projects/{ID}/shots")
        def add_shot(self, pid):
            self._json(201, self._need_studio().add_shot(pid, self._json_body()))

        @route("PATCH", rf"/api/projects/{ID}/shots/{ID}")
        def patch_shot(self, pid, sid):
            self._json(200, self._need_studio().update_shot(pid, sid, self._json_body()))

        @route("DELETE", rf"/api/projects/{ID}/shots/{ID}")
        def delete_shot(self, pid, sid):
            self._json(200, self._need_studio().delete_shot(pid, sid))

        @route("POST", rf"/api/projects/{ID}/shots/{ID}/images")
        def start_images(self, pid, sid):
            self._json(202, self._need_studio().start_images(pid, sid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/shots/{ID}/images/from-reference")
        def own_image(self, pid, sid):
            self._json(201, self._need_studio().add_own_image(pid, sid, self._json_body().get("reference_id", "")))

        @route("POST", rf"/api/projects/{ID}/shots/{ID}/videos")
        def start_videos(self, pid, sid):
            self._json(202, self._need_studio().start_videos(pid, sid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/shots/{ID}/review")
        def review(self, pid, sid):
            self._json(202, self._need_studio().review(pid, sid, self._json_body().get("kind", "image")))

        @route("POST", rf"/api/projects/{ID}/shots/{ID}/unselect")
        def unselect(self, pid, sid):
            self._json(200, self._need_studio().unselect(pid, sid, self._json_body().get("kind", "video")))

        @route("POST", rf"/api/projects/{ID}/candidates/{ID}/select")
        def select(self, pid, cid):
            self._json(200, self._need_studio().select(pid, cid))

        @route("POST", rf"/api/projects/{ID}/candidates/{ID}/favorite")
        def favorite(self, pid, cid):
            self._json(200, self._need_studio().favorite(pid, cid, self._json_body().get("favorite", True)))

        @route("POST", rf"/api/projects/{ID}/candidates/{ID}/regenerate")
        def regenerate(self, pid, cid):
            self._json(202, self._need_studio().regenerate(pid, cid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/candidates/{ID}/upscale")
        def upscale(self, pid, cid):
            self._json(202, self._need_studio().upscale(pid, cid))

        @route("POST", rf"/api/projects/{ID}/candidates/{ID}/cancel")
        def cancel(self, pid, cid):
            self._json(200, self._need_studio().cancel(pid, cid))

        @route("DELETE", rf"/api/projects/{ID}/candidates/{ID}")
        def delete_candidate(self, pid, cid):
            self._json(200, self._need_studio().delete_candidate(pid, cid))

        # -- exploration round: approve several images, example clips from all of them ------
        @route("POST", rf"/api/projects/{ID}/explore")
        def explore(self, pid):
            self._json(202, self._need_studio().explore(pid, self._json_body()))

        # -- image rounds (task 06c): choose the models, then fixes or the stronger model ---------------
        @route("GET", rf"/api/projects/{ID}/images/plan")
        def image_plan(self, pid):
            self._json(200, self._need_studio().image_plan(pid))

        @route("GET", rf"/api/projects/{ID}/images/choices")
        def image_choices(self, pid):
            self._json(200, self._need_studio().image_choices(pid))

        @route("POST", rf"/api/projects/{ID}/images/fixes")
        def image_fixes(self, pid):
            self._json(202, self._need_studio().image_fixes(pid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/images/stronger")
        def stronger_images(self, pid):
            self._json(202, self._need_studio().stronger_images(pid, self._json_body()))

        # -- the things an idea needs, then scenes (task 06f) ---------------------------------------------
        @route("POST", rf"/api/projects/{ID}/things/plan")
        def plan_things(self, pid):
            self._json(202, self._need_studio().plan_things(pid))

        @route("PATCH", rf"/api/projects/{ID}/things")
        def update_things(self, pid):
            self._json(200, self._need_studio().update_things(pid, self._json_body()))

        @route("GET", rf"/api/projects/{ID}/things/pictures")
        def thing_plan(self, pid):
            q = self._query()
            models = [m for m in q.get("models", "").split(",") if m] or None
            self._json(200, self._need_studio().thing_plan(pid, models, q.get("thing_id") or None))

        @route("POST", rf"/api/projects/{ID}/things/pictures")
        def thing_pictures(self, pid):
            self._json(202, self._need_studio().start_thing_pictures(pid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/things/{ID}/photo")
        def thing_photo(self, pid, tid):
            self._json(201, self._need_studio().thing_photo(pid, tid, self._json_body().get("reference_id", "")))

        @route("POST", rf"/api/projects/{ID}/things/{ID}/approve")
        def approve_thing(self, pid, tid):
            self._json(200, self._need_studio().approve_thing(pid, tid, self._json_body().get("candidate_id")))

        @route("POST", rf"/api/projects/{ID}/things/scenes")
        def thing_scenes(self, pid):
            self._json(202, self._need_studio().start_scenes(pid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/things/whole-scene")
        def whole_scene(self, pid):
            self._json(200, self._need_studio().whole_scene(pid))

        @route("POST", rf"/api/projects/{ID}/things/back")
        def back_to_thing(self, pid):
            self._json(200, self._need_studio().back_to_thing(pid, self._json_body().get("thing_id")))

        @route("POST", rf"/api/projects/{ID}/things/skip")
        def skip_things(self, pid):
            self._json(200, self._need_studio().skip_things(pid))

        @route("GET", "/api/combine")
        def combine_status(self):
            self._json(200, self._need_studio().combine_status())

        @route("GET", rf"/api/projects/{ID}/clips/plan")
        def clip_plan(self, pid):
            q = self._query()
            body = {k: q[k] for k in ("image_ids", "clips_per_image", "quality") if q.get(k)}
            if q.get("models"):
                body["models"] = [m for m in q["models"].split(",") if m]
            self._json(200, self._need_studio().clip_plan(pid, body))

        # -- director cost: estimate before a round or a whole video, and the monthly budget ------
        @route("GET", rf"/api/projects/{ID}/director/estimate")
        def director_estimate(self, pid):
            q = self._query()
            body = {k: q[k] for k in ("step", "image_ids", "clips_per_image", "variations") if q.get(k)}
            if q.get("models"):
                body["models"] = [m for m in q["models"].split(",") if m]
            self._json(200, self._need_studio().director_estimate(pid, body))

        @route("POST", r"/api/director/estimate")
        def director_estimate_new(self):
            body = self._json_body() or {}
            if not isinstance(body.get("brief") or {}, dict):
                raise ProjectError("brief must be an object.")
            self._json(200, self._need_studio().director_estimate(None, body))

        @route("POST", rf"/api/projects/{ID}/director")
        def project_director(self, pid):
            # {"provider": "claude_cli" | "codex_cli" | "auto"}: which director this video uses from now on.
            body = self._json_body() or {}
            self._json(200, self._need_studio().set_project_director(pid, body.get("provider")))

        @route("GET", r"/api/director/budget")
        def director_budget(self):
            self._json(200, self._need_studio().settings.budget_state())

        @route("POST", rf"/api/projects/{ID}/clips")
        def start_clips(self, pid):
            self._json(202, self._need_studio().start_clips(pid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/clips/cancel")
        def cancel_clips(self, pid):
            self._json(200, self._need_studio().cancel_clips(pid))

        def _flag(self, key: str) -> bool:
            """A true/false field of the JSON body (true when left out). Anything else is refused."""
            v = self._json_body().get(key, True)
            if not isinstance(v, bool):
                raise ProjectError(f"{key} must be true or false.")
            return v

        @route("POST", rf"/api/projects/{ID}/candidates/{ID}/approve")
        def approve(self, pid, cid):
            self._json(200, self._need_studio().approve(pid, cid, self._flag("approved")))

        @route("POST", rf"/api/projects/{ID}/candidates/{ID}/reject")
        def reject(self, pid, cid):
            reason = self._json_body().get("reason")
            if reason is not None and not isinstance(reason, str):
                raise ProjectError("reason must be text.")
            self._json(200, self._need_studio().reject(pid, cid, self._flag("rejected"), reason))

        @route("POST", rf"/api/projects/{ID}/candidates/{ID}/changes")
        def changes(self, pid, cid):
            body = self._json_body()
            self._json(202, self._need_studio().request_changes(pid, cid, body.get("text", ""),
                                                                more_movement=bool(body.get("more_movement"))))

        # -- the theme of the whole video: proposed after approved images and clips, agreed by the person --
        @route("POST", rf"/api/projects/{ID}/theme")
        def propose_theme(self, pid):
            self._json(202, self._need_studio().propose_theme(pid))

        @route("PATCH", rf"/api/projects/{ID}/theme")
        def patch_theme(self, pid):
            self._json(200, self._need_studio().update_theme(pid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/theme/changes")
        def theme_changes(self, pid):
            self._json(202, self._need_studio().request_theme_changes(pid, self._json_body().get("text", "")))

        @route("POST", rf"/api/projects/{ID}/theme/approve")
        def approve_theme(self, pid):
            self._json(200, self._need_studio().approve_theme(pid, self._flag("approved")))

        # -- the rest of the video from the approved theme: one action, then progress -------------------
        @route("GET", rf"/api/projects/{ID}/build/plan")
        def build_plan(self, pid):
            q = self._query()
            body = {k: q[k] for k in ("music_reference_id", "denoise", "base_image_id") if q.get(k)}
            if "end_card" in q:   # only true or false; anything else is refused (end_card_choice)
                body["end_card"] = {"true": True, "false": False}.get(q["end_card"], q["end_card"])
            self._json(200, self._need_studio().build_plan(pid, body))

        @route("GET", rf"/api/projects/{ID}/build")
        def build_view(self, pid):
            self._json(200, self._need_studio().build_view(pid))

        @route("POST", rf"/api/projects/{ID}/build")
        def start_build(self, pid):
            self._json(202, self._need_studio().start_build(pid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/build/pause")
        def pause_build(self, pid):
            self._json(200, self._need_studio().pause_build(pid))

        @route("POST", rf"/api/projects/{ID}/build/resume")
        def resume_build(self, pid):
            self._json(202, self._need_studio().resume_build(pid))

        @route("POST", rf"/api/projects/{ID}/build/cancel")
        def cancel_build(self, pid):
            self._json(200, self._need_studio().cancel_build(pid))

        @route("POST", rf"/api/projects/{ID}/build/shots/{ID}/retry")
        def retry_build_shot(self, pid, sid):
            self._json(202, self._need_studio().retry_build_shot(pid, sid))

        @route("POST", rf"/api/projects/{ID}/build/shots/{ID}/redo")
        def redo_build_shot(self, pid, sid):
            self._json(202, self._need_studio().redo_build_shot(pid, sid, str(self._json_body().get("from") or "image")))

        @route("POST", rf"/api/projects/{ID}/copy")
        def ad_copy(self, pid):
            self._json(202, self._need_studio().ad_copy(pid))

        @route("PATCH", rf"/api/projects/{ID}/copy")
        def patch_copy(self, pid):
            self._json(200, self._need_studio().update_copy(pid, self._json_body()))

        @route("POST", rf"/api/projects/{ID}/export")
        def export(self, pid):
            self._json(202, self._need_studio().export(pid, self._json_body()))

    return Handler


# Route decorators above run once per make_handler call; keep only the first set.
def _dedupe_routes():
    seen, out = set(), []
    for r in ROUTES:
        key = (r[0], r[1].pattern)
        if key not in seen:
            seen.add(key)
            out.append(r)
    ROUTES[:] = out


def create_server(host: str, port: int, data_dir, studio: Studio | None = None,
                  start_worker: bool = True) -> ThreadingHTTPServer:
    if studio is None:
        studio = Studio(data_dir, refs=ReferenceStore(data_dir), start_worker=start_worker)
    refs = studio.refs
    jobs = JobStore(data_dir, refs)
    handler = make_handler(refs, jobs, studio)
    _dedupe_routes()
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    srv.studio = studio
    return srv


def main() -> None:
    ap = argparse.ArgumentParser(description="Run the Video Studio web app.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--mock", action="store_true", help="demo mode: placeholder outputs, no ComfyUI needed")
    ap.add_argument("--comfy-url", help="ComfyUI address (default http://127.0.0.1:8188)")
    args = ap.parse_args()
    srv = create_server(args.host, args.port, args.data_dir)
    patch = {}
    if args.mock:  # this run only: a later start without --mock is real again
        srv.studio.settings.override({"mock_mode": True})
    if args.comfy_url:
        patch["comfy_url"] = args.comfy_url
    if patch:
        srv.studio.settings.update(patch)
    h = srv.studio.health()
    print(f"Video Studio running at http://{args.host}:{srv.server_port}", flush=True)
    print(f"  ComfyUI:  {'demo mode' if h['mock_mode'] else ('connected' if h['comfyui']['ok'] else 'not reachable')}"
          f" ({h['comfyui'].get('url')})")
    print(f"  Director: {h['director'].get('summary') or h['director'].get('provider')}", flush=True)
    for key, label in (("claude_cli", "Claude CLI"), ("codex_cli", "Codex CLI")):
        cli = h["director"].get(key)
        if cli and h["director"].get("provider") != key and cli.get("message") \
                and cli["message"] not in (h["director"].get("summary") or ""):
            print(f"  {label}: {cli.get('message')}", flush=True)

    def closing(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, closing)     # closing the app stops any director call still running
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.studio.stop()


if __name__ == "__main__":
    main()
