"""A stand-in for the ``claude`` program (Claude Code), for tests/test_claude_cli.py.

The tests copy this file to ``<folder>/claude`` (made executable, run by this Python). What it does
comes from ``scenario.json`` next to it (the tests can't use environment variables: the studio
gives the CLI a cleaned environment). Every run is logged to ``calls.jsonl`` next to it: its
arguments, environment, working folder (and what was in it) and stdin.

scenario.json: {"mode": ..., "answer": {...}, "auth": {...}, "api_key_source": "none", "ok_calls": 0,
                "auth_delay": seconds ``auth status`` takes}
``claude auth login`` (task 06b) follows "login": {"mode": "ok" | "ok_stay" | "fail" | "hang", "delay": s,
"plan": "pro"}: "ok" signs in after ``delay`` seconds (it writes the new "auth" into scenario.json) and
ends; "ok_stay" signs in but keeps running (waiting for Enter, as an interactive sign-in can); "fail"
ends with an error; "hang" never finishes. It prints a sign-in link with a secret-looking state (the
studio must never show or keep it) and writes its process id to ``login.pid``.
modes: ok | not_signed_in | plan_limit | offline | sleep | bad_answer | no_structured | too_old |
       api_key | is_error_connection | busy | ok_then_limit (the first ``ok_calls`` calls are ok)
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
    """The smallest value that fits ``schema`` (the subset the studio's schemas use)."""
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


def arg(name: str):
    a = sys.argv
    return a[a.index(name) + 1] if name in a else None


def sign_in(sc: dict, args: list) -> int:
    (HERE / "login.pid").write_text(str(os.getpid()))
    log({"argv": args, "env": dict(os.environ), "cwd": os.getcwd(), "cwd_listing": os.listdir(os.getcwd()),
         "stdin_tty": sys.stdin.isatty(), "pid": os.getpid()})
    login = sc.get("login") or {}
    mode = login.get("mode", "ok")
    print("Opening browser to sign in…")
    print("If the browser didn't open, visit: https://claude.ai/oauth/authorize?code=true&client_id=x&"
          "state=SECRET-STATE-abc123&code_challenge=SECRET-CHALLENGE", flush=True)
    if mode == "fail":
        sys.stderr.write("OAuth error: something went wrong signing in\n")
        return 1
    if mode == "hang":
        while True:
            time.sleep(1)
    time.sleep(login.get("delay", 0.3))
    fresh = scenario()
    fresh["auth"] = {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": login.get("plan", "pro"),
                     "email": "person@example.com", "orgName": "Secret Org"}
    tmp = HERE / "scenario.json.tmp"
    tmp.write_text(json.dumps(fresh))
    tmp.replace(HERE / "scenario.json")
    print("Login successful.", flush=True)
    if mode == "ok_stay":
        sys.stdin.read()          # waits for Enter (the studio never sends anything)
    return 0


def main() -> int:
    sc = scenario()
    args = sys.argv[1:]
    if args == ["--version"]:
        print("2.1.300 (Claude Code)")
        return 0
    if args[:2] == ["auth", "login"]:
        return sign_in(sc, args)
    if args[:2] == ["auth", "status"]:
        log({"argv": args, "env": dict(os.environ), "cwd": os.getcwd()})
        time.sleep(sc.get("auth_delay", 0))       # a slow or hung CLI
        auth = sc.get("auth") or {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max",
                                  "email": "person@example.com", "orgName": "Secret Org"}
        print(json.dumps(auth, indent=2))
        return 0 if auth.get("loggedIn") else 1
    data = sys.stdin.read()
    cwd = os.getcwd()
    log({"argv": args, "env": dict(os.environ), "cwd": cwd, "cwd_listing": os.listdir(cwd), "stdin": data,
         "pid": os.getpid()})
    mode = sc.get("mode", "ok")
    if mode == "ok_then_limit":
        calls = [json.loads(x) for x in open(HERE / "calls.jsonl")]
        mode = "ok" if sum("-p" in c["argv"] for c in calls) <= sc.get("ok_calls", 0) else "plan_limit"
    if mode == "too_old":
        sys.stderr.write("error: unknown option '--setting-sources'\n")
        return 1
    schema = json.loads(arg("--json-schema") or "{}")
    model = arg("--model") or "opus"
    out({"type": "system", "subtype": "init", "cwd": cwd, "tools": ["StructuredOutput"], "mcp_servers": [],
         "model": "claude-" + model + "-test", "permissionMode": "dontAsk",
         "apiKeySource": sc.get("api_key_source", "none")})
    if mode in ("sleep", "api_key"):
        (HERE / "pid").write_text(str(os.getpid()))
        time.sleep(60)
        return 0
    if mode == "offline":
        for i in range(1, 8):
            out({"type": "system", "subtype": "api_retry", "attempt": i, "max_retries": 10, "retry_delay_ms": 10,
                 "error_status": None, "error": "unknown"})
            time.sleep(0.05)
        time.sleep(60)
        return 1
    usage = {"input_tokens": 1200, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 300,
             "output_tokens": 450}
    base = {"type": "result", "session_id": "s", "num_turns": 2, "duration_ms": 10, "total_cost_usd": 0.0123,
            "usage": usage, "modelUsage": {"claude-" + model + "-test": {"inputTokens": 1200}}}
    if mode == "not_signed_in":
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": "Not logged in · Please run /login"}]},
             "error": "authentication_failed"})
        out({**base, "subtype": "success", "is_error": True, "result": "Not logged in · Please run /login",
             "total_cost_usd": 0, "usage": {}, "modelUsage": {}})
        return 1
    if mode == "plan_limit":
        out({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": sc.get("resets_at", 1798902000),
                                                            "rateLimitType": "five_hour"}})
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": "You've hit your session limit"}]},
             "error": "rate_limit"})
        out({**base, "subtype": "success", "is_error": True, "result": "You've hit your session limit · resets 3pm",
             "api_error_status": 429, "usage": {}, "modelUsage": {}, "total_cost_usd": 0})
        return 1
    if mode == "busy":
        out({**base, "subtype": "success", "is_error": True, "result": "API Error: 529 Overloaded",
             "api_error_status": 529})
        return 1
    if mode == "is_error_connection":
        out({**base, "subtype": "success", "is_error": True, "result": "API Error: Connection error."})
        return 0
    answer = sc.get("answer") or sample(schema)
    if mode == "bad_answer":
        answer = {"wrong": 1}
    result = {**base, "subtype": "success", "is_error": False, "result": json.dumps(answer)}
    if mode != "no_structured":
        result["structured_output"] = answer
    else:
        result["result"] = "Sure! Here is my plan."
    out(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
