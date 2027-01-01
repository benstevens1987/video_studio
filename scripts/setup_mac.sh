#!/usr/bin/env bash
# One-time setup for Apple-silicon Macs (built around a MacBook Pro M1 Max).
#
#   ./scripts/setup_mac.sh                 # ComfyUI + custom nodes + studio deps
#   ./scripts/setup_mac.sh --models starter   # ...and download the starter models (~30 GB)
#
# Env: COMFY_DIR (default ~/ComfyUI)
set -euo pipefail

COMFY_DIR="${COMFY_DIR:-$HOME/ComfyUI}"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PRESET=""
if [[ "${1:-}" == "--models" ]]; then PRESET="${2:-starter}"; fi

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
  echo "This script is for Apple-silicon Macs (arm64 macOS)." >&2
  exit 1
fi

if ! command -v brew >/dev/null; then
  echo "Homebrew is required: https://brew.sh" >&2
  exit 1
fi

echo "==> Installing system tools (python 3.12, git, ffmpeg)"
brew list python@3.12 >/dev/null 2>&1 || brew install python@3.12
brew list git >/dev/null 2>&1 || brew install git
brew list ffmpeg >/dev/null 2>&1 || brew install ffmpeg
PY="$(brew --prefix python@3.12)/bin/python3.12"

echo "==> ComfyUI in $COMFY_DIR"
if [[ ! -d "$COMFY_DIR/.git" ]]; then
  git clone https://github.com/comfyanonymous/ComfyUI.git "$COMFY_DIR"
else
  git -C "$COMFY_DIR" pull --ff-only || echo "   (couldn't fast-forward ComfyUI; leaving it as is)"
fi
if [[ ! -d "$COMFY_DIR/venv" ]]; then
  "$PY" -m venv "$COMFY_DIR/venv"
fi
# shellcheck disable=SC1091
source "$COMFY_DIR/venv/bin/activate"
python -m pip install --upgrade pip wheel
# Stable PyTorch wheels for macOS include the Metal (MPS) backend.
python -m pip install torch torchvision torchaudio
python -m pip install -r "$COMFY_DIR/requirements.txt"

echo "==> Custom nodes"
mkdir -p "$COMFY_DIR/custom_nodes"
if [[ ! -d "$COMFY_DIR/custom_nodes/ComfyUI-GGUF" ]]; then
  git clone https://github.com/city96/ComfyUI-GGUF.git "$COMFY_DIR/custom_nodes/ComfyUI-GGUF"
fi
python -m pip install -r "$COMFY_DIR/custom_nodes/ComfyUI-GGUF/requirements.txt"
deactivate

echo "==> Studio environment ($REPO_DIR/.venv)"
if [[ ! -d "$REPO_DIR/.venv" ]]; then
  "$PY" -m venv "$REPO_DIR/.venv"
fi
"$REPO_DIR/.venv/bin/python" -m pip install --upgrade pip
"$REPO_DIR/.venv/bin/python" -m pip install -r "$REPO_DIR/requirements.txt"

if [[ -n "$PRESET" ]]; then
  echo "==> Downloading models (preset: $PRESET)"
  COMFY_DIR="$COMFY_DIR" "$REPO_DIR/.venv/bin/python" "$REPO_DIR/scripts/download_models.py" --preset "$PRESET"
fi

cat <<EOF

Setup complete.
  Start everything:   ./scripts/start.sh
  Download models:    .venv/bin/python scripts/download_models.py --list
  Director (Claude):  export ANTHROPIC_API_KEY=sk-ant-...   (or paste it in the studio's Settings)
EOF
