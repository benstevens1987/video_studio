"""Find the ComfyUI already installed on this Mac, and the model files it can use.

Nothing here installs, changes or downloads anything. It answers:

* ``find_installs()``  where is ComfyUI on this machine (git checkouts anywhere
  shallow in your home folder, e.g. ``~/ComfyUI-Installs/<name>``, the ComfyUI
  Desktop app, Pinokio, or a path you give)?
* ``pick_install()``   which one to use: the one you named, else the one that's
  running, else the only one. With several and none running it does NOT guess.
* ``model_folders()``  every folder that install loads models from: its own
  ``models/`` plus the folders in its ``extra_model_paths.yaml`` (e.g. a shared
  models folder used by several installs). When that ComfyUI is running, its own
  command line counts too: ``--base-directory``, ``--models-directory`` (newer
  ComfyUI: a models folder anywhere, e.g. one shared by several installs) and
  ``--extra-model-paths-config`` are read from ``/system_stats`` (``argv``).
* ``remember_launch()`` / ``launch_flags()``  keep those options in
  ``data/comfy_launch.json`` so ``scripts/start.sh`` can start ComfyUI the same way.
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
import contextlib
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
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
                 "upscale_models", "latent_upscale_models", "loras")

# fp8 weights: Apple's Metal (MPS) backend can't run float8 diffusion models. They're only used
# as a last resort for files marked ``allow_fp8`` (text encoders, which ComfyUI can cast).
# int8 is a different thing: ComfyUI's "int8-convrot" files (LTX 2.5's transformer and Gemma text
# encoder) have run on Ben's M1 Max, so they are used like any other file.
FP8_WORDS = ("fp8", "e4m3", "e5m2")

# Where a local ComfyUI listens: 8188 for a git checkout, 8000 for the ComfyUI desktop app.
DEFAULT_PORTS = (8188, 8000)
LAUNCH_FILE = "comfy_launch.json"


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
        "extra_yamls": [],                                # --extra-model-paths-config files it was started with
        "launch": None,                                   # {base_directory, models_directory, extra_model_paths_config} if known
        "matched_by": None,                               # how it was tied to the running ComfyUI (see SURE_MATCHES)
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


def _is_local_default(url: str) -> bool:
    host = url.split("//", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
    return host in ("127.0.0.1", "localhost", "0.0.0.0") and _port(url) in DEFAULT_PORTS


def candidate_urls(comfy_url: str) -> list[str]:
    """``comfy_url`` first; if it's a usual local address, the other usual port too (8188 <-> 8000)."""
    url = (comfy_url or f"http://127.0.0.1:{DEFAULT_PORTS[0]}").rstrip("/")
    out = [url]
    if _is_local_default(url):
        out += [f"http://127.0.0.1:{p}" for p in DEFAULT_PORTS if p != _port(url)]
    return out


def find_running(comfy_url: str, fetch=None) -> tuple[dict | None, str | None]:
    """``(system_stats, url)`` of the ComfyUI answering at ``comfy_url``, or on the other usual port."""
    fetch = fetch or (lambda u: _get_json(u + "/system_stats"))
    for url in candidate_urls(comfy_url):
        stats = fetch(url)
        if isinstance(stats, dict) and isinstance(stats.get("system"), dict):  # ComfyUI, not some other app
            return stats, url
    return None, None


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


def launch_options(argv, cwd=None) -> dict:
    """What a running ComfyUI's command line says about where it reads models from.

    ``{"main": path to main.py | None, "base_directory": str | None, "models_directory": str | None,
    "extra_model_paths_config": [files]}``. ``--models-directory`` (newer ComfyUI) replaces
    ``<base directory>/models`` as the models folder. Relative paths are resolved against the folder
    it runs from (``cwd``), else main.py's folder.
    """
    argv = [a for a in (argv or []) if isinstance(a, str)]
    main = next((a for a in argv if a.endswith("main.py")), None)
    root = cwd or (str(Path(main).parent) if main and os.path.isabs(main) else None)

    def absolute(v):
        p = Path(v).expanduser()
        if not p.is_absolute() and root:
            p = Path(root) / p
        return os.path.normpath(str(p)) if p.is_absolute() else str(p)

    single = {"--base-directory": None, "--models-directory": None}
    yamls, i = [], 0
    while i < len(argv):
        a = argv[i]
        key, _, inline = a.partition("=")
        if key in single:
            v = inline or (argv[i + 1] if i + 1 < len(argv) else "")
            if not inline:
                i += 1
            if v:
                single[key] = absolute(v)
        elif key == "--extra-model-paths-config":  # nargs="+", and may be given more than once
            if inline:
                yamls.append(absolute(inline))
            else:
                while i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                    i += 1
                    yamls.append(absolute(argv[i]))
        i += 1
    return {"main": absolute(main) if main else None, "base_directory": single["--base-directory"],
            "models_directory": single["--models-directory"], "extra_model_paths_config": yamls}


def with_launch(install: dict, launch: dict | None) -> dict:
    """A copy of ``install`` as it was started: its --base-directory, --models-directory and
    --extra-model-paths-config. A --models-directory folder is its models folder (and where
    downloads go), wherever it is."""
    out = dict(install)
    if not launch:
        return out
    if launch.get("base_directory"):
        out["base_dir"] = launch["base_directory"]
        out["models_dir"] = str(Path(launch["base_directory"]) / "models")
    if launch.get("models_directory"):
        out["models_dir"] = launch["models_directory"]
    out["extra_yamls"] = list(launch.get("extra_model_paths_config") or [])
    out["launch"] = {"base_directory": launch.get("base_directory"),
                     "models_directory": launch.get("models_directory"),
                     "extra_model_paths_config": out["extra_yamls"]}
    return out


# How a running ComfyUI can be tied to an install for certain (a shared version number is not enough).
SURE_MATCHES = ("its command line", "the folder it runs from")


def running_install(installs: list[dict], comfy_url: str, stats=None, cwd=None) -> tuple[dict | None, str]:
    """``(install, how)`` for the ComfyUI answering at ``comfy_url`` (or the other usual port).

    The install comes back as it was started (see ``with_launch``); ``(None, reason)`` if unknown.
    """
    url = comfy_url
    if stats is None:
        stats, url = find_running(comfy_url)
    if not stats:
        return None, "not running"
    system = stats.get("system") or {}
    argv = system.get("argv") or []
    if cwd is None:
        cwd = _listener_cwd(_port(url or comfy_url))
    launch = launch_options(argv, cwd or None)

    def done(i, how):
        # Folder it runs from unknown: relative paths are most likely relative to its code folder.
        out = with_launch(i, launch if cwd or not i.get("code_dir") else launch_options(argv, i["code_dir"]))
        out["matched_by"] = how
        return out, how

    if launch["main"] and os.path.isabs(launch["main"]):  # launched as /full/path/main.py (or main.py + cwd)
        code = Path(launch["main"]).parent
        for i in installs:
            if _same(code, i["code_dir"]):
                return done(i, "its command line")
        if is_comfy_dir(code):  # not in the list (e.g. somewhere the search didn't look)
            return done(_install("pinokio" if "pinokio" in code.parts else "git", code, code, "its command line"),
                        "its command line")
    if cwd:
        for i in installs:
            if _same(cwd, i["code_dir"]) or _same(cwd, i["base_dir"]):
                return done(i, "the folder it runs from")
    version = system.get("comfyui_version")
    if version:
        same = [i for i in installs if i.get("version") == version]
        if len(same) == 1:
            return done(same[0], f"its version ({version})")
    return None, "running, but couldn't tell which install it is"


def running_launch(comfy_url: str, stats=None, cwd=None) -> dict | None:
    """The running ComfyUI's launch options plus its code folder, or None if it isn't running.

    The code folder comes only from its command line (an absolute main.py) or the folder it runs
    from; if neither says, it is None (a matching version number is not taken as proof).
    """
    url = comfy_url
    if stats is None:
        stats, url = find_running(comfy_url)
    if not stats:
        return None
    if cwd is None:
        cwd = _listener_cwd(_port(url or comfy_url))
    argv = [a for a in (stats.get("system") or {}).get("argv") or [] if isinstance(a, str)]
    launch = launch_options(argv, cwd or None)
    code = str(Path(launch["main"]).parent) if launch["main"] and os.path.isabs(launch["main"]) else (cwd or None)
    return {**launch, "code_dir": code, "url": url, "argv": argv}


def pick_install(comfy_dir=None, comfy_url="http://127.0.0.1:8188", installs=None, search_depth=3,
                 stats=None, cwd=None, launch_file=None) -> tuple[dict | None, list[dict], str]:
    """``(chosen, all_found, why)``. Raises ``AmbiguousInstall`` rather than guess between several.

    If the chosen install is the one running, it comes back with the options it was started with.
    ``launch_file`` (data/comfy_launch.json): with several installs and none running, the one last seen
    running there is chosen (as it was started then); without one, ``AmbiguousInstall`` still.
    """
    if comfy_dir:
        inst = install_at(comfy_dir)
        if not inst:
            return None, [], f"no ComfyUI at {comfy_dir}"
        running, how = running_install([inst], comfy_url, stats=stats, cwd=cwd)
        if not (running and _same(running["code_dir"], inst["code_dir"])) or how not in SURE_MATCHES:
            # Some other ComfyUI is running, or it only has the same version (which proves nothing):
            # keep the one you chose, as it is.
            running = None
        best = running or inst
        return best, [best], "you chose it"
    installs = installs if installs is not None else find_installs(search_depth=search_depth)
    running, how = running_install(installs, comfy_url, stats=stats, cwd=cwd)
    if running:  # listed as it was started (the list holds the same object, so it's shown once)
        same = [_same(running["code_dir"], i["code_dir"]) for i in installs]
        installs = [running if m else i for m, i in zip(same, installs)] + ([] if any(same) else [running])
        return running, installs, f"it's the one running (matched by {how})"
    if not installs:
        return None, [], "none found"
    if len(installs) == 1:
        return installs[0], installs, "it's the only one found"
    if launch_file:
        last, why = last_running(installs, launch_file)
        if last:
            chosen = with_launch(last, remembered_launch(launch_file, last.get("code_dir") or last["base_dir"]))
            return chosen, [chosen if i is last else i for i in installs], why
    raise AmbiguousInstall(installs)


# -- remembering how ComfyUI was started (for scripts/start.sh) ---------------------

def remember_launch(path, launch: dict | None) -> bool:
    """Save a running ComfyUI's launch options (``running_launch``) to ``path``, per install folder.

    Only call it for a sure match (``SURE_MATCHES``): ``running_launch`` is one by construction.
    """
    if not launch or not launch.get("code_dir"):
        return False
    p = Path(path)
    with _launch_lock(p):
        return _remember_launch(p, launch)


def _remember_launch(p: Path, launch: dict) -> bool:
    data = _read_launches(p)
    key = os.path.realpath(launch["code_dir"])
    entry = {"base_directory": launch.get("base_directory"),
             "models_directory": launch.get("models_directory"),
             "extra_model_paths_config": launch.get("extra_model_paths_config") or []}
    for k in ("url", "argv"):  # details, kept when known
        if launch.get(k):
            entry[k] = launch[k]
        elif (data.get(key) or {}).get(k):
            entry[k] = data[key][k]
    # Who started it: the ComfyUI desktop app (its own extra_models_config.yaml, often with a relative
    # main.py) or Terminal (e.g. with --models-directory). The same install can be started either way.
    entry["started_by"] = started_by(launch)
    # When it was last seen running: with several installs and none running, start.sh starts this one.
    seen = time.time()
    old = data.get(key) or {}
    if {k: v for k, v in old.items() if k != "last_seen"} == entry and seen - float(old.get("last_seen") or 0) < 60:
        return True   # nothing new (the studio looks every minute or so)
    entry["last_seen"] = round(seen, 3)
    data[key] = entry
    _write_launches(p, data)
    return True


def running_other(comfy_url: str, chosen, launch: dict | None = None) -> str | None:
    """A plain note when the ComfyUI answering at ``comfy_url`` is a different install from ``chosen`` (its
    code and/or data folders), else None (the same one, or it can't be told which it is). The install is told
    by its --base-directory when it has one (the desktop app's code is shared by its installs), else by the
    folder its main.py is in."""
    chosen = [c for c in (chosen or []) if c]
    if launch is None:
        url = comfy_url.rstrip("/")
        stats = _get_json(url + "/system_stats")   # exactly that address, not the other usual port
        ok = isinstance(stats, dict) and isinstance(stats.get("system"), dict)
        launch = running_launch(url, stats=stats) if ok else None
    if not launch or not chosen:
        return None
    ident = launch.get("base_directory") or launch.get("code_dir")
    if not ident or any(_same(ident, c) for c in chosen):
        return None
    return (f"Note: the ComfyUI answering on :{_port(launch.get('url') or comfy_url)} is {ident}, not the one "
            f"chosen ({chosen[0]}). The studio will use the one that answered. To use {chosen[0]} instead, quit "
            f"that ComfyUI and run ./scripts/start.sh again.")


def started_by(launch: dict | None) -> str:
    """"desktop" when the ComfyUI desktop app started it (it passes its own extra_models_config.yaml from
    ~/Library/Application Support/ComfyUI), else "terminal"."""
    for y in (launch or {}).get("extra_model_paths_config") or []:
        if "/Application Support/ComfyUI/" in str(y).replace(os.sep, "/"):
            return "desktop"
    return "terminal"


def last_running(installs: list[dict], path) -> tuple[dict | None, str]:
    """``(install, why)``: of several installs, the one last seen running (``remember_launch`` keeps when).
    Entries saved before that was kept have no time: then only an install that is the only one ever seen
    running counts. ``(None, reason)`` when it can't be decided."""
    data = _read_launches(Path(path)) if path else {}
    seen = []
    for i in installs:
        e = data.get(os.path.realpath(str(i.get("code_dir") or i.get("base_dir") or ""))) if data else None
        if isinstance(e, dict) and not e.get("fresh_install"):
            seen.append((float(e.get("last_seen") or 0), i))
    if not seen:
        return None, "none of them has been seen running yet"
    timed = sorted((t, n, i) for n, (t, i) in enumerate(seen) if t > 0)
    if timed:
        if len(timed) > 1 and timed[-1][0] == timed[-2][0]:
            return None, "two of them were last seen running at the same time"
        return timed[-1][2], "it was the last one seen running"
    if len(seen) == 1:
        return seen[0][1], "it's the only one seen running before"
    return None, "more than one has been seen running, and not when"


def _read_launches(p: Path) -> dict:
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


_LAUNCH_THREAD_LOCK = threading.RLock()


@contextlib.contextmanager
def _launch_lock(p: Path):
    """Held while data/comfy_launch.json is read, changed and written, so two writers (the studio and
    start.sh, or two threads) never lose each other's entries. A lock (flock) on its folder plus a lock for
    this process's threads."""
    p.parent.mkdir(parents=True, exist_ok=True)
    with _LAUNCH_THREAD_LOCK:
        try:
            import fcntl
        except ImportError:   # not macOS/Linux: the thread lock alone
            yield
            return
        fd = os.open(str(p.parent), os.O_RDONLY)   # the folder itself, so no lock file is left behind
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)   # releases the lock


def _write_launches(p: Path, data: dict) -> None:
    """Write ``data`` to ``p`` atomically: a temporary file of its own, flushed to disk, then renamed over
    it, so a reader sees the old file or the new one, never half of one."""
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def remember_fresh_install(path, code_dir) -> bool:
    """Record that ``code_dir`` (just installed by setup_mac.sh) is started with no model-folder options.

    A launch already remembered for it is kept. False if ``code_dir`` isn't a ComfyUI folder.
    """
    if not code_dir or not is_comfy_dir(Path(code_dir).expanduser()):
        return False
    p = Path(path)
    with _launch_lock(p):
        data = _read_launches(p)
        key = os.path.realpath(str(Path(code_dir).expanduser()))
        if isinstance(data.get(key), dict):
            return True
        data[key] = {"base_directory": None, "models_directory": None, "extra_model_paths_config": [],
                     "fresh_install": True}
        _write_launches(p, data)
        return True


def remembered_launch(path, code_dir) -> dict | None:
    """What ``remember_launch`` saved for ``code_dir``, or None if that ComfyUI was never seen running."""
    if not code_dir:
        return None
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    got = data.get(os.path.realpath(str(code_dir))) if isinstance(data, dict) else None
    return got if isinstance(got, dict) else None


def launch_flags(launch: dict) -> list[str]:
    """ComfyUI command-line flags that reproduce a remembered launch's model folders."""
    flags = []
    if launch.get("base_directory"):
        flags += ["--base-directory", launch["base_directory"]]
    if launch.get("models_directory"):
        flags += ["--models-directory", launch["models_directory"]]
    yamls = [y for y in launch.get("extra_model_paths_config") or [] if y]
    if yamls:
        flags += ["--extra-model-paths-config", *yamls]
    return flags


def launch_models_dir(launch: dict | None) -> str | None:
    """The models folder a remembered launch gives ComfyUI, or None if it uses its own models/."""
    if not launch:
        return None
    if launch.get("models_directory"):
        return launch["models_directory"]
    if launch.get("base_directory"):
        return str(Path(launch["base_directory"]) / "models")
    return None


def is_sure_match(install: dict | None) -> bool:
    """The install was tied to the running ComfyUI for certain, so its launch options may be saved."""
    return bool(install) and install.get("matched_by") in SURE_MATCHES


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
        # ComfyUI reads extra_model_paths.yaml only from its code folder (next to main.py), never
        # from a --base-directory folder. Without a known code folder, the install folder is it.
        code = install.get("code_dir") or (None if install.get("launch") else install.get("base_dir"))
        if code:
            yamls.append((Path(code) / "extra_model_paths.yaml", code))
        if install.get("kind") == "desktop":
            yamls.append((Path.home() / "Library" / "Application Support" / "ComfyUI" / "extra_models_config.yaml",
                          install["base_dir"]))
        for y in install.get("extra_yamls") or []:  # from its command line (--extra-model-paths-config)
            yamls.append((Path(y), Path(y).parent))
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


def version_of(name: str) -> tuple:
    """The version in a file name, e.g. ``ltxv-2b-0.9.6-dev`` -> (0, 9, 6); () if there is none."""
    m = re.search(r"(?<![a-z0-9])v?(\d+(?:\.\d+)+)", _base(name).lower())
    if not m:
        m = re.search(r"(?:^|[-_ ])v(\d+)(?![\d])", _base(name).lower())  # e.g. "..._v9_..."
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def match_file(want: dict, installed: dict, overrides: dict | None = None) -> str | None:
    """The installed name (as ComfyUI wants it, with any subfolder) to use for ``want``, or None.

    Order: an explicit override from settings, the exact name, then the file's ``match`` patterns
    (shell-style, case-insensitive, file name only). When several files match one pattern, the
    newest version wins (older ones are still used if they're all there is). fp8 copies are
    skipped, except for files marked ``allow_fp8`` where one is used only if nothing else matches.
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
            hits = [n for n in pool if fnmatch.fnmatchcase(_base(n).lower(), pat)
                    and (fp8_ok or not _is_fp8(n)) and not any(a in _base(n).lower() for a in avoid)]
            if hits:  # newest version first; the pool is sorted, so ties stay in name order
                return max(hits, key=lambda n: (version_of(n), -hits.index(n)))
    return None


def near_misses(want: dict, installed: dict) -> list[str]:
    """Installed copies of the same weights that were left out on purpose: an fp8 copy, or a
    variant ruled out by an ``avoid`` word (Lightning, distilled...). Only files matching the
    wanted file's own ``match`` patterns count, so unrelated files that merely share a first
    word (e.g. any ``ltx*`` or ``wan*`` file) are never suggested."""
    pats = [p.lower() for p in want.get("match", ())]
    if not pats:
        return []
    out = []
    for f in folder_variants(want["folder"]):
        for n in sorted(installed.get(f, ())):
            b = _base(n).lower()
            if n not in out and b != want["name"].lower() and any(fnmatch.fnmatchcase(b, p) for p in pats):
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

def _shell_quote(path: str) -> str:
    """A path for a command to copy into Terminal: in double quotes when that's safe, else shell-quoted."""
    return f'"{path}"' if not re.search(r'["$`\\!]', path) else shlex.quote(path)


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
    ap.add_argument("--remember-launch", metavar="FILE",
                    help="if ComfyUI is running, save how it was started (its model-folder options) to FILE")
    ap.add_argument("--remember-fresh-install", metavar="FILE",
                    help="record in FILE that --comfy-dir (just installed) starts with no model-folder options")
    ap.add_argument("--launch-file", metavar="FILE",
                    help="with several installs and none running, use the one last seen running in FILE")
    ap.add_argument("--running-other", metavar="URL",
                    help="say so if the ComfyUI answering at URL is not the install in --chosen (start.sh)")
    ap.add_argument("--chosen", action="append", default=[], metavar="DIR",
                    help="with --running-other: a folder of the install that was chosen (code or data folder)")
    ap.add_argument("--launch-flags", metavar="FILE",
                    help="print LAUNCH_KNOWN / LAUNCH_ARGS / LAUNCH_MODELS_DIR (shell) for --comfy-dir from FILE; "
                         "exit 4 if never seen")
    args = ap.parse_args(argv)
    if args.extra_paths_yaml:
        Path(args.extra_paths_yaml[1]).write_text(extra_paths_yaml(args.extra_paths_yaml[0]))
        return 0
    if args.remember_launch:
        launch = running_launch(args.comfy_url)
        if not remember_launch(args.remember_launch, launch):
            return 1
        flags = launch_flags(launch)
        print("ComfyUI was started with: " + (" ".join(shlex.quote(f) for f in flags) if flags
                                             else "no model-folder options") + " (remembered for next time)")
        return 0
    if args.remember_fresh_install:
        if not remember_fresh_install(args.remember_fresh_install, args.comfy_dir):
            print(f"No ComfyUI at {args.comfy_dir}", file=sys.stderr)
            return 1
        return 0
    if args.launch_flags:
        got = remembered_launch(args.launch_flags, args.comfy_dir)
        if got is None:
            print("LAUNCH_KNOWN=0")
            print("LAUNCH_ARGS=()")
            print("LAUNCH_MODELS_DIR=''")
            print("LAUNCH_BY=''")
            print("LAUNCH_PORT=''")
            return 4
        print("LAUNCH_KNOWN=1")
        # Who started it last time: "desktop" (the ComfyUI app) or "terminal".
        print("LAUNCH_BY=" + shlex.quote(got.get("started_by") or ("" if got.get("fresh_install") else "terminal")))
        print("LAUNCH_ARGS=(" + " ".join(shlex.quote(f) for f in launch_flags(got)) + ")")
        # The models folder it starts with: --models-directory, else <--base-directory>/models, else ''
        # (its own models/ folder).
        print("LAUNCH_MODELS_DIR=" + shlex.quote(launch_models_dir(got) or ""))
        # The port in the address it answered on last time (the desktop app may use 8188 or 8000).
        print("LAUNCH_PORT=" + shlex.quote(str(_port(got["url"])) if got.get("url") else ""))
        return 0
    if args.running_other:
        msg = running_other(args.running_other, args.chosen)
        if msg:
            print(msg)
            return 5
        return 0
    try:
        best, installs, why = pick_install(args.comfy_dir, args.comfy_url, search_depth=0 if args.no_search else 3,
                                           launch_file=args.launch_file)
    except AmbiguousInstall as e:
        installs, best, why = e.installs, None, ""
        _, reason = last_running(installs, args.launch_file) if args.launch_file else (None, "")
        print("Found more than one ComfyUI, and none of them is running, so I won't guess"
              + (f" ({reason})" if reason else "") + ":", file=sys.stderr)
        for n, i in enumerate(installs, 1):
            print(f"  {n}. {_describe(i)}", file=sys.stderr)
        if args.ask and sys.stdin.isatty():
            sys.stderr.write(f"Which one should the studio use? [1-{len(installs)}, or Enter to stop] ")
            sys.stderr.flush()
            ans = sys.stdin.readline().strip()  # prompt on stderr: scripts capture stdout
            if ans.isdigit() and 1 <= int(ans) <= len(installs):
                best, why = installs[int(ans) - 1], "you chose it"
        if not best:
            if args.launch_file:   # called by start.sh: the exact command for each
                print("Choose one by starting the studio with it (the quotes keep spaces in the path safe):",
                      file=sys.stderr)
                for i in installs:
                    print(f"  COMFY_DIR={_shell_quote(i.get('code_dir') or i['base_dir'])} ./scripts/start.sh",
                          file=sys.stderr)
                print("or keep that choice for next time: ./scripts/setup_mac.sh --comfy-dir \"/path/to/it\". "
                      "Starting the one you use once also works: it is remembered.", file=sys.stderr)
            else:
                print('Start the one you use, or pass --comfy-dir "/path/to/it" (quotes keep spaces safe).',
                      file=sys.stderr)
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
        _, running_url = find_running(args.comfy_url)
        env = {"COMFY_DIR": best["code_dir"] or "", "COMFY_BASE_DIR": best["base_dir"],
               "COMFY_PYTHON": best["python"] or "", "COMFY_KIND": best["kind"],
               "COMFY_DEFAULT_PORT": str(best["default_port"]),
               "COMFY_RUNNING_URL": running_url or ""}  # a ComfyUI answering on 8188 or 8000, if any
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
