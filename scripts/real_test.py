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

Choosing the LTX-Video settings (--sweep): several clips from the same image, the same seed and the
same motion prompt, one per start-image strength and LTXVPreprocess compression, with the time and the
measured movement of each (0-255: how far the frames get from the first; the nearly still clips
measured about 1.5, a walking fox about 48). Only what you start runs, one clip after another:

    .venv/bin/python scripts/real_test.py --use-photo --photo "/path/to/approved.png" \
        --video-model ltxv_2b --seed 1234 --sweep 1.0:0,1.0:35,0.6:0,0.15:0 \
        --motion "A red fox walks steadily forward through fresh snow..."

Each item is strength:compression (compression 0 = off; it is used only when your ComfyUI has the
LTXVPreprocess node). Put the best values into Settings as model_params, e.g.
{"ltxv_2b": {"strength": 1.0, "img_compression": 0}}.

The stronger model, LTX 2.5 (heavy: 25 to 80 minutes for a 5 s clip on an M1 Max), runs only when you
name it. One real 3-second clip from your photo, at full quality (--quality preview stops after the
first stage, at half size, in about a third of the time):

    .venv/bin/python scripts/real_test.py --use-photo --photo "/path/to/photo.jpg" --video-model ltx25_22b --quality full

Timing the image models (--time-images): pictures on each installed image model, one model after another,
from the same idea (by default "A person eating the juiciest burger you've ever seen", the picture the
SDXL models got wrong), so you can compare them side by side. Each time is saved into data/model_stats.json,
so the app's model chooser shows measured times and knows which models are quick on this Mac. A model's
first picture includes loading it from disk, so each model makes two: the first is saved as a cold time
(shown as the extra time a first picture takes, never used for quick or stronger) and the second, warm one
is its time per picture. --one-picture makes only the first. A model freed after every picture (Qwen-Image
2512) loads each time, so it makes one and that time is its real one:

    .venv/bin/python scripts/real_test.py --time-images
    .venv/bin/python scripts/real_test.py --time-images --models z_image_turbo,flux2_klein_4b --prompt "..."

Stronger (slow) models such as Qwen-Image 2512 are included when installed; the script says how long the
whole run should take before it starts. It writes compare.html next to the pictures.

Before it starts, the studio asks ComfyUI to free its memory and checks the free memory ComfyUI reports
(about 32 GB is needed); with too little it stops with a plain message and never restarts ComfyUI. The
clip step's own limit is then the model's time limit (3 hours) plus 10 minutes, unless --timeout says.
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
from studio import local_comfy, media, motion, workflows  # noqa: E402
from studio.director import DirectorError, OfflineDirector, make_director  # noqa: E402
from studio.pipeline import Studio  # noqa: E402
from studio.projects import ACTIVE, find_candidate  # noqa: E402
from studio.settings import Settings  # noqa: E402
from studio.tiers import image_tier  # noqa: E402

# Settings used from data/settings.json for this run (never saved into data/real_test/). The API key
# is deliberately not in this list: with --director the director is made from your main settings.
CARRY_OVER = ("comfy_url", "comfy_dir", "models_dir", "file_overrides", "director_provider", "director_model",
              "director_effort", "director_cli_model", "claude_cli_path", "director_cli_timeout_seconds",
              "director_codex_model", "director_codex_effort", "codex_cli_path")
PROMPT = ("A ceramic coffee cup on a wooden table by a sunny window, steam rising, soft morning light, "
          "shallow depth of field")
BURGER = "A person eating the juiciest burger you've ever seen"
MOTION = ("Steam rises and curls steadily from the coffee cup from the first moment to the last while the "
          "camera pushes in towards it and the morning light moves across the wooden table. Natural speed.")

HINTS = [  # (text in the error, what it means in plain words)
    ("Can't reach ComfyUI", "ComfyUI stopped answering. Check it's still running (and hasn't crashed: see its window or log)."),
    ("isn't installed", "A model file is missing. Nothing was downloaded; see python3 scripts/models_status.py."),
    ("MPS", "The Mac's GPU backend (Metal/MPS) couldn't run part of this model. Starting ComfyUI with "
            "PYTORCH_ENABLE_MPS_FALLBACK=1 usually fixes it (scripts/start.sh does this)."),
    ("Float8", "This model file is fp8, which the Mac's GPU can't run. Use an fp16/bf16 or GGUF copy."),
    ("Not enough free memory", "ComfyUI is holding memory from an earlier job, or other apps use it. Quit ComfyUI "
                               "and start it again yourself, then run this again."),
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


def add_clip(studio: Studio, pid: str, sid: str, image_id: str, model_id: str, prompt: str, negative: str,
             seed: int | None, params: dict | None, quality: str | None = None) -> None:
    """Queue one clip of the test with this prompt, seed and (for --sweep) LTX-Video values."""
    from studio.projects import new_candidate
    ids = []

    def fn(p):
        s = next(x for x in p["shots"] if x["id"] == sid)
        extra = {"params": workflows.clean_params(params)} if params else {}
        if quality:
            extra["quality"] = quality
        c = new_candidate("video", model_id, prompt, negative, seed, source_image_id=image_id, motion_intensity="medium",
                          **extra)
        s["videos"].append(c)
        ids.append(c["id"])
    studio.projects.mutate(pid, fn)
    studio._enqueue(pid, ids)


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


def parse_sweep(text: str) -> list[dict]:
    """"1.0:0,1.0:35,0.15" -> [{"strength": 1.0, "img_compression": 0}, ...] (compression defaults to 0)."""
    out = []
    for item in [x.strip() for x in str(text or "").split(",") if x.strip()]:
        strength, _, comp = item.partition(":")
        try:
            s, c = float(strength), int(comp or 0)
        except ValueError:
            raise ValueError(f"'{item}' isn't strength:compression, e.g. 1.0:35") from None
        lo, hi, _ = workflows.TUNABLE["strength"]
        clo, chi, _ = workflows.TUNABLE["img_compression"]
        if not (lo <= s <= hi and clo <= c <= chi):
            raise ValueError(f"'{item}': strength must be {lo}-{hi} and compression {clo}-{chi}.")
        out.append({"strength": s, "img_compression": c})
    if not out:
        raise ValueError("Give at least one strength:compression, e.g. --sweep 1.0:0,0.15:0")
    return out


def movement_words(m: dict | None) -> str:
    if not m:
        return "not measured (needs ffmpeg)"
    label = " (barely moves)" if m["movement"] < motion.THRESHOLDS["still_below"] else ""
    return f"{m['movement']:.1f} of 255, first to last {m['first_to_last']:.1f}{label}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--photo", help="a photo to animate if no image model is installed (JPG, PNG, HEIC...)")
    ap.add_argument("--use-photo", action="store_true", help="use --photo even if an image model is installed")
    ap.add_argument("--image-model", help="image model id (default: fastest installed)")
    ap.add_argument("--video-model", help="video model id (default: fastest installed)")
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--aspect", choices=["16:9", "9:16", "1:1", "4:5"],
                    help="default: from the photo's shape if you pass one, else 16:9")
    ap.add_argument("--prompt", default=None, help="the picture's idea (default: a coffee cup; for --time-images "
                                                   "the burger idea)")
    ap.add_argument("--time-images", action="store_true",
                    help="time images on each installed image model, one after another, and save the times: a "
                         "first one (with loading the model) and a second, warm one")
    ap.add_argument("--one-picture", action="store_true",
                    help="with --time-images: only the first picture per model. It includes loading the model, "
                         "so it is saved as a first (cold) time and doesn't decide quick or stronger")
    ap.add_argument("--models", help="with --time-images: only these image model ids, comma-separated")
    ap.add_argument("--motion", default=MOTION, help="the motion prompt for the clip(s)")
    ap.add_argument("--negative", default=workflows.DEFAULT_VIDEO_NEGATIVE, help="the clip's negative prompt")
    ap.add_argument("--seed", type=int, default=None, help="the clip's seed (the same for every --sweep clip)")
    ap.add_argument("--sweep", help="several clips with different LTX-Video settings, e.g. 1.0:0,1.0:35,0.15:0 "
                                    "(strength:compression each); same image, seed and prompt")
    ap.add_argument("--comfy-url")
    ap.add_argument("--comfy-dir")
    ap.add_argument("--models-dir")
    ap.add_argument("--director", action="store_true", help="use your director (Claude or ChatGPT) instead of the free offline one")
    ap.add_argument("--quality", choices=list(workflows.QUALITIES),
                    help="for LTX 2.5: full (both stages, the default) or preview (first stage only, half size)")
    ap.add_argument("--timeout", type=float, default=None,
                    help="per step, in seconds (default 45 min; for a heavy model its own limit plus 10 min)")
    ap.add_argument("--data-dir", default=str(REPO / "data"), help="where your studio settings are (default ./data)")
    args = ap.parse_args(argv)
    if args.prompt is None:
        args.prompt = BURGER if args.time_images else PROMPT
    try:
        sweep = parse_sweep(args.sweep) if args.sweep else None
    except ValueError as e:
        raise SystemExit(f"--sweep: {e}")
    if sweep and args.seed is None:
        args.seed = 1234     # one seed for every clip, so only the settings differ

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
    what = f"1 image + {len(sweep)} clips with different settings" if sweep else "1 image + 1 clip"
    print(f"Video Studio real test ({what}). Nothing will be downloaded.\n")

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
        ok = [m for m in models[kind] if m["installed"] and m.get("tier") != "heavy"]   # heavy: only when named
        return min(ok, key=lambda m: m.get("avg_seconds") or m.get("est_seconds") or 1e9) if ok else None

    if args.time_images:
        return time_images(studio, models, args, main_data, test_dir, report)

    if args.use_photo and not args.photo:
        raise SystemExit("--use-photo needs --photo \"/path/to/photo.jpg\".")
    image_model = None if args.use_photo else pick("image", args.image_model)
    video_model = pick("video", args.video_model)
    photo = Path(args.photo).expanduser() if args.photo else None
    if video_model is None:
        print("\n" + studio.no_models_message("video"))
        return 2
    quality = workflows.clip_quality(video_model, args.quality) if video_model.get("qualities") else None
    if args.quality and not quality:
        print(f"Note: {video_model['name']} has no qualities; --quality is ignored.")
    clip_timeout = args.timeout or (float(video_model.get("time_limit_seconds") or 0) + 600
                                    if video_model.get("time_limit_seconds") else 45 * 60)
    args.timeout = args.timeout or 45 * 60
    if video_model.get("tier") == "heavy":
        q = studio.quality_info(video_model).get(quality) if quality else None
        secs = workflows.clip_seconds_for(video_model, args.seconds)
        when = (f"about {fmt(q['eta_seconds'])}" + (f" (rough, not timed on this Mac yet: {fmt(q['range_seconds'][0])} "
                f"to {fmt(q['range_seconds'][1])})" if q.get("range_seconds") else " (measured on this Mac)")) if q else \
            f"about {fmt(video_model.get('avg_seconds'))}"
        print(f"\n{video_model['name']} is a heavy model: one {secs:g}-second "
              f"{'preview' if quality == 'preview' else 'full-quality'} clip takes {when}.")
        if secs < args.seconds:
            print(f"  It makes at most {video_model['max_seconds']:g} seconds (6 seconds ran out of memory), so the "
                  f"clip is {secs:g} seconds.")
        if video_model.get("min_free_gb"):
            print(f"  It needs about {video_model['min_free_gb']:g} GB free: ComfyUI is asked to free memory first.")
        if video_model.get("license"):
            print(f"  Licence: {video_model['license']}.")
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

        # 3. clip(s) -----------------------------------------------------------------------
        if sweep and video_model.get("family") not in ("ltxv", "ltx25"):
            print(f"\nNote: strength and compression are LTX-Video settings; {video_model['name']} ignores them.")
        runs = sweep or [None]
        for i, params in enumerate(runs, 1):
            t = time.time()
            head = f"[2/2] {args.seconds:g}-second clip" if not sweep else \
                f"[clip {i}/{len(runs)}] strength {params['strength']:g}, compression " + \
                (f"{params['img_compression']}" if params["img_compression"] else "off")
            print(f"\n{head}: {uses(video_model)}" + (f", {quality}" if quality else "")
                  + f"  (usually ~{fmt(studio.eta_seconds(video_model['id'], quality))})" + notes(video_model))
            try:
                add_clip(studio, pid, sid, image["id"], video_model["id"], args.motion, args.negative, args.seed, params,
                         quality)
                clip = run_queue(studio, pid, "video", clip_timeout, "clip")
            except RuntimeError as e:
                clip = {"status": "failed", "error": str(e)}
            step = {"step": "clip", "model": video_model["id"], "status": clip["status"], "quality": quality,
                    "seconds": clip.get("elapsed_seconds") or round(time.time() - t, 1), "error": clip.get("error"),
                    "seed": clip.get("seed"), "params": clip.get("params_used") or params}
            report["steps"].append(step)
            if clip["status"] == "done":
                path = studio.projects.asset_path(pid, clip["file"])
                step["file"] = str(path)
                step["movement"] = motion.measure(path)
                print(f"  done in {fmt(step['seconds'])}")
                print(f"  file: {path}  ({clip.get('width')}x{clip.get('height')}, {clip.get('duration')} s at {clip.get('fps')} fps)")
                print(f"  movement: {movement_words(step['movement'])}")
                if clip.get("params_note"):
                    print(f"  note: {clip['params_note']}")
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
    if sweep:
        print(f"\nSettings compared (same image, seed {args.seed} and prompt):")
        print(f"  {'strength':>8} {'compression':>11} {'time':>12}  movement")
        for s in [x for x in report["steps"] if x["step"] == "clip"]:
            pr = s.get("params") or {}
            comp = pr.get("img_compression") or 0
            print(f"  {pr.get('strength', 1.0):>8g} {(str(comp) if comp else 'off'):>11} {fmt(s.get('seconds')):>12}  "
                  + (movement_words(s.get("movement")) if s.get("status") == "done" else s.get("status", "")))
        print("  Watch them side by side before choosing: the most movement isn't always the best (a low strength "
              "can drift from the approved picture).")
    print(f"\nFiles:  {report['project_dir']}")
    print(f"Report: {out}")
    if shutil.which("open") and not failed:
        print(f'Watch it:  open "{report["steps"][-1].get("file")}"')
    print("\nResult: " + ("it worked." if not failed else "something failed; the reason is above."))
    return 0 if not failed else 1


def time_images(studio: Studio, models: dict, args, main_data: Path, test_dir: Path, report: dict) -> int:
    """--time-images: one picture from the same idea on each installed image model, in turn. Each time goes
    into the main data folder's model_stats.json (what the app reads), and compare.html shows them side by side."""
    wanted = [x.strip() for x in (args.models or "").split(",") if x.strip()]
    known = {m["id"]: m for m in models["image"]}
    unknown = [x for x in wanted if x not in known]
    if unknown:
        raise SystemExit(f"Unknown image model(s): {', '.join(unknown)}. Choose from: {', '.join(known)}")
    chosen = [known[x] for x in wanted] if wanted else [m for m in models["image"] if m["installed"]]
    missing = [m for m in chosen if not m["installed"]]
    for m in missing:
        print(f"{m['name']} isn't installed, so it's skipped. Nothing was downloaded.")
    chosen = [m for m in chosen if m["installed"]]
    if not chosen:
        print("\n" + studio.no_models_message("image"))
        return 2
    # Quick ones first, so a slow model at the end doesn't hold up the comparison.
    chosen.sort(key=lambda m: (studio.is_heavy_model(m), studio.image_time(m)["eta_seconds"] or 0))
    main_settings = Settings(main_data)
    limit = studio.heavy_image_limit()
    total = sum(studio.round_seconds([m], 1 if args.one_picture or m.get("free_after") else 2) for m in chosen)
    aspect = args.aspect or "1:1"
    print(f"\nTiming {len(chosen)} image model{'s' if len(chosen) != 1 else ''}, "
          f"{'one picture each' if args.one_picture else 'a first and a warm picture each'}, {aspect}:")
    print(f'  idea: "{args.prompt}"')
    for m in chosen:
        t = studio.image_time(m)
        print(f"  - {m['name']:<28} about {fmt(t['eta_seconds'])}" + ("" if t["timed"] else "  (not timed on this Mac yet)"))
    print(f"  About {fmt(total)} in all. Quick means under {fmt(limit)} a picture (Settings: heavy_image_seconds).")

    p = studio.projects.create({"name": f"Image models {time.strftime('%Y-%m-%d %H:%M')}",
                                "brief": {"description": args.prompt, "aspect_ratio": aspect,
                                          "duration_seconds": args.seconds, "video_type": "social"}})
    pid = p["id"]
    p = studio.select_concept(pid, studio.add_custom_concept(pid, {"title": "Image models", "logline": args.prompt,
                                                                  "shots": [{"description": args.prompt, "camera": "static"}]})
                              ["concepts"][0]["id"])
    sid = p["shots"][0]["id"]
    rows, failed = [], False
    for i, m in enumerate(chosen, 1):
        # Two pictures: the first loads the model (cold), the second shows its time per picture (warm).
        pictures = 1 if args.one_picture or m.get("free_after") else 2
        timeout = (args.timeout or float(m.get("time_limit_seconds") or 45 * 60) + 600) * pictures
        print(f"\n[{i}/{len(chosen)}] {m['name']} ({m['id']})"
              + (", a first picture then a warm one" if pictures == 2 else ""))
        t0 = time.time()
        made = []
        try:
            studio.start_images(pid, sid, {"models": [m["id"]], "variations": pictures})
            wait_idle(studio, pid)
            c = run_queue(studio, pid, "image", timeout, m["name"])
            made = [x for x in studio.projects.get(pid)["shots"][0]["images"]
                    if x.get("model_id") == m["id"] and x["status"] == "done"]
        except (RuntimeError, ValueError) as e:
            c = {"status": "failed", "error": str(e)}
        row = {"model": m["id"], "name": m["name"], "status": "done" if made else c.get("status"),
               "error": None if made else c.get("error"),
               "seconds": c.get("elapsed_seconds") or round(time.time() - t0, 1), "prompt": c.get("prompt")}
        if made:
            first = made[0]
            row["file"] = str(studio.projects.asset_path(pid, first["file"]))
            row["size"] = f"{first.get('width')}x{first.get('height')}"
            for x in made:   # the same rule as the app: a cold time is kept apart and never decides the tier
                main_settings.record_time(Studio.stats_key(m, m["id"], None), float(x["elapsed_seconds"]),
                                          cold=bool(x.get("cold_start")))
            warm = [x["elapsed_seconds"] for x in made if not x.get("cold_start")]
            cold = [x["elapsed_seconds"] for x in made if x.get("cold_start")]
            row["first_seconds"] = cold[0] if cold else None
            row["seconds"] = warm[-1] if warm else made[-1]["elapsed_seconds"]
            row["cold_only"] = not warm
            if warm:
                row["tier"] = image_tier(row["seconds"], limit)
                print(f"  done: {fmt(row['seconds'])} a picture"
                      + (f" (the first, with loading the model, {fmt(row['first_seconds'])})" if cold else "")
                      + f": {'quick' if row['tier'] == 'quick' else 'stronger (slow)'} on this Mac. Saved for the app.")
            else:
                print(f"  done in {fmt(row['seconds'])}, with loading the model. Saved for the app as a first "
                      f"picture's time; it doesn't decide quick or stronger (time a second picture without "
                      f"--one-picture for that).")
            if c.get("status") != "done":
                failed = True
                print(f"  The second picture FAILED: {plain(c.get('error'))}")
        else:
            failed = True
            print(f"  FAILED after {fmt(row['seconds'])}: {plain(row['error'])}")
        rows.append(row)
        report["steps"].append({"step": "image", **row})

    page = studio.projects.root / pid / "compare.html"
    page.write_text(compare_html(args.prompt, rows))
    report["ok"] = not failed
    report["project_dir"] = str(studio.projects.root / pid)
    out = test_dir / "last_report.json"
    out.write_text(json.dumps(report, indent=2, default=str))
    print("\nSide by side")
    print(f"  {'model':<28} {'time':>12}  {'':<16} file")
    for r in rows:
        kind = {"quick": "quick", "heavy": "stronger (slow)"}.get(r.get("tier"),
                                                                 "first only" if r.get("cold_only") else r["status"])
        print(f"  {r['name']:<28} {fmt(r['seconds']):>12}  {kind:<16} {r.get('file') or ''}")
    print(f"\nTimes saved to {main_settings.stats_path} (the app uses them from now on).")
    print(f"Compare:  {page}")
    if shutil.which("open"):
        print(f'  open "{page}"')
    print("\nResult: " + ("every model made its picture." if not failed else "something failed; the reason is above."))
    return 0 if not failed else 1


def compare_html(idea: str, rows: list[dict]) -> str:
    """A plain page with each model's picture, time and prompt side by side."""
    from html import escape
    cards = []
    for r in rows:
        img = (f'<img src="assets/{escape(Path(r["file"]).name)}" alt="{escape(r["name"])}">' if r.get("file")
               else f'<p class="err">{escape(r.get("error") or "Failed")}</p>')
        first = (f' (first picture {escape(fmt(r["first_seconds"]))}, with loading the model)'
                 if r.get("first_seconds") and not r.get("cold_only") else
                 " (with loading the model)" if r.get("cold_only") else "")
        cards.append(f'<figure>{img}<figcaption><b>{escape(r["name"])}</b> · {escape(fmt(r["seconds"]))}{first}'
                     f'{" · " + escape(r["size"]) if r.get("size") else ""}<br><small>{escape(r.get("prompt") or "")}'
                     f'</small></figcaption></figure>')
    return ("<!doctype html><meta charset=utf-8><title>Image models compared</title><style>"
            "body{font:15px system-ui;margin:24px;background:#fff;color:#111}"
            "main{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:16px}"
            "img{width:100%;border-radius:8px}figure{margin:0}small{color:#666}.err{color:#b00}"
            f"</style><h1>{escape(idea)}</h1><main>{''.join(cards)}</main>")


if __name__ == "__main__":
    sys.exit(main())
