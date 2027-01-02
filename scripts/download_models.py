#!/usr/bin/env python3
"""Download the model files the studio uses into a ComfyUI install.

    python3 scripts/download_models.py --list
    python3 scripts/download_models.py --preset starter          # ~30 GB, quickest way to try everything
    python3 scripts/download_models.py --preset recommended      # the default models but Qwen-Image (~130 GB)
    python3 scripts/download_models.py --models flux_schnell wan22_ti2v_5b
    python3 scripts/download_models.py --preset all --dry-run
    python3 scripts/download_models.py --models z_image_turbo flux2_klein_4b --yes   # no question

Nothing is downloaded unless you name models or a preset, and it asks first: it lists each file
with its size and the total, checks the free disk space, then waits for "y" (``--yes`` skips the
question). Files go to your
existing ComfyUI's models folder (found automatically, or ``--models-dir``);
files you already have, even under another name, are skipped, and so are
files already in the folder that ComfyUI hasn't loaded yet (restart ComfyUI). Downloads
resume if interrupted. Gated repos (Stable Video Diffusion) need a Hugging Face
token: accept the licence on the model page, then ``export HF_TOKEN=hf_...``.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

PRESETS = {
    "starter": ["dreamshaper_xl_lightning", "juggernaut_xl", "ltxv_2b_distilled", "ultrasharp_4x"],   # ~30 GB
    "recommended": None,  # every model marked default, except those below (~130 GB)
    "all": "all",         # ~230 GB
}
# Default models the "recommended" preset leaves out, and why (each can still be added with --models).
NOT_RECOMMENDED = {
    "qwen_image_2512": "Qwen-Image 2512 is 40 GB and hasn't been tested on a Mac yet; add it when you want the "
                       "stronger image model: --models qwen_image_2512",
}


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def download(url: str, dest: Path, token: str | None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    have = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": "video-studio-downloader"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code == 416:  # already complete
            part.replace(dest)
            return
        if e.code in (401, 403):
            raise SystemExit(f"\n  {dest.name} is gated. Accept its licence on Hugging Face and set HF_TOKEN.\n  {url}")
        raise
    with resp:
        if have and resp.status != 206:
            have = 0  # server ignored Range; start over
        total = have + int(resp.headers.get("Content-Length") or 0)
        mode = "ab" if have else "wb"
        start, done = time.time(), have
        with part.open(mode) as f:
            while True:
                chunk = resp.read(4 * 1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                rate = (done - have) / max(1e-6, time.time() - start)
                pct = f"{done / total * 100:5.1f}%" if total else ""
                print(f"\r  {dest.name}: {pct} {human(done)} / {human(total)}  {human(rate)}/s   ", end="", flush=True)
    print()
    part.replace(dest)


def preset_ids(reg, name: str) -> list[str]:
    """The model ids of a preset: starter's list, every model (all), or the default models minus
    NOT_RECOMMENDED (recommended)."""
    preset = PRESETS[name]
    if preset == "all":
        return [m["id"] for m in reg.list()]
    if preset is None:
        return [m["id"] for m in reg.list() if m.get("default") and m["id"] not in NOT_RECOMMENDED]
    return list(preset)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--comfy-dir", default=os.environ.get("COMFY_DIR"),
                    help="your ComfyUI folder (default: the studio setting, else found automatically)")
    ap.add_argument("--models-dir", default=os.environ.get("COMFY_MODELS_DIR"),
                    help="the models folder to download into (default: <ComfyUI>/models)")
    ap.add_argument("--data-dir", default=str(Path(__file__).resolve().parents[1] / "data"))
    ap.add_argument("--models", nargs="*", default=[], help="model ids (see --list)")
    ap.add_argument("--preset", choices=sorted(PRESETS))
    ap.add_argument("--list", action="store_true", help="show installed/missing models (same as models_status.py)")
    ap.add_argument("--dry-run", action="store_true", help="show what would be downloaded, then stop")
    ap.add_argument("--yes", "-y", action="store_true", help="don't ask before downloading")
    args = ap.parse_args()

    from models_status import open_studio, report  # same folder
    studio = open_studio(args.data_dir, comfy_dir=args.comfy_dir, models_dir=args.models_dir)
    if args.list:
        print(report(studio))
        return
    reg = studio.registry
    dirs = studio.models_dirs()
    if not dirs:
        raise SystemExit("Couldn't find your ComfyUI models folder. Pass --models-dir \"/path/to/ComfyUI/models\".")
    models_dir = Path(dirs[0])

    ids = list(args.models)
    if args.preset:
        ids += preset_ids(reg, args.preset)
        if args.preset == "recommended":
            for why in NOT_RECOMMENDED.values():
                print(f"Left out of the recommended preset: {why}")
    if not ids:
        ap.error("choose --models and/or --preset (or --list)")
    unknown = [i for i in ids if not reg.get(i)]
    if unknown:
        ap.error(f"unknown model ids: {', '.join(unknown)}")

    files = reg.all_files(set(ids))
    todo, waiting = plan_downloads(studio, ids, models_dir)
    print(f"ComfyUI models folder: {models_dir}")
    if waiting:
        print("Already on disk, but ComfyUI hasn't loaded them yet (not downloaded again):")
        for f, where in waiting:
            print(f"- {f['folder']}/{f['name']}  (you have {where})")
        print("  Restart ComfyUI so it sees them.")
    free_gb = shutil.disk_usage(models_dir).free / 1e9
    print(plan_text(files, todo, free_gb))
    if not todo:
        print("Nothing to download." + (" Restart ComfyUI so it picks up the files above." if waiting else ""))
        return
    problem = space_problem(todo, free_gb)
    if problem:
        raise SystemExit(problem)
    if args.dry_run:
        print("Dry run: nothing was downloaded.")
        return
    if not args.yes and not confirm(f"Download {len(todo)} file{'s' if len(todo) != 1 else ''} "
                                    f"({total_gb(todo):.1f} GB)? [y/N] "):
        print("Nothing was downloaded.")
        return
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    for f in todo:
        download(f["url"], models_dir / f["folder"] / f["name"], token)
    print("Done. Restart ComfyUI so it picks up the new files (then press 'Refresh' in the studio's Models page).")


SPARE_GB = 10   # left free after the downloads


def total_gb(files: list[dict]) -> float:
    """The download size of ``files`` (each file once, even if several models use it)."""
    seen, total = set(), 0.0
    for f in files:
        key = (f["folder"], f["name"])
        if key not in seen:
            seen.add(key)
            total += float(f.get("size_gb") or 0)
    return round(total, 2)


def plan_text(files: list[dict], todo: list[dict], free_gb: float | None = None) -> str:
    """What will be downloaded: each file with its size and whether it is gated, then the total and the
    free disk space. Files several models share are listed (and counted) once."""
    lines = [f"{len(files)} file{'s' if len(files) != 1 else ''} needed, {len(todo)} to download:"]
    for f in todo:
        gated = "  [gated: accept the licence on Hugging Face and set HF_TOKEN]" if f.get("gated") else ""
        lines.append(f"  - {f['folder']}/{f['name']}  {float(f.get('size_gb') or 0):.2f} GB{gated}")
    lines.append(f"Total: {total_gb(todo):.1f} GB to download"
                 + (f"; {free_gb:.0f} GB free on that disk." if free_gb is not None else "."))
    return "\n".join(lines)


def space_problem(todo: list[dict], free_gb: float) -> str:
    """A plain message when the downloads wouldn't fit (leaving SPARE_GB free), else ""."""
    need = total_gb(todo)
    if need > free_gb - SPARE_GB:
        return (f"Not enough disk space: the downloads need about {need:.0f} GB and {free_gb:.0f} GB is free "
                f"(the studio leaves {SPARE_GB} GB spare). Nothing was downloaded.")
    return ""


def confirm(question: str, ask=input) -> bool:
    try:
        return ask(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def plan_downloads(studio, ids, models_dir: Path) -> tuple[list[dict], list[tuple[dict, str]]]:
    """``(files to download, [(file, where it already is)] waiting for a ComfyUI restart)``.

    A file is skipped if it's installed (even under another name), if it's on disk but the running
    ComfyUI hasn't loaded it yet (it needs a restart, not a second download), or if the file is
    already at its download path. The installed list is read once for all models.
    """
    reg = studio.registry
    installed = studio.installed(True) or {}
    missing, waiting = set(), {}
    for i in ids:
        for f in studio.missing_files(reg.get(i), installed):
            key = (f["folder"], f["name"])
            if f.get("on_disk"):
                waiting[key] = f["on_disk"]
            elif (models_dir / f["folder"] / f["name"]).exists():
                waiting[key] = f"{f['folder']}/{f['name']}"
            else:
                missing.add(key)
    files = reg.all_files(set(ids))
    todo = [f for f in files if (f["folder"], f["name"]) in missing]
    return todo, [(f, waiting[(f["folder"], f["name"])]) for f in files if (f["folder"], f["name"]) in waiting]


if __name__ == "__main__":
    main()
