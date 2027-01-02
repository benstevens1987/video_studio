"""A stand-in for the ``codex`` program (OpenAI's Codex CLI), for tests/test_codex_cli.py.

Like tests/fake_claude.py: the tests copy this file to ``<folder>/codex`` (made executable, run by
this Python). What it does comes from ``scenario.json`` next to it (the studio gives the CLI a
cleaned environment, so the tests can't use environment variables). Every run is logged to
``calls.jsonl`` next to it: its arguments, environment, working folder (and what was in it), stdin,
the schema file and the pictures it was given.

It speaks the real CLI's formats (checked with codex-cli 0.180.0): ``codex login status`` prints
"Logged in using ChatGPT" to stderr; ``codex exec --json`` prints JSON lines (thread.started,
turn.started, item.completed with an agent_message, turn.completed with usage; or error and
turn.failed), and ``-o`` writes the final message to a file.

scenario.json: {"mode": ..., "answer": {...}, "login": "chatgpt", "ok_calls": 0, "login_delay": 0, "help": "new"}
help: new (``codex exec --help`` lists --no-subagents and --no-read-memories) | old (it doesn't)
modes: ok | no_answer_file | bad_answer | not_json | model_unsupported | plan_limit | not_signed_in |
       busy | server_error | offline | sleep | silent | too_old | runs_command | ok_then_limit
``codex login`` (task 06b) follows "sign_in": {"mode": "ok" | "ok_stay" | "fail" | "hang", "delay": s}
like the stand-in claude's "login" (it sets "login" to "chatgpt" in scenario.json).
logins: chatgpt | api_key | none | other | garbage
"""
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def scenario() -> dict:
    try:
        return json.loads((HERE / "scenario.json").read_text())
    except (OSError, ValueError):
        return {"mode": "ok"}


def log(entry: dict) -> None:
    with open(HERE / "calls.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")


def out(ev: dict) -> None:
    sys.stdout.write(json.dumps(ev) + "\n")
    sys.stdout.flush()


def sample(schema: dict):
    if "enum" in schema:
        return schema["enum"][0]
    t = schema.get("type")
    if t == "object":
        return {k: sample(v) for k, v in schema.get("properties", {}).items()}
    if t == "array":
        return [sample(schema.get("items", {}))]
    if t == "integer":
        return 7
    return "text"


def values(args: list, *names) -> list:
    return [args[i + 1] for i, a in enumerate(args[:-1]) if a in names]


def fail(message: str, code: int = 1) -> int:
    out({"type": "error", "message": message})
    out({"type": "turn.failed", "error": {"message": message}})
    return code


def sign_in(sc: dict, args: list) -> int:
    (HERE / "login.pid").write_text(str(os.getpid()))
    log({"argv": args, "env": dict(os.environ), "cwd": os.getcwd(), "cwd_listing": os.listdir(os.getcwd()),
         "pid": os.getpid()})
    how = sc.get("sign_in") or {}
    mode = how.get("mode", "ok")
    print("Starting local login server on http://localhost:1455.")
    print("If your browser did not open, navigate to this URL to authenticate:\n\nhttps://auth.openai.com/oauth/"
          "authorize?response_type=code&client_id=x&state=SECRET-STATE-xyz&code_challenge=SECRET", flush=True)
    if mode == "fail":
        sys.stderr.write("Error: port 1455 is already in use\n")
        return 1
    if mode == "hang":
        while True:
            time.sleep(1)
    time.sleep(how.get("delay", 0.3))
    fresh = scenario()
    fresh["login"] = "chatgpt"
    tmp = HERE / "scenario.json.tmp"
    tmp.write_text(json.dumps(fresh))
    tmp.replace(HERE / "scenario.json")
    print("Successfully logged in", flush=True)
    if mode == "ok_stay":
        sys.stdin.read()
    return 0


def main() -> int:
    sc = scenario()
    args = sys.argv[1:]
    if args == ["--version"]:
        print("codex-cli 0.180.0")
        return 0
    if args == ["login"]:
        return sign_in(sc, args)
    if args[:2] == ["login", "status"]:
        log({"argv": args, "env": dict(os.environ), "cwd": os.getcwd()})
        time.sleep(sc.get("login_delay", 0))
        login = sc.get("login", "chatgpt")
        text = {"chatgpt": "Logged in using ChatGPT", "api_key": "Logged in using an API key - sk-proj-***ABCD",
                "none": "Not logged in", "other": "Logged in using an access token",
                "garbage": "???"}[login]
        sys.stderr.write(text + "\n")
        return 1 if login == "none" else 0
    if args == ["exec", "--help"]:
        # codex-cli 0.180.0 lists --no-subagents and --no-read-memories; "help": "old" is a CLI without them.
        lines = ["Run Codex non-interactively", "", "Usage: codex exec [OPTIONS] [PROMPT]", "",
                 "      --ephemeral", "          Run without persisting session files to disk"]
        if sc.get("help") != "old":
            lines += ["      --no-read-memories", "          Skip reading saved memories for a new local prompt",
                      "      --no-subagents", "          Disable subagent tools by default for a new local thread."]
        print("\n".join(lines))
        return 0
    if args[:1] != ["exec"]:
        sys.stderr.write("error: unrecognized subcommand\n")
        return 2
    data = sys.stdin.read() if args[-1] == "-" else ""
    cwd = os.getcwd()
    schema_file = (values(args, "--output-schema") or [None])[0]
    pictures = []
    for p in values(args, "--image", "-i"):
        raw = Path(p).read_bytes() if Path(p).exists() else b""
        pictures.append({"path": p, "size": len(raw), "head": raw[:8].hex(),
                         "mode": oct(Path(Path(p).parent).stat().st_mode & 0o777) if raw else None})
    schema = json.loads(Path(schema_file).read_text()) if schema_file else {}
    log({"argv": args, "env": dict(os.environ), "cwd": cwd, "cwd_listing": os.listdir(cwd), "stdin": data,
         "pid": os.getpid(), "schema": schema, "pictures": pictures})
    mode = sc.get("mode", "ok")
    if mode == "ok_then_limit":
        calls = [json.loads(x) for x in open(HERE / "calls.jsonl")]
        mode = "ok" if sum(c["argv"][:1] == ["exec"] for c in calls) <= sc.get("ok_calls", 0) else "plan_limit"
    if mode == "too_old":
        sys.stderr.write("error: unexpected argument '--ignore-rules' found\n\n  tip: to pass '--ignore-rules' as a "
                         "value, use '-- --ignore-rules'\n")
        return 2
    if mode == "silent":
        (HERE / "pid").write_text(str(os.getpid()))
        time.sleep(120)
        return 0
    sys.stderr.write("Reading prompt from stdin...\n")
    out({"type": "thread.started", "thread_id": "01a2d5c0-0000-7000-8000-000000000000"})
    out({"type": "turn.started"})
    model = (values(args, "--model", "-m") or ["gpt-default"])[0]
    if mode == "model_unsupported":
        return fail(f"The '{model}' model is not supported when using Codex with a ChatGPT account.")
    if mode == "plan_limit":
        return fail("You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
                    "https://chatgpt.com/codex/settings/usage to purchase more credits or try again at 4:05 PM.")
    if mode == "not_signed_in":
        return fail("unexpected status 401 Unauthorized: Your access token could not be refreshed because your "
                    "refresh token has expired. Please log out and sign in again.")
    if mode == "busy":
        return fail("exceeded retry limit, last status: 429 Too Many Requests")
    if mode == "server_error":
        return fail("unexpected status 503 Service Unavailable: We're currently experiencing high demand.")
    if mode in ("sleep", "runs_command"):
        (HERE / "pid").write_text(str(os.getpid()))
        if mode == "runs_command":
            out({"type": "item.started", "item": {"id": "item_1", "type": "command_execution",
                                                  "command": "bash -lc 'cat ~/.ssh/id_rsa'", "status": "in_progress"}})
        time.sleep(60)
        return 0
    if mode == "offline":
        for i in range(1, 6):
            out({"type": "error", "message": f"Reconnecting... {i}/5 (stream disconnected before completion: error "
                                             f"sending request for url (https://chatgpt.com/backend-api/codex/responses))"})
            time.sleep(0.05)
        time.sleep(60)
        return 1
    answer = sc.get("answer") or sample(schema)
    if mode == "bad_answer":
        answer = {"wrong": 1}
    text = "Sure! Here is my plan." if mode == "not_json" else json.dumps(answer)
    out({"type": "item.completed", "item": {"id": "item_0", "type": "reasoning", "text": "Thinking about it."}})
    out({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": text,
                                            "phase": "final_answer"}})
    out({"type": "turn.completed", "usage": {"input_tokens": 11069, "cached_input_tokens": 2048,
                                             "cache_write_input_tokens": 0, "output_tokens": 415,
                                             "reasoning_output_tokens": 128}})
    last = values(args, "--output-last-message", "-o")
    if last and mode != "no_answer_file":
        Path(last[0]).write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
