#!/usr/bin/env bash
# Start the studio against your ComfyUI (starting ComfyUI first if it isn't running), then open the browser.
#
#   ./scripts/start.sh            # real generation
#   ./scripts/start.sh --mock     # demo mode: no ComfyUI, placeholder outputs
#
# Uses the ComfyUI recorded by setup_mac.sh (data/settings.json), else finds it.
# If ComfyUI is already running (however you started it), it's used as is, and the model-folder
# options on its command line (--base-directory, --models-directory, --extra-model-paths-config) are
# remembered in data/comfy_launch.json. If this script has to start ComfyUI itself, it uses those remembered
# options; if it has never seen your ComfyUI running, it asks you to start ComfyUI the usual way
# once, rather than start it without your shared models folder. (COMFY_START=plain starts it with
# no extra options anyway.)
# Several installs (e.g. ~/ComfyUI-Installs/ComfyUI and ~/ComfyUI-Installs/Personal Video) and none running:
# it starts the one last seen running (data/comfy_launch.json keeps when), the way it was started then
# (from Terminal, or by the ComfyUI desktop app). If that can't be told, it says so, prints the exact
# COMFY_DIR="..." ./scripts/start.sh command for each, and stops without opening the studio.
# The desktop app (called "ComfyUI" or "Comfy Desktop") may answer on 8188 or 8000: without COMFY_PORT it
# waits for the port it answered on last time (data/comfy_launch.json) or whichever of 8188 and 8000 answers
# first as ComfyUI, and the studio uses that one. If the app isn't there, it's started from Terminal.
# Env: COMFY_DIR, COMFY_MODELS_DIR (override the saved folders for this run), COMFY_PORT (only wait for
#      this port), STUDIO_PORT (8000, or 8010 if ComfyUI has 8000),
#      COMFY_ARGS (extra ComfyUI flags, e.g. "--force-fp16")
# Works with macOS's own bash 3.2.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$REPO_DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"
mkdir -p "$REPO_DIR/data"

saved() {  # a value from data/settings.json ("" if unset)
  "$PY" - "$REPO_DIR/data/settings.json" "$1" <<'PYEOF' 2>/dev/null || true
import json, sys
try:
    print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")
except (OSError, ValueError):
    print("")
PYEOF
}

# ComfyUI answers on this port (its /system_stats, so not some other app that happens to be there).
up() { curl -fsS --max-time 3 "http://127.0.0.1:$1/system_stats" 2>/dev/null | grep -q '"system"'; }
# The usual ComfyUI ports: 8188 (Terminal, and the desktop app on some Macs) and 8000 (the desktop app's own).
USUAL_PORTS="${COMFY_USUAL_PORTS:-8188 8000}"
WAIT_SECONDS="${COMFY_WAIT_SECONDS:-120}"

COMFY_PID=""
cleanup() { [[ -n "$COMFY_PID" ]] && kill "$COMFY_PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

if [[ "${1:-}" == "--mock" ]]; then
  ARGS=(--mock)
  STUDIO_PORT="${STUDIO_PORT:-8000}"
else
  COMFY_DIR="${COMFY_DIR:-$(saved comfy_dir)}"
  MODELS_DIR="${COMFY_MODELS_DIR:-$(saved models_dir)}"
  LAUNCH_FILE="$REPO_DIR/data/comfy_launch.json"
  # With several installs and none running, the one last seen running (data/comfy_launch.json) is used.
  FIND=(--env --comfy-url "http://127.0.0.1:${COMFY_PORT:-8188}" --launch-file "$LAUNCH_FILE")
  if [[ -n "$COMFY_DIR" ]]; then FIND+=(--no-search --comfy-dir "$COMFY_DIR"); fi
  FIND_RC=0
  FOUND_ENV="$(cd "$REPO_DIR" && "$PY" -m studio.local_comfy ${FIND[@]+"${FIND[@]}"})" || FIND_RC=$?
  if [[ "$FIND_RC" == 3 ]]; then
    # Several installs, none running and none known to be the last one used: it said which, and the
    # exact command to choose one. Don't open the studio without ComfyUI.
    echo "ComfyUI wasn't started, so the studio wasn't opened either."
    exit 1
  fi
  COMFY_KIND=""; COMFY_BASE_DIR=""; COMFY_PYTHON=""; COMFY_DEFAULT_PORT=8188; COMFY_RUNNING_URL=""
  [[ -n "$FOUND_ENV" ]] && eval "$FOUND_ENV"

  # Which port? An explicit COMFY_PORT, else whichever of 8188 / 8000 already answers, else the install's default.
  PORT_GIVEN="${COMFY_PORT:-}"
  if [[ -z "${COMFY_PORT:-}" ]]; then
    COMFY_PORT="$COMFY_DEFAULT_PORT"
    for p in $USUAL_PORTS; do if up "$p"; then COMFY_PORT="$p"; break; fi; done
  fi
  # How this install was last seen running (data/comfy_launch.json): its model-folder options, who started
  # it (the desktop app or Terminal) and the port it answered on.
  LAUNCH_KNOWN=0; LAUNCH_ARGS=(); LAUNCH_MODELS_DIR=""; LAUNCH_BY=""; LAUNCH_PORT=""
  INSTALL_KEY="${COMFY_DIR:-$COMFY_BASE_DIR}"
  if [[ -n "$INSTALL_KEY" ]]; then
    eval "$(cd "$REPO_DIR" && "$PY" -m studio.local_comfy --launch-flags "$LAUNCH_FILE" --comfy-dir "$INSTALL_KEY" || true)"
  fi

  # Open the desktop app (it may be called "ComfyUI" or "Comfy Desktop"). False if neither is there.
  open_desktop_app() {
    command -v open >/dev/null || return 1
    local name
    for name in "ComfyUI" "Comfy Desktop"; do
      if open -Ra "$name" 2>/dev/null; then
        echo "Opening the $name desktop app${1:+ ($1)}..."
        open -a "$name" || true
        return 0
      fi
    done
    return 1
  }
  # Wait for the desktop app's ComfyUI: on COMFY_PORT if you passed one, else on the port it answered on
  # last time, or whichever of 8188 and 8000 answers first. COMFY_PORT becomes the one that answered.
  wait_for_desktop() {
    local ports p
    if [[ -n "$PORT_GIVEN" ]]; then ports="$PORT_GIVEN"; else ports="$LAUNCH_PORT $USUAL_PORTS"; fi
    for _ in $(seq 1 "$WAIT_SECONDS"); do
      for p in $ports; do
        if up "$p"; then COMFY_PORT="$p"; echo "ComfyUI is answering on :$p."; return 0; fi
      done
      sleep 1
    done
    ports="$(echo $ports | tr ' ' '\n' | awk '!seen[$0]++' | sed 's/^/:/' | paste -sd' ' -)"
    echo "The ComfyUI desktop app didn't answer on $ports within $WAIT_SECONDS seconds."
    echo "  1. Check the app finished starting (it may be showing a window or asking a question)."
    echo "  2. Then run ./scripts/start.sh again."
    echo "  If it uses another port, pass it: COMFY_PORT=<port> ./scripts/start.sh"
    echo "The studio opens anyway and carries on by itself once ComfyUI answers on :$COMFY_PORT."
    return 1
  }

  WANT_DESKTOP=0
  if [[ "$COMFY_KIND" == "desktop" || "$LAUNCH_BY" == "desktop" ]]; then WANT_DESKTOP=1; fi
  if up "$COMFY_PORT"; then
    echo "ComfyUI already running on :$COMFY_PORT - using it as is."
    REMEMBER=(--remember-launch "$LAUNCH_FILE" --comfy-url "http://127.0.0.1:$COMFY_PORT")
    if [[ -n "$COMFY_DIR" ]]; then REMEMBER+=(--comfy-dir "$COMFY_DIR"); fi
    (cd "$REPO_DIR" && "$PY" -m studio.local_comfy ${REMEMBER[@]+"${REMEMBER[@]}"} | sed 's/^/   /') || true
  elif [[ "$WANT_DESKTOP" == 1 ]] && open_desktop_app "$( [[ "$LAUNCH_BY" == desktop ]] && echo "it started ${INSTALL_KEY} last time" )"; then
    wait_for_desktop || true
  elif [[ -n "$COMFY_DIR" && -n "$COMFY_PYTHON" ]]; then
    # Start it the way it was last seen running, so it gets the same shared models folder.
    # LAUNCH_ARGS passes --base-directory / --models-directory / --extra-model-paths-config again.
    # ComfyUI's models folder as it will be started: its --models-directory (e.g. a shared folder
    # outside the install), else <base directory>/models.
    OWN_MODELS="${LAUNCH_MODELS_DIR:-$COMFY_BASE_DIR/models}"
    EXTRA=()
    if [[ -n "$MODELS_DIR" && "$(cd "$MODELS_DIR" 2>/dev/null && pwd -P)" != "$(cd "$OWN_MODELS" 2>/dev/null && pwd -P)" ]]; then
      # The studio's models folder setting is outside ComfyUI's own folder: point ComfyUI at it too
      # (its own files are left alone).
      "$PY" -m studio.local_comfy --extra-paths-yaml "$MODELS_DIR" "$REPO_DIR/data/extra_model_paths.yaml"
      EXTRA=(--extra-model-paths-config "$REPO_DIR/data/extra_model_paths.yaml")
    fi
    if [[ "$LAUNCH_KNOWN" != 1 && "${COMFY_START:-}" != "plain" ]]; then
      echo "ComfyUI isn't running, and I haven't seen how you usually start it ($COMFY_DIR)."
      echo "It may read your shared models folder from its command line (--models-directory,"
      echo "--extra-model-paths-config or --base-directory), so I won't start it without those and risk"
      echo "it missing your models."
      echo "  1. Start ComfyUI the way you usually do and wait until it's ready."
      echo "  2. Run ./scripts/start.sh again: it will use it, and remember how it was started for next time."
      echo "(If you start it with no extra options, COMFY_START=plain ./scripts/start.sh starts it for you.)"
      exit 1
    fi
    if [[ "$LAUNCH_KNOWN" == 1 && -n "${LAUNCH_ARGS[*]+set}" ]]; then
      echo "Starting ComfyUI with the options it had last time: ${LAUNCH_ARGS[*]}"
    fi
    echo "Starting ComfyUI ($COMFY_DIR) on :$COMFY_PORT - log: data/comfyui.log"
    (
      cd "$COMFY_DIR"
      # MPS fallback lets the few ops Metal lacks run on the CPU instead of erroring.
      # ${A[@]+"${A[@]}"}: an empty array is an "unbound variable" under set -u in macOS's bash 3.2.
      # shellcheck disable=SC2086
      PYTORCH_ENABLE_MPS_FALLBACK=1 exec "$COMFY_PYTHON" main.py --listen 127.0.0.1 --port "$COMFY_PORT" \
        ${LAUNCH_ARGS[@]+"${LAUNCH_ARGS[@]}"} ${EXTRA[@]+"${EXTRA[@]}"} ${COMFY_ARGS:-}
    ) >"$REPO_DIR/data/comfyui.log" 2>&1 &
    COMFY_PID=$!
    for _ in $(seq 1 "$WAIT_SECONDS"); do up "$COMFY_PORT" && break; sleep 1; done
    up "$COMFY_PORT" || echo "ComfyUI didn't answer within $WAIT_SECONDS seconds; see data/comfyui.log."
  else
    echo "ComfyUI isn't running and I don't know how to start it. Start it the way you usually do, then run this again."
    echo "(Or run ./scripts/setup_mac.sh --comfy-dir \"/path/to/ComfyUI\" so I can find it. Use --mock for demo mode.)"
  fi
  # The ComfyUI that answered may be another install than the one chosen (e.g. the desktop app opened its
  # own): say so, the studio uses the one that answered.
  if up "$COMFY_PORT"; then
    OTHER=(--running-other "http://127.0.0.1:$COMFY_PORT")
    for d in "$COMFY_DIR" "$COMFY_BASE_DIR"; do [[ -n "$d" ]] && OTHER+=(--chosen "$d"); done
    (cd "$REPO_DIR" && "$PY" -m studio.local_comfy ${OTHER[@]+"${OTHER[@]}"}) || true
  fi
  ARGS=(--comfy-url "http://127.0.0.1:$COMFY_PORT")
  # Tell the studio which install this is (this run only; not saved). The desktop app's code lives
  # inside the .app, so for it the data folder is what identifies the install.
  if [[ "$COMFY_KIND" == "desktop" ]]; then export COMFY_DIR="$COMFY_BASE_DIR"
  elif [[ -n "$COMFY_DIR" ]]; then export COMFY_DIR; fi
  # The desktop app's ComfyUI takes port 8000, so the studio moves to 8010.
  if [[ -z "${STUDIO_PORT:-}" ]]; then
    STUDIO_PORT=8000
    [[ "$COMFY_PORT" == 8000 ]] && STUDIO_PORT=8010
  fi
fi

( sleep 1.5; command -v open >/dev/null && open "http://127.0.0.1:$STUDIO_PORT" ) &
cd "$REPO_DIR"
"$PY" -m studio.server --port "$STUDIO_PORT" --data-dir data ${ARGS[@]+"${ARGS[@]}"}
