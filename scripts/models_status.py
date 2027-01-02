#!/usr/bin/env python3
"""Show which of the studio's models are installed and which are missing. Downloads nothing.

    python3 scripts/models_status.py                     # ask the running ComfyUI, else read the models folder
    python3 scripts/models_status.py --models-dir "/Volumes/Big Drive/ComfyUI/models"
    python3 scripts/models_status.py --json

For each missing model it prints the download size and licence so you can decide
what (if anything) to fetch later with scripts/download_models.py.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from studio.pipeline import Studio  # noqa: E402


def open_studio(data_dir, comfy_url=None, comfy_dir=None, models_dir=None) -> Studio:
    """A Studio without the GPU worker. Folders/URL given here apply to this run only (not saved)."""
    s = Studio(data_dir, start_worker=False)
    live = {"mock_mode": False}  # always look at the real thing here
    if comfy_url:
        live["comfy_url"] = comfy_url
    if comfy_dir:
        live["comfy_dir"] = str(Path(comfy_dir).expanduser())
    if models_dir:
        live["models_dir"] = str(Path(models_dir).expanduser())
    s.settings.override(live)
    return s


def report(studio: Studio, refresh: bool = True) -> str:
    m = studio.models(refresh=refresh)
    info = m["install"]
    h = studio.backend.health()
    lines = []
    if h.get("ok"):
        lines.append(f"ComfyUI: running at {h['url']} (version {h.get('comfyui_version') or '?'}, {h.get('device') or '?'})")
    else:
        lines.append(f"ComfyUI: not reachable at {h.get('url')}. Showing what's on disk instead.")
    if info["models_dirs"]:
        lines.append("Models folder: " + " + ".join(info["models_dirs"]))
    elif info["source"] != "comfyui":
        lines.append("Models folder: not found. Pass --models-dir \"/path/to/ComfyUI/models\" (spaces are fine).")
    if info["source"] == "unknown":
        lines.append("\nCan't tell what is installed: ComfyUI isn't running and no models folder was found.")
        return "\n".join(lines)

    titles = {"image": "IMAGE MODELS", "video": "VIDEO MODELS (3-second clips)", "upscale": "UPSCALER"}
    limit = info.get("heavy_image_seconds") or 180
    for kind in ("image", "video", "upscale"):
        lines.append(f"\n{titles[kind]}")
        if kind == "image":
            lines.append(f"  (quick: under {limit / 60:g} min a picture on this Mac; stronger ones are used only when "
                         f"you choose them or press \"Try the stronger model\")")
        for x in m[kind]:
            size = sum(f.get("size_gb", 0) for f in x["files"])
            if x["installed"]:
                lines.append(f"  [installed] {x['name']}  ({x['id']})")
                if kind == "image":
                    lines.append(f"              {x.get('tagline') or ''}")
                    lines.append(f"              {image_time(x)}; licence: {x.get('license', '?')}"
                                 + (f" ({x['license_url']})" if x.get("license_url") else ""))
                if x.get("tier") == "heavy":   # an image model's licence is on its line above already
                    lines.append("              heavy: used only when you choose it (\"Try the stronger model\")"
                                 + ("" if kind == "image" else f"; licence: {x.get('license', '?')}"))
                for sub in x["substitutes"]:
                    lines.append(f"              using your {sub['using']} for {sub['wanted']}")
                    if sub.get("warning"):
                        lines.append(f"              note: {sub['warning']}")
                if x.get("custom_nodes_ok") is None:
                    lines.append("              needs the ComfyUI-GGUF custom node (couldn't check while ComfyUI is off)")
            else:
                why = "missing"
                if not x["missing_files"] and x.get("custom_nodes_ok") is False:
                    why = "needs the ComfyUI-GGUF custom node"
                lines.append(f"  [{why}] {x['name']}  ({x['id']})  ~{x['download_gb']:.1f} GB to download"
                             f" (model total ~{size:.1f} GB){'  [off by default]' if not x.get('default') else ''}")
                lines.append(f"              licence: {x.get('license', '?')}"
                             + (f" ({x['license_url']})" if x.get("license_url") else "")
                             + ("; heavy: used only when you choose it" if x.get("tier") == "heavy" else ""))
                if kind == "image":
                    lines.append(f"              {x.get('tagline') or ''}; {image_time(x)}")
                for f in x["missing_files"]:
                    extra = ""
                    if f.get("on_disk"):
                        extra = f"  <- it IS on disk as {f['on_disk']}; restart ComfyUI so it sees it"
                    elif f.get("similar_installed"):
                        extra = (f"  (you have {', '.join(f['similar_installed'])}: a different variant, not used automatically;"
                                 " pin it with file_overrides if it works in your ComfyUI)")
                    gated = "  [gated: accept the licence on Hugging Face first]" if f.get("gated") else ""
                    lines.append(f"              - {f['folder']}/{f['name']} ~{f.get('size_gb', '?')} GB{gated}{extra}")
    inst, miss = info["installed"], info["missing"]
    lines.append(f"\n{len(inst)} installed, {len(miss)} missing"
                 + (f" (~{info['missing_download_gb']:.1f} GB for all of them; shared files counted once)." if miss else "."))
    lines.append("Rounds use installed models only." if info["only_installed_models"]
                 else "Rounds use every default model, installed or not (only_installed_models is off).")
    if miss:
        lines.append("Nothing has been downloaded. To fetch one later: python3 scripts/download_models.py --models <id>")
    lines.append('To use a file under another name: add {"wanted name": "your file"} to "file_overrides" in data/settings.json.')
    return "\n".join(lines)


def image_time(x: dict) -> str:
    """"quick, about 2 min a picture (not timed on this Mac yet)"."""
    secs = x.get("avg_seconds") or x.get("est_seconds") or 0
    words = f"about {secs / 60:.0f} min" if secs >= 90 else f"about {secs:.0f} s"
    load = x.get("load_seconds") or 0
    first = f", the first about {load / 60:.0f} min more to load the model" if load >= 90 else \
        f", the first about {load:.0f} s more to load the model" if load >= 30 else ""
    return (f"{'stronger (slow)' if x.get('tier') == 'heavy' else 'quick'}, {words} a picture{first} "
            + ("(measured on this Mac)" if x.get("timed") else "(not timed on this Mac yet)"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default=str(REPO / "data"))
    ap.add_argument("--comfy-url", help="default: the studio setting (http://127.0.0.1:8188)")
    ap.add_argument("--comfy-dir", help="your ComfyUI folder (default: found automatically)")
    ap.add_argument("--models-dir", help="your models folder (default: <ComfyUI>/models)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    s = open_studio(args.data_dir, args.comfy_url, args.comfy_dir, args.models_dir)
    if args.json:
        m = s.models(refresh=True)
        print(json.dumps(m, indent=2, default=sorted))
    else:
        print(report(s))
    return 0


if __name__ == "__main__":
    sys.exit(main())
