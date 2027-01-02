#!/usr/bin/env python3
"""A real end-to-end test on this Mac: one image and one 3-second clip through the studio's own pipeline.

    .venv/bin/python scripts/real_test.py --photo ~/Pictures/test.jpg

With ComfyUI running, it:
  1. checks ComfyUI and which of the studio's models are installed (nothing is downloaded),
  2. makes one image with the fastest installed image model, or, if no image model is
     installed, uses the photo you pass with --photo,
  3. animates that image into one 3-second clip with the fastest installed video model,
  4. prints how long each step took, where the files are, and any error in plain words.

It runs in its own folder (data/real_test/) so it never touches your projects or queue, but it
reads your ComfyUI address and folders from data/settings.json. The director is the free
offline one unless you add --director (which uses your director settings: Claude through the Claude
CLI on your Claude plan, ChatGPT through the Codex CLI on your ChatGPT plan, or the API key if you
chose that, a few cents).

Options: --image-model ID / --video-model ID to choose, --seconds 3, --comfy-url URL,
--comfy-dir PATH, --models-dir PATH (paths may contain spaces: quote them).
Exit code 0 = both steps worked, 1 = a step failed, 2 = couldn't start (ComfyUI or models).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from studio import local_comfy, media  # noqa: E402
from studio.director import DirectorError, OfflineDirector, make_director  # noqa: E402
from studio.pipeline import Studio  # noqa: E402
from studio.projects import ACTIVE, find_candidate  # noqa: E402
from studio.settings import Settings  # noqa: E402

# Settings used from data/settings.json for this run (never saved into data/real_test/). The API key
# is deliberately not in this list: with --director the director is made from your main settings.
CARRY_OVER = ("comfy_url", "comfy_dir", "models_dir", "file_overrides", "director_provider", "director_model",
              "director_effort", "director_cli_model", "claude_cli_path", "director_cli_timeout_seconds",
              "director_codex_model", "director_codex_effort", "codex_cli_path")
PROMPT = ("A ceramic coffee cup on a wooden table by a sunny window, steam rising, soft morning light, "
          "shallow depth of field")
MOTION = "Slow push-in towards the cup, steam drifting upwards, gentle light flicker"

HINTS = [  # (text in the error, what it means in plain words)
    ("Can't reach ComfyUI", "ComfyUI stopped answering. Check it's still running (and hasn't crashed: see its window or log)."),
    ("isn't installed", "A model file is missing. Nothing was downloaded; see python3 scripts/models_status.py."),
    ("MPS", "The Mac's GPU backend (Metal/MPS) couldn't run part of this model. Starting ComfyUI with "
            "PYTORCH_ENABLE_MPS_FALLBACK=1 usually fixes it (scripts/start.sh does this)."),
    ("Float8", "This model file is fp8, which the Mac's GPU can't run. Use an fp16/bf16 or GGUF copy."),
    ("out of memory", "The Mac ran out of memory. Close other apps, or try a smaller model."),
    ("does not exist", "ComfyUI doesn't have a node or file this workflow needs (an add-on may be missing, or ComfyUI is older than expected)."),
    ("rejected the request", "ComfyUI refused the workflow before running it; the details above name the node."),
    ("timed out", "It took longer than the time limit. It may still be running in ComfyUI; raise --timeout to wait longer."),
]


def plain(err: str | None) -> str:
    if not err:
        return ""
    for needle, hint in HINTS:
        if needle.lower() in err.lower():
            return f"{err}\n      What it means: {hint}"
    return err


def fmt(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = float(seconds)
    return f"{seconds:.0f} s" if seconds < 90 else f"{int(seconds // 60)} min {int(seconds % 60):02d} s"


def closest_aspect(w: int, h: int) -> str:
    ratios = {"16:9": 16 / 9, "1:1": 1.0, "4:5": 0.8, "9:16": 9 / 16}
    return min(ratios, key=lambda k: abs(ratios[k] - w / max(1, h)))


def load_main_settings(data_dir: Path) -> dict:
    try:
        saved = json.loads((data_dir / "settings.json").read_text())
    except (OSError, ValueError):
        return {}
    return {k: saved[k] for k in CARRY_OVER if saved.get(k) not in (None, "")}


def wait_idle(studio: Studio, pid: str, timeout: float = 600) -> dict:
    """Wait for a director call (prompt writing) to finish; raise its error if it failed."""
    end = time.time() + timeout
    while time.time() < end:
        p = studio.projects.get(pid)
        if not p.get("busy"):
            if p.get("last_error"):
                raise RuntimeError(p["last_error"].get("message") or "The director failed.")
            return p
        time.sleep(0.2)
    raise RuntimeError("The director didn't finish writing prompts in time.")


def run_queue(studio: Studio, pid: str, kind: str, timeout: float, label: str) -> dict:
    """Run this test's queued jobs in this process, showing progress. Returns the finished candidate.

    ``process_next`` blocks while ComfyUI works, so a helper thread prints progress and cancels the
    job (which interrupts ComfyUI) if it runs past ``timeout``.
    """
    t0 = time.time()
    timed_out = threading.Event()

    def latest():
        return studio.projects.get(pid)["shots"][0][kind + "s"][-1]

    while True:
        items = studio.projects.get(pid)["shots"][0][kind + "s"]
        if items and not any(c["status"] in ACTIVE for c in items):
            c = items[-1]
            if timed_out.is_set() and c["status"] != "done":
                c = {**c, "status": "failed", "error": f"{label} timed out after {fmt(timeout)}."}
            return c
        if time.time() - t0 > timeout:  # nothing picked the job up (or it never finished)
            c = items[-1] if items else {}
            if c.get("id") and c.get("status") in ACTIVE:
                studio.cancel(pid, c["id"])
            return {**c, "status": "failed",
                    "error": f"{label} timed out after {fmt(timeout)}: the job was never picked up from the queue."}
        done = threading.Event()
        shown = {"line": ""}

        def show():
            while not done.wait(2):
                c = latest()
                if time.time() - t0 > timeout and not timed_out.is_set():
                    timed_out.set()
                    studio.cancel(pid, c["id"])
                line = f"   {label}: {c.get('stage') or c['status']} {int((c.get('progress') or 0) * 100)}%  ({fmt(time.time() - t0)})"
                if line != shown["line"]:
                    print("\r" + line.ljust(70), end="", flush=True)
                    shown["line"] = line
        th = threading.Thread(target=show, daemon=True)
        th.start()
        try:
            ran = studio.process_next()
        finally:
            done.set()
            th.join()
            if shown["line"]:
                print()
        if not ran:
            time.sleep(0.2)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--photo", help="a photo to animate if no image model is installed (JPG, PNG, HEIC...)")
    ap.add_argument("--use-photo", action="store_true", help="use --photo even if an image model is installed")
    ap.add_argument("--image-model", help="image model id (default: fastest installed)")
    ap.add_argument("--video-model", help="video model id (default: fastest installed)")
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--aspect", choices=["16:9", "9:16", "1:1", "4:5"],
                    help="default: from the photo's shape if you pass one, else 16:9")
    ap.add_argument("--prompt", default=PROMPT)
    ap.add_argument("--comfy-url")
    ap.add_argument("--comfy-dir")
    ap.add_argument("--models-dir")
    ap.add_argument("--director", action="store_true", help="use your director (Claude or ChatGPT) instead of the free offline one")
    ap.add_argument("--timeout", type=float, default=45 * 60, help="per step, in seconds (default 45 min)")
    ap.add_argument("--data-dir", default=str(REPO / "data"), help="where your studio settings are (default ./data)")
    args = ap.parse_args(argv)

    main_data = Path(args.data_dir).expanduser()
    test_dir = main_data / "real_test"
    test_dir.mkdir(parents=True, exist_ok=True)
    live = load_main_settings(main_data)
    live.update({"mock_mode": False, "clip_seconds": args.seconds, "auto_review": False,
                 "only_installed_models": True})
    if args.comfy_url:
        live["comfy_url"] = args.comfy_url
    if args.comfy_dir:
        live["comfy_dir"] = str(Path(args.comfy_dir).expanduser())
    if args.models_dir:
        live["models_dir"] = str(Path(args.models_dir).expanduser())

    if args.director:
        try:  # from your main settings, so the API key is never copied into data/real_test/
            director = make_director(Settings(main_data).all(), wait=True)
        except DirectorError as e:
            print(f"Couldn't use the director: {e}")
            return 2
    else:
        director = OfflineDirector()
    studio = Studio(test_dir, director=director, start_worker=False)
    studio._queue.clear()  # never resume leftovers from an earlier, interrupted test run
    studio.settings.override(live)  # this run only; nothing is saved
    report = {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "steps": [], "ok": False}
    print("Video Studio real test (1 image + 1 clip). Nothing will be downloaded.\n")

    # 1. ComfyUI + models --------------------------------------------------------------
    t = time.time()
    h = studio.backend.health()
    if not h.get("ok") and not args.comfy_url:
        # The ComfyUI desktop app listens on 8000, a git checkout on 8188: try the other one too.
        _, url = local_comfy.find_running(live.get("comfy_url") or "http://127.0.0.1:8188")
        if url:
            live["comfy_url"] = url
            studio.settings.override({"comfy_url": url})
            h = studio.backend.health()
    if not h.get("ok"):
        print(f"ComfyUI isn't answering at {live.get('comfy_url') or 'http://127.0.0.1:8188'}.")
        print("  Start it the way you usually do (or ./scripts/start.sh), wait until it says it's ready, then run this again.")
        print("  If it runs on another address, add --comfy-url http://127.0.0.1:PORT")
        return 2
    print(f"ComfyUI: {h['url']}  version {h.get('comfyui_version') or '?'}  device {h.get('device') or '?'}"
          f"  memory {h.get('ram_total_gb') or '?'} GB")
    models = studio.models(refresh=True)
    info = models["install"]
    if info.get("comfy_install"):
        print(f"Install: {info['comfy_install']}  ({info.get('comfy_install_why')})")
    elif info.get("ambiguous_installs"):
        print("Install: several ComfyUI folders found; reading the file list from the running ComfyUI itself.")
    print(f"Installed studio models: {', '.join(info['installed']) or 'none'}")
    report["comfyui"] = h
    report["installed_models"] = info["installed"]

    def pick(kind, wanted):
        items = {m["id"]: m for m in models[kind]}
        if wanted:
            m = items.get(wanted)
            if not m:
                raise SystemExit(f"Unknown {kind} model '{wanted}'. Choose from: {', '.join(items)}")
            if not m["installed"]:
                print(f"\n{m['name']} isn't installed:")
                for f in m["missing_files"]:
                    print(f"  - {f['folder']}/{f['name']} (~{f.get('size_gb', '?')} GB)")
                raise SystemExit(2)
            return m
        ok = [m for m in models[kind] if m["installed"]]
        return min(ok, key=lambda m: m.get("avg_seconds") or m.get("est_seconds") or 1e9) if ok else None

    if args.use_photo and not args.photo:
        raise SystemExit("--use-photo needs --photo \"/path/to/photo.jpg\".")
    image_model = None if args.use_photo else pick("image", args.image_model)
    video_model = pick("video", args.video_model)
    photo = Path(args.photo).expanduser() if args.photo else None
    if video_model is None:
        print("\n" + studio.no_models_message("video"))
        return 2
    if image_model is None and photo is None:
        print("\n" + studio.no_models_message("image"))
        print('\nRun again with a photo to animate instead:  python3 scripts/real_test.py --photo "/path/to/photo.jpg"')
        return 2
    if photo is not None and not photo.is_file():
        print(f"Photo not found: {photo}")
        return 2
    report["steps"].append({"step": "check", "seconds": round(time.time() - t, 1)})
    use_photo = photo is not None and (image_model is None or args.use_photo)
    photo_data = None
    if use_photo:
        photo_data = photo.read_bytes()
        if photo.suffix.lower() in (".heic", ".heif", ".avif", ".tif", ".tiff") or len(photo_data) > 15_000_000:
            conv = media.to_jpeg_for_vision(photo, max_edge=2048)  # ComfyUI can't read HEIC; sips converts it
            if not conv:
                print("Couldn't convert that photo to JPEG (needs macOS 'sips'). Use a JPG or PNG instead.")
                return 2
            photo_data = conv[0]
    if not args.aspect:
        size = media.image_size(photo_data[:65536]) if photo_data else None
        args.aspect = closest_aspect(*size) if size else "16:9"

    def uses(m):
        subs = ", ".join(f"your {s['using']} for {s['wanted']}" for s in m.get("substitutes", []))
        return f"{m['name']} ({m['id']})" + (f", using {subs}" if subs else "")

    def notes(m):
        return "".join(f"\n  note: {s['warning']}" for s in m.get("substitutes", []) if s.get("warning"))

    # 2. project + image -----------------------------------------------------------------
    p = studio.projects.create({"name": f"Real test {time.strftime('%Y-%m-%d %H:%M')}",
                                "brief": {"description": args.prompt, "aspect_ratio": args.aspect,
                                          "duration_seconds": args.seconds, "video_type": "social"}})
    pid = p["id"]
    p = studio.select_concept(pid, studio.add_custom_concept(pid, {"title": "Real test", "logline": args.prompt,
                                                                  "shots": [{"description": args.prompt, "camera": "static"}]})
                              ["concepts"][0]["id"])
    sid = p["shots"][0]["id"]
    failed = False
    image = None
    t = time.time()
    if use_photo:
        print(f"\n[1/2] Image: using your photo {photo}" + (" (no image model installed)" if image_model is None else ""))
        data = photo_data
        ref = studio.refs.add_upload(data, photo.stem + ".jpg" if data[:2] == b"\xff\xd8" else photo.name,
                                     notes="real test photo", role="subject")
        p = studio.add_own_image(pid, sid, ref.id)
        image = p["shots"][0]["images"][-1]
        report["steps"].append({"step": "image", "source": "photo", "photo": str(photo), "seconds": 0})
    else:
        print(f"\n[1/2] Image: {uses(image_model)}  (usually ~{fmt(image_model.get('avg_seconds'))})"
              + notes(image_model))
        try:
            studio.start_images(pid, sid, {"models": [image_model["id"]], "variations": 1})
            wait_idle(studio, pid)
            image = run_queue(studio, pid, "image", args.timeout, "image")
        except RuntimeError as e:
            image = {"status": "failed", "error": str(e)}
        step = {"step": "image", "model": image_model["id"], "status": image["status"],
                "seconds": image.get("elapsed_seconds") or round(time.time() - t, 1), "error": image.get("error")}
        report["steps"].append(step)
        if image["status"] != "done":
            failed = True
            print(f"  FAILED after {fmt(step['seconds'])}: {plain(image.get('error'))}")
        else:
            print(f"  done in {fmt(step['seconds'])}")

    if image and image.get("status") == "done":
        path = studio.projects.asset_path(pid, image["file"])
        print(f"  file: {path}  ({image.get('width')}x{image.get('height')})")
        report["steps"][-1]["file"] = str(path)
        studio.select(pid, image["id"])

        # 3. clip ------------------------------------------------------------------------
        t = time.time()
        print(f"\n[2/2] {args.seconds:g}-second clip: {uses(video_model)}  (usually ~{fmt(video_model.get('avg_seconds'))})"
              + notes(video_model))
        try:
            studio.start_videos(pid, sid, {"models": [video_model["id"]],
                                           "prompts": {video_model["id"]: {"prompt": MOTION, "negative_prompt": ""}}})
            clip = run_queue(studio, pid, "video", args.timeout, "clip")
        except RuntimeError as e:
            clip = {"status": "failed", "error": str(e)}
        step = {"step": "clip", "model": video_model["id"], "status": clip["status"],
                "seconds": clip.get("elapsed_seconds") or round(time.time() - t, 1), "error": clip.get("error")}
        report["steps"].append(step)
        if clip["status"] == "done":
            path = studio.projects.asset_path(pid, clip["file"])
            step["file"] = str(path)
            print(f"  done in {fmt(step['seconds'])}")
            print(f"  file: {path}  ({clip.get('width')}x{clip.get('height')}, {clip.get('duration')} s at {clip.get('fps')} fps)")
        else:
            failed = True
            print(f"  FAILED after {fmt(step['seconds'])}: {plain(clip.get('error'))}")
    else:
        print("\n[2/2] Clip: skipped, because there's no image to animate.")

    # 4. summary ------------------------------------------------------------------------------
    report["ok"] = not failed
    report["project_dir"] = str(studio.projects.root / pid)
    out = test_dir / "last_report.json"
    out.write_text(json.dumps(report, indent=2, default=str))
    print("\nSummary")
    for s in report["steps"]:
        if s["step"] == "check":
            continue
        what = s.get("model") or s.get("source")
        status = s.get("status", "done")
        print(f"  {s['step']:<6} {what:<28} {status:<7} {fmt(s.get('seconds')):>12}  {s.get('file') or ''}")
    print(f"\nFiles:  {report['project_dir']}")
    print(f"Report: {out}")
    if shutil.which("open") and not failed:
        print(f'Watch it:  open "{report["steps"][-1].get("file")}"')
    print("\nResult: " + ("it worked." if not failed else "something failed; the reason is above."))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
