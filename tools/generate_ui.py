#!/usr/bin/env python3
"""Have ChatGPT build (or revise) the studio's browser UI.

The UI is deliberately designed and written by ChatGPT from ``docs/UI_BRIEF.md`` and
``docs/API.md``. Two ways to run it:

1. Via the OpenAI API (needs OPENAI_API_KEY):
       python3 tools/generate_ui.py                       # build from the brief
       python3 tools/generate_ui.py --revise "make the queue a slide-over panel"
       OPENAI_MODEL=gpt-5 python3 tools/generate_ui.py    # choose the model

2. Via the ChatGPT app (no API key):
       python3 tools/generate_ui.py --print-prompt | pbcopy     # paste into ChatGPT
       pbpaste > reply.txt && python3 tools/generate_ui.py --from-file reply.txt

Either way the reply must contain ``=== FILE: name ===`` ... ``=== END FILE ===`` blocks.
The files are written to ``studio/static/``; the previous UI is backed up to
``data/ui_backups/<timestamp>/``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "studio" / "static"
FILES = ("index.html", "styles.css", "app.js")
BLOCK = re.compile(r"^=== FILE: ([\w.\-]+) ===\n(.*?)\n^=== END FILE ===", re.S | re.M)

SYSTEM = ("You are a world-class product designer and senior front-end engineer. You design "
          "beautiful, modern, highly usable interfaces and ship complete, working vanilla "
          "HTML/CSS/JS with no dependencies.")


def build_prompt(revise: str | None) -> str:
    brief = (ROOT / "docs" / "UI_BRIEF.md").read_text()
    api = (ROOT / "docs" / "API.md").read_text()
    parts = [brief, "\n\n---\n\n# docs/API.md\n\n", api]
    if revise:
        parts.append("\n\n---\n\n# Current UI files\n\n")
        for name in FILES:
            path = STATIC / name
            if path.exists():
                parts.append(f"=== FILE: {name} ===\n{path.read_text()}\n=== END FILE ===\n")
        parts.append(f"\n\n# Revision request\n\n{revise}\n\nApply this change to the current UI and "
                     "return all three files in full in the same format.")
    return "".join(parts)


def call_openai(prompt: str, model: str) -> str:
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise SystemExit("Set OPENAI_API_KEY, or use --print-prompt / --from-file with the ChatGPT app.")
    body = {"model": model, "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
            "max_completion_tokens": int(os.environ.get("OPENAI_MAX_TOKENS", "100000"))}
    req = urllib.request.Request(
        os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    print(f"Asking {model} to build the UI (this can take several minutes)…", file=sys.stderr)
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=1800) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise SystemExit(f"OpenAI API error {e.code}: {e.read().decode(errors='replace')[:1000]}")
    choice = data["choices"][0]
    if choice.get("finish_reason") == "length":
        print("Warning: the reply hit the token limit and may be cut off.", file=sys.stderr)
    usage = data.get("usage") or {}
    print(f"Done in {time.time() - start:.0f}s · tokens in {usage.get('prompt_tokens')} "
          f"out {usage.get('completion_tokens')}", file=sys.stderr)
    return choice["message"]["content"] or ""


def parse(reply: str) -> dict[str, str]:
    files = {name: body for name, body in BLOCK.findall(reply.replace("\r\n", "\n"))}
    missing = [f for f in FILES if f not in files]
    if missing:
        raise SystemExit(f"The reply is missing: {', '.join(missing)}. Ask ChatGPT to return all three files "
                         "in the === FILE: … === format.")
    if "app.js" not in files["index.html"] or "styles.css" not in files["index.html"]:
        print("Warning: index.html doesn't reference app.js and styles.css.", file=sys.stderr)
    return files


def check_js(code: str) -> None:
    node = shutil.which("node")
    if not node:
        return
    tmp = ROOT / "data" / "_ui_check.mjs"
    tmp.parent.mkdir(exist_ok=True)
    tmp.write_text(code)
    try:
        r = subprocess.run([node, "--check", str(tmp)], capture_output=True, text=True)
        if r.returncode:
            print("Warning: app.js has a syntax error:\n" + r.stderr[-1500:], file=sys.stderr)
    finally:
        tmp.unlink(missing_ok=True)


def install(files: dict[str, str]) -> None:
    backup = ROOT / "data" / "ui_backups" / time.strftime("%Y%m%d-%H%M%S")
    backup.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        if (STATIC / name).exists():
            shutil.copy2(STATIC / name, backup / name)
    for name, body in files.items():
        if "/" in name or name.startswith("."):
            continue
        (STATIC / name).write_text(body.rstrip() + "\n")
    print(f"Wrote {', '.join(files)} to {STATIC} (previous UI backed up to {backup}).")
    print("Reload http://127.0.0.1:8000 to see it.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--revise", help="describe a change to apply to the current UI")
    ap.add_argument("--print-prompt", action="store_true", help="print the prompt to paste into ChatGPT")
    ap.add_argument("--from-file", help="install the UI from a saved ChatGPT reply")
    ap.add_argument("--model", default=os.environ.get("OPENAI_MODEL", "gpt-5"))
    args = ap.parse_args()

    if args.print_prompt:
        print(SYSTEM + "\n\n" + build_prompt(args.revise))
        return
    reply = Path(args.from_file).read_text() if args.from_file else call_openai(build_prompt(args.revise), args.model)
    if not args.from_file:
        raw = ROOT / "data" / "ui_backups" / f"reply-{time.strftime('%Y%m%d-%H%M%S')}.txt"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_text(reply)
    files = parse(reply)
    check_js(files["app.js"])
    install(files)


if __name__ == "__main__":
    main()
