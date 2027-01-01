"""Find the ComfyUI already installed on this Mac, and the model files it can use.

Nothing here installs, changes or downloads anything. It answers:

* ``find_installs()``  where is ComfyUI on this machine (git checkouts anywhere
  shallow in your home folder, e.g. ``~/ComfyUI-Installs/<name>``, the ComfyUI
  Desktop app, Pinokio, or a path you give)?
* ``pick_install()``   which one to use: the one you named, else the one that's
  running, else the only one. With several and none running it does NOT guess.
* ``model_folders()``  every folder that install loads models from: its own
  ``models/`` plus the folders in its ``extra_model_paths.yaml`` (e.g. a shared
  models folder used by several installs).
* ``scan_folders()``   the model files in them (``{folder: {relative names}}``,
  the same shape ComfyUI's ``/models/<folder>`` API returns).
* ``match_file()``     for a file the studio wants, which installed file can
  stand in when the exact name differs.

Paths may contain spaces everywhere; nothing is passed through a shell.

    python3 -m studio.local_comfy            # what was found, in plain words
    python3 -m studio.local_comfy --json
    python3 -m studio.local_comfy --env      # shell-quoted KEY=value lines for the scripts
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.request
from pathlib import Path

MODEL_EXTS = (".safetensors", ".gguf", ".ckpt", ".pt", ".pth", ".bin", ".sft")

# Folder names ComfyUI treats as the same thing (legacy name <-> new name).
FOLDER_ALIASES = {
    "unet": ["unet", "diffusion_models", "unet_gguf"],
    "diffusion_models": ["diffusion_models", "unet"],
    "text_encoders": ["text_encoders", "clip"],
    "clip": ["clip", "text_encoders"],
}
KNOWN_FOLDERS = ("checkpoints", "text_encoders", "clip", "vae", "unet", "diffusion_models", "clip_vision",
                 "upscale_models", "loras")

# fp8 weights: Apple's Metal (MPS) backend can't run float8 diffusion models. They're only used
# as a last resort for files marked ``allow_fp8`` (text encoders, which ComfyUI can cast).
FP8_WORDS = ("fp8", "e4m3", "e5m2")


class AmbiguousInstall(Exception):
    def __init__(self, installs):
        super().__init__("More than one ComfyUI install was found and none of them is running.")
        self.installs = installs


def folder_variants(folder: str) -> list[str]:
    return FOLDER_ALIASES.get(folder, [folder])


# -- locating ComfyUI ---------------------------------------------------------

def is_comfy_dir(path) -> bool:
    """A ComfyUI code checkout: has main.py and the comfy/ package."""
    p = Path(path)
    return (p / "main.py").is_file() and (p / "comfy").is_dir()


def _same(a, b) -> bool:
    return bool(a and b) and os.path.realpath(str(a)) == os.path.realpath(str(b))


def _desktop_config(home: Path) -> dict:
    cfg = home / "Library" / "Application Support" / "ComfyUI" / "config.json"
    try:
        return json.loads(cfg.read_text())
    except (OSError, ValueError):
        return {}


def _venv_python(*dirs) -> str | None:
    for d in dirs:
        if not d:
            continue
        for rel in ("venv/bin/python", ".venv/bin/python", "venv/bin/python3", ".venv/bin/python3"):
            py = Path(d) / rel
            if py.exists():
                return str(py)
    return None


def comfy_version(code_dir) -> str | None:
    if not code_dir:
        return None
    try:
        text = (Path(code_dir) / "comfyui_version.py").read_text()
    except OSError:
        return None
    m = re.search(r"""__version__\s*=\s*["']([^"']+)""", text)
    return m.group(1) if m else None


def _install(kind: str, code_dir, base_dir, how: str, port: int = 8188) -> dict:
    base = Path(base_dir)
    return {
        "kind": kind,                                     # git | desktop | pinokio
        "code_dir": str(code_dir) if code_dir else None,  # where main.py lives
        "base_dir": str(base),                            # user data: models/, custom_nodes/, output/
        "models_dir": str(base / "models"),
        "python": _venv_python(base, code_dir),
        "version": comfy_version(code_dir),
        "default_port": port,
        "found_by": how,
    }


def install_at(path) -> dict | None:
    """The install at ``path`` (a ComfyUI folder, or a desktop-style data folder with models/)."""
    p = Path(path).expanduser()
    if is_comfy_dir(p):
        return _install("pinokio" if "pinokio" in p.parts else "git", p, p, "the folder you chose")
    if (p / "models").is_dir():
        return _install("desktop", _desktop_bundle(Path.home()), p, "the folder you chose", port=8000)
    return None


def _desktop_bundle(home: Path):
    for app in (Path("/Applications/ComfyUI.app"), home / "Applications" / "ComfyUI.app"):
        code = app / "Contents" / "Resources" / "ComfyUI"
        if is_comfy_dir(code):
            return code
    return None


def find_installs(home=None, search_depth: int = 3) -> list[dict]:
    """Every ComfyUI install found (in a stable order; not a preference)."""
    home = Path(home or Path.home()).expanduser()
    found: list[dict] = []
    seen: set[str] = set()

    def add(info):
        key = os.path.realpath(info["base_dir"])
        if key not in seen:
            seen.add(key)
            found.append(info)

    # ComfyUI Desktop (the .app): code in the bundle, data in basePath (default ~/Documents/ComfyUI).
    cfg = _desktop_config(home)
    bundle = _desktop_bundle(home)
    desktop_base = Path(cfg["basePath"]).expanduser() if cfg.get("basePath") else home / "Documents" / "ComfyUI"
    if (desktop_base / "models").is_dir() and not is_comfy_dir(desktop_base) and (cfg or bundle):
        add(_install("desktop", bundle, desktop_base, "the ComfyUI desktop app", port=8000))

    for c in (home / "ComfyUI", home / "Documents" / "ComfyUI",
              home / "pinokio" / "api" / "comfy.git" / "app", home / "pinokio" / "api" / "comfyui.git" / "app"):
        if is_comfy_dir(c):
            add(_install("pinokio" if "pinokio" in c.parts else "git", c, c, _tilde(c, home)))
    if search_depth > 0:
        for c in _shallow_search(home, search_depth):
            add(_install("git", c, c, _tilde(c, home)))
    return found


def _tilde(p: Path, home: Path) -> str:
    s = str(p)
    return "~" + s[len(str(home)):] if s.startswith(str(home)) else s


def _shallow_search(root: Path, depth: int):
    skip = {"Library", "node_modules", "Pictures", "Music", "Movies", "Applications", "miniconda3", "anaconda3",
            "custom_nodes", "models", "output", "input", "venv", "site-packages"}
    stack = [(root, 0)]
    while stack:
        d, lvl = stack.pop(0)
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
        except OSError:
            continue
        for e in entries:
            if e.name.startswith(".") or e.name in skip:
                continue
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            p = Path(e.path)
            if is_comfy_dir(p):
                yield p
            elif lvl + 1 < depth:
                stack.append((p, lvl + 1))


# -- which install is running? ---------------------------------------------------

def _get_json(url: str, timeout: float = 3):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def _port(url: str) -> int:
    m = re.search(r":(\d+)(/|$)", url.split("//", 1)[-1])
    return int(m.group(1)) if m else (443 if url.startswith("https") else 80)


def _listener_cwd(port: int) -> str | None:
    """Working folder of the process listening on ``port`` (macOS/Linux ``lsof``), or None."""
    try:
        pids = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True,
                              text=True, timeout=5).stdout.split()
        for pid in pids[:3]:
            out = subprocess.run(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], capture_output=True,
                                 text=True, timeout=5).stdout
            for line in out.splitlines():
                if line.startswith("n/"):
                    return line[1:]
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def running_install(installs: list[dict], comfy_url: str, stats=None, cwd=None) -> tuple[dict | None, str]:
    """``(install, how)`` for the ComfyUI answering at ``comfy_url``; ``(None, reason)`` if unknown."""
    stats = stats if stats is not None else _get_json(comfy_url.rstrip("/") + "/system_stats")
    if not stats:
        return None, "not running"
    system = stats.get("system") or {}
    for a in system.get("argv") or []:  # launched as /full/path/main.py
        if isinstance(a, str) and a.endswith("main.py") and os.path.isabs(a):
            for i in installs:
                if _same(Path(a).parent, i["code_dir"]):
                    return i, "its command line"
    cwd = cwd if cwd is not None else _listener_cwd(_port(comfy_url))
    if cwd:
        for i in installs:
            if _same(cwd, i["code_dir"]) or _same(cwd, i["base_dir"]):
                return i, "the folder it runs from"
    version = system.get("comfyui_version")
    if version:
        same = [i for i in installs if i.get("version") == version]
        if len(same) == 1:
            return same[0], f"its version ({version})"
    return None, "running, but couldn't tell which install it is"


def pick_install(comfy_dir=None, comfy_url="http://127.0.0.1:8188", installs=None, search_depth=3,
                 stats=None, cwd=None) -> tuple[dict | None, list[dict], str]:
    """``(chosen, all_found, why)``. Raises ``AmbiguousInstall`` rather than guess between several."""
    if comfy_dir:
        inst = install_at(comfy_dir)
        return inst, [inst] if inst else [], "you chose it" if inst else f"no ComfyUI at {comfy_dir}"
    installs = installs if installs is not None else find_installs(search_depth=search_depth)
    if not installs:
        return None, [], "none found"
    running, how = running_install(installs, comfy_url, stats=stats, cwd=cwd)
    if running:
        return running, installs, f"it's the one running (matched by {how})"
    if len(installs) == 1:
        return installs[0], installs, "it's the only one found"
    raise AmbiguousInstall(installs)


# -- where an install loads models from ------------------------------------------

def _yaml_sections(text: str) -> list[dict]:
    """A small reader for ComfyUI's extra_model_paths.yaml: ``[{key: [values]}]`` per top-level section."""
    sections, cur, block_key, block_indent = [], None, None, 0
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            cur, block_key = {}, None
            sections.append(cur)
            continue
        if cur is None:
            continue
        if block_key and indent > block_indent:
            cur[block_key].append(line.strip().strip("'\""))
            continue
        block_key = None
        m = re.match(r"\s*([A-Za-z0-9_]+)\s*:\s*(.*)$", line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in ("|", ">", "|-", ">-"):
            cur[key], block_key, block_indent = [], key, indent
        else:
            cur[key] = [val.strip("'\"")] if val else []
    return sections


def yaml_model_paths(path, relative_to=None) -> dict:
    """``{folder: [dirs]}`` from an extra_model_paths.yaml file (missing/unreadable file -> {})."""
    try:
        text = Path(path).read_text()
    except OSError:
        return {}
    out: dict[str, list] = {}
    for sec in _yaml_sections(text):
        base = Path((sec.get("base_path") or [""])[0] or (relative_to or Path(path).parent)).expanduser()
        if not base.is_absolute():
            base = Path(relative_to or Path(path).parent) / base
        for key, vals in sec.items():
            if key in ("base_path", "is_default"):
                continue
            for v in vals:
                d = Path(v).expanduser()
                d = d if d.is_absolute() else base / d
                out.setdefault(key, [])
                if str(d) not in out[key]:
                    out[key].append(str(d))
    return out


def model_folders(install: dict | None = None, models_dir=None) -> dict:
    """``{folder: [dirs]}`` an install loads models from (own models/ + extra_model_paths.yaml).

    ``models_dir`` (the studio's setting) replaces the install's own models/ folder when given.
    A folder that has a ``models/`` subfolder and none of the usual model folders is treated as its parent.
    """
    out: dict[str, list] = {}

    def add(folder, d):
        out.setdefault(folder, [])
        if str(d) not in out[folder]:
            out[folder].append(str(d))

    roots = []
    if models_dir:
        roots.append(normalise_models_dir(models_dir))
    elif install:
        roots.append(Path(install["models_dir"]))
    for root in roots:
        for f in KNOWN_FOLDERS:
            add(f, root / f)
    if install:
        yamls = []
        for d in (install.get("code_dir"), install.get("base_dir")):
            if d:
                yamls.append((Path(d) / "extra_model_paths.yaml", d))
        if install.get("kind") == "desktop":
            yamls.append((Path.home() / "Library" / "Application Support" / "ComfyUI" / "extra_models_config.yaml",
                          install["base_dir"]))
        for y, rel in yamls:
            for folder, dirs in yaml_model_paths(y, rel).items():
                for d in dirs:
                    add(folder, d)
    return out


def normalise_models_dir(path) -> Path:
    p = Path(path).expanduser()
    if (p / "models").is_dir() and not any((p / f).is_dir() for f in KNOWN_FOLDERS):
        return p / "models"
    return p


def folder_roots(folders: dict) -> list[str]:
    """The distinct parent folders in a ``model_folders`` map, for showing people where we looked."""
    out = []
    for dirs in folders.values():
        for d in dirs:
            parent = str(Path(d).parent)
            if Path(d).is_dir() and parent not in out:
                out.append(parent)
    return out


# -- scanning ------------------------------------------------------------------------

def _scan_dir(base: Path, max_depth: int = 4) -> set:
    files = set()
    if not base.is_dir():
        return files
    for dirpath, dirnames, filenames in os.walk(base, followlinks=True):
        rel = Path(dirpath).relative_to(base)
        if len(rel.parts) >= max_depth:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            if fn.lower().endswith(MODEL_EXTS) and not fn.startswith("."):
                files.add((rel / fn).as_posix())
    return files


def scan_folders(folders: dict) -> dict:
    """``{folder: {names}}`` for a ``model_folders`` map. Symlinks are followed; missing dirs are empty."""
    out: dict[str, set] = {}
    for folder, dirs in folders.items():
        s = out.setdefault(folder, set())
        for d in dirs:
            s |= _scan_dir(Path(d))
    return out


def scan_models_dir(models_dir, folders=None) -> dict:
    """``{folder: {names}}`` for one models folder (subfolders per type)."""
    root = normalise_models_dir(models_dir)
    names = folders if folders is not None else (
        [e.name for e in root.iterdir() if e.is_dir()] if root.is_dir() else [])
    return scan_folders({f: [str(root / f)] for f in names})


def merge(*found: dict | None) -> dict:
    out: dict[str, set] = {}
    for f in found:
        for k, v in (f or {}).items():
            out.setdefault(k, set()).update(v)
    return out


# -- matching a wanted file to an installed one -----------------------------------

def _base(name: str) -> str:
    return name.rsplit("/", 1)[-1]


def _is_fp8(name: str) -> bool:
    b = _base(name).lower()
    return any(w in b for w in FP8_WORDS)


def match_file(want: dict, installed: dict, overrides: dict | None = None) -> str | None:
    """The installed name (as ComfyUI wants it, with any subfolder) to use for ``want``, or None.

    Order: an explicit override from settings, the exact name, then the file's ``match`` patterns
    (shell-style, case-insensitive, file name only). fp8 copies are skipped, except for files marked
    ``allow_fp8`` where one is used only if nothing else matches.
    """
    folders = folder_variants(want["folder"])
    pool = [n for f in folders for n in sorted(installed.get(f, ()))]
    if overrides:
        o = overrides.get(want["name"]) or overrides.get(f"{want['folder']}/{want['name']}")
        if o:
            for n in pool:
                if n == o or _base(n) == _base(o):
                    return n
    for n in pool:
        if n == want["name"] or _base(n) == want["name"]:
            return n
    avoid = [a.lower() for a in want.get("avoid", ())]
    passes = [False, True] if want.get("allow_fp8") else [False]
    for fp8_ok in passes:
        for pat in want.get("match", ()):
            pat = pat.lower()
            for n in pool:
                b = _base(n).lower()
                if _is_fp8(n) and not fp8_ok:
                    continue
                if any(a in b for a in avoid):
                    continue
                if fnmatch.fnmatchcase(b, pat):
                    return n
    return None


def near_misses(want: dict, installed: dict) -> list[str]:
    """Installed files that look related but weren't used (an fp8 copy, a Lightning variant...)."""
    folders = folder_variants(want["folder"])
    stem = re.split(r"[-_.]", want["name"].lower())[0]
    pats = [p.lower() for p in want.get("match", ())] + [f"{stem}*"]
    out = []
    for f in folders:
        for n in sorted(installed.get(f, ())):
            b = _base(n).lower()
            if any(fnmatch.fnmatchcase(b, p) for p in pats) and b != want["name"].lower() and n not in out:
                out.append(n)
    return out


def extra_paths_yaml(models_dir) -> str:
    """An extra_model_paths.yaml that makes ComfyUI also load models from ``models_dir``.

    Used by start.sh when the studio's models folder setting points somewhere ComfyUI doesn't
    already look. Passed with ``--extra-model-paths-config``; ComfyUI's own files are untouched.
    """
    root = str(normalise_models_dir(models_dir))
    esc = root.replace("\\", "\\\\").replace('"', '\\"')
    lines = ["# Written by Video Studio (scripts/start.sh). Safe to delete.", "video_studio:", f'    base_path: "{esc}"']
    lines += [f"    {f}: {f}" for f in KNOWN_FOLDERS]
    return "\n".join(lines) + "\n"


# -- command line -------------------------------------------------------------------

def _describe(i: dict) -> str:
    v = f", version {i['version']}" if i.get("version") else ""
    return f"{i['base_dir']}  ({i['kind']}{v})"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Find the ComfyUI install on this Mac (read-only).")
    ap.add_argument("--comfy-dir", default=os.environ.get("COMFY_DIR"), help="use this install")
    ap.add_argument("--comfy-url", default=os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--env", action="store_true", help="print shell-quoted KEY=value lines for the chosen install")
    ap.add_argument("--ask", action="store_true", help="if several installs are found and none is running, ask")
    ap.add_argument("--no-search", action="store_true", help="don't search the home folder")
    ap.add_argument("--extra-paths-yaml", nargs=2, metavar=("MODELS_DIR", "OUT_FILE"),
                    help="write an extra_model_paths.yaml pointing ComfyUI at MODELS_DIR")
    args = ap.parse_args(argv)
    if args.extra_paths_yaml:
        Path(args.extra_paths_yaml[1]).write_text(extra_paths_yaml(args.extra_paths_yaml[0]))
        return 0
    try:
        best, installs, why = pick_install(args.comfy_dir, args.comfy_url, search_depth=0 if args.no_search else 3)
    except AmbiguousInstall as e:
        installs, best, why = e.installs, None, ""
        print("Found more than one ComfyUI, and none of them is running, so I won't guess:", file=sys.stderr)
        for n, i in enumerate(installs, 1):
            print(f"  {n}. {_describe(i)}", file=sys.stderr)
        if args.ask and sys.stdin.isatty():
            sys.stderr.write(f"Which one should the studio use? [1-{len(installs)}, or Enter to stop] ")
            sys.stderr.flush()
            ans = sys.stdin.readline().strip()  # prompt on stderr: scripts capture stdout
            if ans.isdigit() and 1 <= int(ans) <= len(installs):
                best, why = installs[int(ans) - 1], "you chose it"
        if not best:
            print('Start the one you use, or pass --comfy-dir "/path/to/it" (quotes keep spaces safe).', file=sys.stderr)
            if args.json:
                print(json.dumps({"installs": installs, "chosen": None, "ambiguous": True}, indent=2))
            return 3
    if args.json:
        folders = model_folders(best) if best else {}
        print(json.dumps({"installs": installs, "chosen": best, "why": why,
                          "model_folders": {k: v for k, v in folders.items() if any(Path(d).is_dir() for d in v)}},
                         indent=2))
        return 0 if best else 1
    if not best:
        print(f"No ComfyUI found ({why}). Pass --comfy-dir \"/path/to/ComfyUI\" if it's somewhere unusual.",
              file=sys.stderr)
        return 1
    if args.env:
        env = {"COMFY_DIR": best["code_dir"] or "", "COMFY_BASE_DIR": best["base_dir"],
               "COMFY_PYTHON": best["python"] or "", "COMFY_KIND": best["kind"],
               "COMFY_DEFAULT_PORT": str(best["default_port"])}
        for k, v in env.items():
            print(f"{k}={shlex.quote(v)}")
        return 0
    print(f"Using: {_describe(best)} - {why}")
    for i in installs:
        if i is not best:
            print(f"Also found: {_describe(i)}")
    roots = folder_roots(model_folders(best))
    if roots:
        print("Models from: " + " + ".join(roots))
    return 0


if __name__ == "__main__":
    sys.exit(main())
