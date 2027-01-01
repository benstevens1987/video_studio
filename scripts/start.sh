#!/usr/bin/env bash
# Start ComfyUI (if it isn't already running) and the studio, then open the browser.
#
#   ./scripts/start.sh            # real generation
#   ./scripts/start.sh --mock     # demo mode: no ComfyUI, placeholder outputs
#
# Env: COMFY_DIR (default ~/ComfyUI), COMFY_PORT (8188), STUDIO_PORT (8000),
#      COMFY_ARGS (extra ComfyUI flags, e.g. "--force-fp16")
set -euo pipefail

COMFY_DIR="${COMFY_DIR:-$HOME/ComfyUI}"
COMFY_PORT="${COMFY_PORT:-8188}"
STUDIO_PORT="${STUDIO_PORT:-8000}"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$REPO_DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"
mkdir -p "$REPO_DIR/data"

COMFY_PID=""
cleanup() { [[ -n "$COMFY_PID" ]] && kill "$COMFY_PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

if [[ "${1:-}" != "--mock" ]]; then
  if curl -fsS "http://127.0.0.1:$COMFY_PORT/system_stats" >/dev/null 2>&1; then
    echo "ComfyUI already running on :$COMFY_PORT"
  elif [[ -x "$COMFY_DIR/venv/bin/python" ]]; then
    echo "Starting ComfyUI ($COMFY_DIR) on :$COMFY_PORT - log: data/comfyui.log"
    (
      cd "$COMFY_DIR"
      # MPS fallback lets the few ops Metal lacks run on the CPU instead of erroring.
      PYTORCH_ENABLE_MPS_FALLBACK=1 exec ./venv/bin/python main.py --listen 127.0.0.1 --port "$COMFY_PORT" \
        ${COMFY_ARGS:-}
    ) >"$REPO_DIR/data/comfyui.log" 2>&1 &
    COMFY_PID=$!
    for _ in $(seq 1 90); do
      curl -fsS "http://127.0.0.1:$COMFY_PORT/system_stats" >/dev/null 2>&1 && break
      sleep 1
    done
  else
    echo "ComfyUI not found at $COMFY_DIR - run ./scripts/setup_mac.sh, or use --mock for demo mode."
  fi
  ARGS=(--comfy-url "http://127.0.0.1:$COMFY_PORT")
else
  ARGS=(--mock)
fi

( sleep 1.5; command -v open >/dev/null && open "http://127.0.0.1:$STUDIO_PORT" ) &
cd "$REPO_DIR"
"$PY" -m studio.server --port "$STUDIO_PORT" --data-dir data "${ARGS[@]}"
