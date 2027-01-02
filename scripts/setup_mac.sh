#!/usr/bin/env bash
# One-time setup for Apple-silicon Macs (built around a MacBook Pro M1 Max).
#
# Uses the ComfyUI you already have. It looks in the usual places (~/ComfyUI,
# ~/Documents/ComfyUI, the ComfyUI desktop app, Pinokio, a shallow search of your
# home folder) and records where it is in data/settings.json. It doesn't pull,
# reinstall or change that ComfyUI, and it downloads no models unless you ask.
#
#   ./scripts/setup_mac.sh                                  # find your ComfyUI + set up the studio
#   ./scripts/setup_mac.sh --comfy-dir "/Volumes/AI Drive/ComfyUI"      # use this one
#   ./scripts/setup_mac.sh --models-dir "/Volumes/AI Drive/models"      # models live somewhere else
#   ./scripts/setup_mac.sh --install-comfyui                # no ComfyUI yet: install a fresh one in ~/ComfyUI
#   ./scripts/setup_mac.sh --with-gguf                      # also add the ComfyUI-GGUF node (FLUX / Wan 14B)
#   ./scripts/setup_mac.sh --update-comfyui                 # also git-pull your ComfyUI (off by default)
#   ./scripts/setup_mac.sh --models starter                 # also download the starter models (~30 GB)
#
# Env: COMFY_DIR, COMFY_MODELS_DIR work the same as --comfy-dir / --models-dir.
# Works with macOS's own bash 3.2.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
COMFY_DIR="${COMFY_DIR:-}"
MODELS_DIR="${COMFY_MODELS_DIR:-}"
INSTALL=0; UPDATE=0; GGUF=0; PRESET=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --comfy-dir) COMFY_DIR="${2:?--comfy-dir needs a path}"; shift 2 ;;
    --models-dir) MODELS_DIR="${2:?--models-dir needs a path}"; shift 2 ;;
    --install-comfyui) INSTALL=1; shift ;;
    --update-comfyui) UPDATE=1; shift ;;
    --with-gguf) GGUF=1; shift ;;
    --models) if [[ -n "${2:-}" && "${2:-}" != --* ]]; then PRESET="$2"; shift 2; else PRESET="starter"; shift; fi ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
  echo "This script is for Apple-silicon Macs (arm64 macOS)." >&2
  exit 1
fi
if ! command -v brew >/dev/null; then
  echo "Homebrew is required: https://brew.sh" >&2
  exit 1
fi

# pip install into the environment of the given python. A venv made by uv has no pip in it: then uv
# installs into it (or, without uv, pip is added with ensurepip first).
pip_into() {
  local py="$1"
  shift
  if "$py" -m pip --version >/dev/null 2>&1; then
    "$py" -m pip install "$@"
  elif command -v uv >/dev/null 2>&1; then
    echo "   ($py has no pip, as in a venv made by uv: installing with uv)"
    uv pip install --python "$py" "$@"
  elif "$py" -m ensurepip --upgrade >/dev/null 2>&1; then
    "$py" -m pip install "$@"
  else
    echo "   $py has no pip, and uv isn't installed to use instead." >&2
    echo "   Install uv (brew install uv), or delete that environment and run this again." >&2
    return 1
  fi
}

echo "==> System tools (python 3.12, ffmpeg)"
brew list python@3.12 >/dev/null 2>&1 || brew install python@3.12
brew list ffmpeg >/dev/null 2>&1 || brew install ffmpeg
PY="$(brew --prefix python@3.12)/bin/python3.12"

echo "==> Looking for your ComfyUI"
# Several installs and none running: it lists them and asks (it never guesses). Exit 3 = not chosen.
RC=0
FIND=(--env --ask)
if [[ -n "$COMFY_DIR" ]]; then FIND+=(--comfy-dir "$COMFY_DIR"); fi
FOUND_ENV="$(cd "$REPO_DIR" && "$PY" -m studio.local_comfy ${FIND[@]+"${FIND[@]}"})" || RC=$?
if [[ "$RC" == 3 ]]; then
  echo "Stopped without changing anything. Re-run with the one you use, e.g.:" >&2
  echo "  ./scripts/setup_mac.sh --comfy-dir \"/path/to/ComfyUI\"" >&2
  exit 1
fi
COMFY_KIND=""; COMFY_BASE_DIR=""; COMFY_PYTHON=""; COMFY_RUNNING_URL=""
if [[ -n "$FOUND_ENV" ]]; then
  eval "$FOUND_ENV"   # shell-quoted KEY=value lines from studio.local_comfy (spaces are safe)
  (cd "$REPO_DIR" && "$PY" -m studio.local_comfy --no-search --comfy-dir "${COMFY_DIR:-$COMFY_BASE_DIR}" | sed 's/^/   /')
  if [[ -n "$COMFY_RUNNING_URL" ]]; then
    # Remember its model-folder options (--base-directory / --models-directory /
    # --extra-model-paths-config) for start.sh.
    mkdir -p "$REPO_DIR/data"
    (cd "$REPO_DIR" && "$PY" -m studio.local_comfy --remember-launch "$REPO_DIR/data/comfy_launch.json" \
      --comfy-url "$COMFY_RUNNING_URL" --comfy-dir "${COMFY_DIR:-$COMFY_BASE_DIR}" | sed 's/^/   /') || true
  fi
elif [[ -n "$COMFY_DIR" && "$INSTALL" != 1 ]]; then
  echo "   No ComfyUI at: $COMFY_DIR" >&2
  echo "   Check the path, or add --install-comfyui to install a new one there." >&2
  exit 1
fi

if [[ -z "$FOUND_ENV" && "$INSTALL" == 1 ]]; then
  COMFY_DIR="${COMFY_DIR:-$HOME/ComfyUI}"
  echo "==> Installing a new ComfyUI in $COMFY_DIR (you asked for --install-comfyui)"
  brew list git >/dev/null 2>&1 || brew install git
  if [[ -e "$COMFY_DIR" && ! -d "$COMFY_DIR/.git" ]]; then
    echo "   $COMFY_DIR exists but isn't a ComfyUI checkout; not touching it." >&2
    exit 1
  fi
  [[ -d "$COMFY_DIR/.git" ]] || git clone https://github.com/comfyanonymous/ComfyUI.git "$COMFY_DIR"
  [[ -d "$COMFY_DIR/venv" ]] || "$PY" -m venv "$COMFY_DIR/venv"
  pip_into "$COMFY_DIR/venv/bin/python" --upgrade pip wheel
  # Stable PyTorch wheels for macOS include the Metal (MPS) backend.
  pip_into "$COMFY_DIR/venv/bin/python" torch torchvision torchaudio
  pip_into "$COMFY_DIR/venv/bin/python" -r "$COMFY_DIR/requirements.txt"
  GGUF=1
  eval "$(cd "$REPO_DIR" && "$PY" -m studio.local_comfy --env --no-search --comfy-dir "$COMFY_DIR")"
  # A fresh install has no shared models folder on its command line: tell start.sh it may start it
  # with no extra options (otherwise it would wait to see how you start it).
  mkdir -p "$REPO_DIR/data"
  (cd "$REPO_DIR" && "$PY" -m studio.local_comfy --remember-fresh-install "$REPO_DIR/data/comfy_launch.json" \
    --comfy-dir "$COMFY_DIR")
fi

if [[ -n "$COMFY_BASE_DIR" ]]; then
  CODE_DIR="${COMFY_DIR:-}"
  if [[ "$UPDATE" == 1 ]]; then
    if [[ -n "$CODE_DIR" && -d "$CODE_DIR/.git" ]]; then
      echo "==> Updating ComfyUI (git pull, you asked for --update-comfyui)"
      git -C "$CODE_DIR" pull --ff-only || echo "   (couldn't fast-forward; left as is)"
    else
      echo "   --update-comfyui: this ComfyUI isn't a git checkout; update it the way you installed it."
    fi
  fi
  if [[ "$GGUF" == 1 ]]; then
    NODES="$COMFY_BASE_DIR/custom_nodes"
    if [[ -d "$NODES/ComfyUI-GGUF" ]]; then
      echo "   ComfyUI-GGUF node: already there"
    elif [[ -n "$COMFY_PYTHON" ]]; then
      echo "==> Adding the ComfyUI-GGUF custom node"
      brew list git >/dev/null 2>&1 || brew install git
      mkdir -p "$NODES"
      git clone https://github.com/city96/ComfyUI-GGUF.git "$NODES/ComfyUI-GGUF"
      pip_into "$COMFY_PYTHON" -r "$NODES/ComfyUI-GGUF/requirements.txt"
    else
      echo "   Couldn't find ComfyUI's Python, so the GGUF node wasn't added. Install 'ComfyUI-GGUF' from ComfyUI's Manager."
    fi
  fi
fi

echo "==> Studio environment ($REPO_DIR/.venv)"
# A .venv made by uv (uv venv / uv sync) is used as it is: it has no pip, so uv installs into it.
[[ -x "$REPO_DIR/.venv/bin/python" ]] || "$PY" -m venv "$REPO_DIR/.venv"
if "$REPO_DIR/.venv/bin/python" -m pip --version >/dev/null 2>&1; then
  "$REPO_DIR/.venv/bin/python" -m pip install --upgrade pip >/dev/null
fi
pip_into "$REPO_DIR/.venv/bin/python" -r "$REPO_DIR/requirements.txt"

mkdir -p "$REPO_DIR/data"
if [[ -n "$COMFY_BASE_DIR" ]]; then
  # models_dir is saved only if you gave one; otherwise the studio reads ComfyUI's own models/ folder
  # plus every folder in its extra_model_paths.yaml (e.g. a shared models folder).
  PORT="${COMFY_DEFAULT_PORT:-8188}"
  # A git checkout is recorded by its code folder; the desktop app by its data folder.
  SAVE_DIR="$COMFY_BASE_DIR"
  if [[ "$COMFY_KIND" != "desktop" && -n "$COMFY_DIR" ]]; then SAVE_DIR="$COMFY_DIR"; fi
  (cd "$REPO_DIR" && "$REPO_DIR/.venv/bin/python" - \
      "$SAVE_DIR" "$MODELS_DIR" "$PORT" "$COMFY_RUNNING_URL" <<'PYEOF'
import sys
from studio.settings import Settings
base, models, port, running = sys.argv[1:5]
s = Settings("data")
patch = {"comfy_dir": base}
if models:
    patch["models_dir"] = models
if s.get("comfy_url") in ("http://127.0.0.1:8188", "http://127.0.0.1:8000"):
    # Where it answers now (8188 for a git checkout, 8000 for the desktop app), else its usual port.
    patch["comfy_url"] = running or f"http://127.0.0.1:{port}"
s.update(patch)
print(f"   Saved to data/settings.json: comfy_dir={base!r}" + (f", models_dir={models!r}" if models else "")
      + f", comfy_url={patch.get('comfy_url', s.get('comfy_url'))!r}")
PYEOF
  )
  echo "==> Your models"
  "$REPO_DIR/.venv/bin/python" "$REPO_DIR/scripts/models_status.py" || true
else
  cat <<EOF

No existing ComfyUI was found, and nothing was installed.
  - If you have one, run:  ./scripts/setup_mac.sh --comfy-dir "/path/to/ComfyUI"
  - To install a new one:  ./scripts/setup_mac.sh --install-comfyui
EOF
fi

if [[ -n "$PRESET" ]]; then
  echo "==> Downloading models (preset: $PRESET, you asked for --models)"
  "$REPO_DIR/.venv/bin/python" "$REPO_DIR/scripts/download_models.py" --preset "$PRESET"
fi

cat <<EOF

Setup complete. Nothing was downloaded${PRESET:+ except the '$PRESET' models you asked for}.
  Test run (1 image + 1 clip):  .venv/bin/python scripts/real_test.py
  Start the studio:             ./scripts/start.sh
  Installed / missing models:   .venv/bin/python scripts/models_status.py
  Director, on your own plan (no API key), either one:
    Claude:   install Claude Code, run  claude  in Terminal and sign in with your Claude account
    ChatGPT:  brew install codex, then  codex login  and choose Sign in with ChatGPT
  Director, billed per use (optional): the Claude API key in the studio's Settings (director "claude")
EOF
