#!/usr/bin/env python3
"""Download the model files the studio uses into a ComfyUI install.

    python3 scripts/download_models.py --list
    python3 scripts/download_models.py --preset starter          # ~30 GB, quickest way to try everything
    python3 scripts/download_models.py --preset recommended      # every default model (~110 GB)
    python3 scripts/download_models.py --models flux_schnell wan22_ti2v_5b
    python3 scripts/download_models.py --preset all --dry-run

Files go to ``<comfy-dir>/models/<folder>/`` (default ~/ComfyUI). Downloads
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
from studio.models import ModelRegistry  # noqa: E402

PRESETS = {
    "starter": ["dreamshaper_xl_lightning", "juggernaut_xl", "ltxv_2b_distilled", "ultrasharp_4x"],
    "recommended": None,  # every model marked default
    "all": "all",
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


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--comfy-dir", default=os.environ.get("COMFY_DIR", str(Path.home() / "ComfyUI")))
    ap.add_argument("--models", nargs="*", default=[], help="model ids (see --list)")
    ap.add_argument("--preset", choices=sorted(PRESETS))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    reg = ModelRegistry()
    models_dir = Path(args.comfy_dir).expanduser() / "models"
    if args.list:
        for kind in ("image", "video", "upscale"):
            print(f"\n{kind.upper()} MODELS")
            for m in reg.list(kind):
                size = sum(f.get("size_gb", 0) for f in m["files"])
                have = all((models_dir / f["folder"] / f["name"]).exists() for f in m["files"])
                print(f"  {'✓' if have else ' '} {m['id']:<26} {m['name']:<32} ~{size:5.1f} GB  "
                      f"{'(default)' if m.get('default') else ''}")
        print("\nShared files (text encoders, VAEs) are only downloaded once.")
        return

    ids = list(args.models)
    if args.preset:
        preset = PRESETS[args.preset]
        if preset == "all":
            ids += [m["id"] for m in reg.list()]
        elif preset is None:
            ids += [m["id"] for m in reg.list() if m.get("default")]
        else:
            ids += preset
    if not ids:
        ap.error("choose --models and/or --preset (or --list)")
    unknown = [i for i in ids if not reg.get(i)]
    if unknown:
        ap.error(f"unknown model ids: {', '.join(unknown)}")

    files = reg.all_files(set(ids))
    todo = [f for f in files if not (models_dir / f["folder"] / f["name"]).exists()]
    need_gb = sum(f.get("size_gb", 0) for f in todo)
    print(f"ComfyUI models folder: {models_dir}")
    print(f"{len(files)} files needed, {len(todo)} to download (~{need_gb:.1f} GB).")
    if not models_dir.parent.exists():
        raise SystemExit(f"ComfyUI not found at {models_dir.parent}. Run scripts/setup_mac.sh first or pass --comfy-dir.")
    free_gb = shutil.disk_usage(models_dir.parent).free / 1e9
    if need_gb > free_gb - 10:
        raise SystemExit(f"Not enough disk space: need ~{need_gb:.0f} GB, {free_gb:.0f} GB free.")
    for f in todo:
        print(f"- {f['folder']}/{f['name']} (~{f.get('size_gb', '?')} GB)")
    if args.dry_run:
        return
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    for f in todo:
        download(f["url"], models_dir / f["folder"] / f["name"], token)
    print("Done. Restart ComfyUI (or press 'Refresh' in the studio's Models page) to pick up new files.")


if __name__ == "__main__":
    main()
