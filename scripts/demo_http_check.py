"""Run: python3 scripts/demo_http_check.py   (needs ffmpeg; nothing is downloaded, ComfyUI is not used).

Beer idea to a finished MP4 and the fox idea, at the same time, over HTTP against `studio.server --mock`.
Every answer is recorded; any 404, 500 or 501 fails the run. A poller asks for the queue, both plans and the
things' plan on one kept-alive connection the whole time, and sends bodies to routes that ignore them."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from tests.test_clip_rounds import free_port, offline_data_dir  # noqa: E402

BAD = (404, 500, 501)
log, bad, lock = [], [], threading.Lock()
tmp = tempfile.mkdtemp()
offline_data_dir(tmp)
port = free_port()
env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
srv = subprocess.Popen([sys.executable, "-m", "studio.server", "--mock", "--port", str(port), "--data-dir", tmp],
                       cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


class Client:
    def __init__(self):
        self.c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)

    def call(self, method, path, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        # Origin as the studio's own page sends it (PATCH /api/settings and the sign-in routes need it).
        headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"} if data is not None else {}
        self.c.request(method, path, body=data, headers=headers)
        r = self.c.getresponse()
        text = r.read()
        with lock:
            log.append((method, path, r.status))
            if r.status in BAD:
                bad.append((method, path, r.status, text[:300]))
        ctype = r.getheader("Content-Type") or ""
        return r.status, (json.loads(text) if text and "json" in ctype else text)


def up():
    for _ in range(100):
        try:
            Client().call("GET", "/api/health")
            return
        except OSError:
            time.sleep(0.2)
    raise SystemExit("server didn't start")


def wait(cl, pid, test, timeout=180, what=""):
    end = time.time() + timeout
    while time.time() < end:
        _, p = cl.call("GET", f"/api/projects/{pid}")
        if test(p):
            return p
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}: {json.dumps(p)[:600]}")


def finish_video(cl, pid, name):
    """From an approved hero image: clips, approve one, theme, approve, build, MP4."""
    cl.call("GET", f"/api/projects/{pid}/clips/plan")
    s, _ = cl.call("POST", f"/api/projects/{pid}/clips", {"clips_per_image": 1})
    assert s == 202, (name, "clips", s)
    p = wait(cl, pid, lambda p: any(v["status"] == "done" for sh in p["shots"] for v in sh["videos"]), what=f"{name} clip")
    hero = next(sh for sh in p["shots"] if sh["videos"])
    v = next(v for v in hero["videos"] if v["status"] == "done")
    assert cl.call("POST", f"/api/projects/{pid}/candidates/{v['id']}/approve", {})[0] == 200
    cl.call("POST", f"/api/projects/{pid}/theme", {})
    wait(cl, pid, lambda p: p["theme"] and p["theme"]["status"] == "proposed", what=f"{name} theme")
    s, p = cl.call("POST", f"/api/projects/{pid}/theme/approve", {})
    assert s == 200, (name, "theme approve", s, p)
    s, plan = cl.call("GET", f"/api/projects/{pid}/build/plan")
    assert s == 200, (name, "build plan", plan)
    # An ffmpeg without the drawtext filter still makes the video: the studio draws the end card itself
    # and the export's note says so (task 06b).
    have_drawtext = b"drawtext" in subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True).stdout
    s, p = cl.call("POST", f"/api/projects/{pid}/build", {})
    assert s == 202, (name, "build", s, p)
    p = wait(cl, pid, lambda p: p["build"] and p["build"]["status"] not in ("running", "joining"), timeout=400,
             what=f"{name} build")
    assert p["build"]["status"] == "done", (name, p["build"])
    ex = [e for e in p["exports"] if e.get("file_url")]
    assert ex, (name, "no export")
    if not have_drawtext and ex[-1].get("end_card"):
        assert "drawtext" in (ex[-1].get("note") or ""), (name, "the export should say the card was drawn", ex[-1])
    s, data = cl.call("GET", ex[-1]["file_url"])
    assert s == 200 and len(data) > 1000, (name, "mp4", s)
    out = os.path.join(tmp, f"{name}.mp4")
    with open(out, "wb") as f:
        f.write(data)
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", out],
                           capture_output=True, text=True)
    return out, probe.stdout.strip(), p


def beer(result):
    cl = Client()
    brief = {"description": "I want an advert showing someone drinking a bottle of beer at the bar",
             "video_type": "advert", "duration_seconds": 12}
    s, p = cl.call("POST", "/api/projects", {"brief": brief})
    pid = p["id"]
    result["pid"] = pid
    s, _ = cl.call("POST", f"/api/projects/{pid}/things/plan", raw=b"{}")   # "Continue to images"
    assert s == 202, s
    p = wait(cl, pid, lambda p: p["things"] and p["things"]["status"] not in ("planning", "unread"), what="beer plan")
    result["things"] = [(x["name"], x["kind"]) for x in p["things"]["items"]]
    assert p["things"]["status"] == "planned", p["things"]["status"]
    _, ch = cl.call("GET", f"/api/projects/{pid}/images/choices")
    ticked = ch.get("ticked") or []
    q = f"?models={','.join(ticked)}" if ticked else ""
    _, tp = cl.call("GET", f"/api/projects/{pid}/things/pictures{q}")
    result["estimate"] = (tp["picture_count"], tp["model_ids"], tp["estimate_seconds"])
    s, p = cl.call("POST", f"/api/projects/{pid}/things/pictures", {"models": ticked} if ticked else {})
    assert s == 202, (s, p)
    result["made"] = len(p["things"]["images"])
    # While they are queued: the routes that gave 404 in the browser
    for path in ("/api/queue", f"/api/projects/{pid}/images/plan", f"/api/projects/{pid}/clips/plan"):
        cl.call("GET", path)
    p = wait(cl, pid, lambda p: p["things"]["images"] and all(c["status"] == "done" for c in p["things"]["images"]),
             what="thing pictures")
    # Reject one with Undo, ask for a change on another
    first = p["things"]["images"][0]
    cl.call("POST", f"/api/projects/{pid}/candidates/{first['id']}/reject", {})
    cl.call("POST", f"/api/projects/{pid}/candidates/{first['id']}/reject", {"rejected": False})
    cl.call("POST", f"/api/projects/{pid}/candidates/{first['id']}/regenerate", {"feedback": "make the label cream"})
    p = wait(cl, pid, lambda p: not p["busy"] and all(c["status"] == "done" for c in p["things"]["images"]),
             what="changed picture")
    for t in p["things"]["items"]:
        c = next(c for c in p["things"]["images"] if c["thing_id"] == t["id"] and c["status"] == "done"
                 and c.get("approval") != "rejected")
        s, _ = cl.call("POST", f"/api/projects/{pid}/things/{t['id']}/approve", {"candidate_id": c["id"]})
        assert s == 200, s
    s, p = cl.call("POST", f"/api/projects/{pid}/things/scenes", {})
    assert s == 202, (s, p)
    p = wait(cl, pid, lambda p: any(c.get("scene") and c["status"] == "done" for sh in p["shots"] for c in sh["images"]),
             what="scenes")
    hero = next(sh for sh in p["shots"] if any(c.get("scene") for c in sh["images"]))
    scene = next(c for c in hero["images"] if c.get("scene") and c["status"] == "done")
    result["scene_refs"] = len(scene.get("reference_image_ids") or [])
    assert cl.call("POST", f"/api/projects/{pid}/candidates/{scene['id']}/approve", {})[0] == 200
    result["mp4"], result["seconds"], p = finish_video(cl, pid, "beer")
    tids = [set(sh.get("things") or []) for sh in p["shots"]]
    result["shots_with_things"] = sum(1 for x in tids if x)
    result["shots"] = len(p["shots"])


def fox(result):
    cl = Client()
    s, p = cl.call("POST", "/api/projects", {"brief": {"description": "A red fox exploring a snowy town",
                                                        "video_type": "short_film", "duration_seconds": 12}})
    pid = p["id"]
    result["pid"] = pid
    cl.call("POST", f"/api/projects/{pid}/things/plan", {})
    p = wait(cl, pid, lambda p: p["things"] and p["things"]["status"] not in ("planning", "unread"), what="fox plan")
    result["status"] = p["things"]["status"]
    assert p["things"]["status"] == "single", p["things"]
    _, ch = cl.call("GET", f"/api/projects/{pid}/images/choices")
    cl.call("GET", f"/api/projects/{pid}/images/plan")
    s, p = cl.call("POST", f"/api/projects/{pid}/explore", {"models": ch.get("ticked") or None} if ch.get("ticked") else {})
    assert s == 202, (s, p)
    p = wait(cl, pid, lambda p: any(c["status"] == "done" for sh in p["shots"] for c in sh["images"]), what="fox images")
    hero = next(sh for sh in p["shots"] if sh["images"])
    c = next(c for c in hero["images"] if c["status"] == "done")
    assert cl.call("POST", f"/api/projects/{pid}/candidates/{c['id']}/approve", {})[0] == 200
    result["mp4"], result["seconds"], _ = finish_video(cl, pid, "fox")


stop = threading.Event()


def poller(pids):
    cl = Client()   # one kept-alive connection, like the browser's
    n = 0
    while not stop.is_set():
        cl.call("GET", "/api/queue")
        for pid in list(pids):
            cl.call("GET", f"/api/projects/{pid}")
            cl.call("GET", f"/api/projects/{pid}/images/plan")
            cl.call("GET", f"/api/projects/{pid}/clips/plan")
            cl.call("GET", f"/api/projects/{pid}/director/estimate")
            # routes that don't read their body, on the same connection
            cl.call("POST", f"/api/projects/{pid}/build/resume", raw=b'{"ignored": true}')
        n += 1
        time.sleep(0.15)
    return n


def events(seen):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    c.request("GET", "/api/events")
    r = c.getresponse()
    seen["status"] = r.status
    seen["changes"] = 0
    while not stop.is_set():
        try:
            line = r.fp.readline()
        except OSError:
            break
        if not line:
            break
        if line.startswith(b"data: ") and b"queue" in line:
            d = json.loads(line[6:])
            seen["changes"] += 1
            if any(x.get("thing_name") for x in d["queue"]["items"]):
                seen["thing_entries"] = True


try:
    up()
    Client().call("PATCH", "/api/settings", {"monthly_budget_usd": 0})
    results = {"beer": {}, "fox": {}}
    seen = {}
    pids = []
    errs = []

    def run(fn, key):
        try:
            fn(results[key])
            pids.append(results[key].get("pid"))
        except Exception as e:  # noqa: BLE001
            import traceback
            errs.append((key, traceback.format_exc()))
    tb = threading.Thread(target=run, args=(beer, "beer"))
    tf = threading.Thread(target=run, args=(fox, "fox"))
    te = threading.Thread(target=events, args=(seen,), daemon=True)
    te.start()
    tb.start(); tf.start()
    time.sleep(1.0)
    live = []
    tp = threading.Thread(target=lambda: None)

    def poll_live():
        while not stop.is_set():
            ids = [r.get("pid") for r in results.values() if r.get("pid")]
            live[:] = ids
            time.sleep(0.2)
    threading.Thread(target=poll_live, daemon=True).start()
    tpoll = threading.Thread(target=poller, args=(live,), daemon=True)
    tpoll.start()
    tb.join(600); tf.join(600)
    stop.set()
    time.sleep(0.5)
    print("results:", json.dumps(results, indent=1))
    print("events:", seen)
    print("requests:", len(log), "statuses:", sorted({s for _, _, s in log}))
    print("bad answers:", bad[:20])
    import collections, re as _re  # STATS400
    print("400s:", collections.Counter(_re.sub(r"[0-9a-f]{12}", "<id>", pth) for m, pth, s in log if s == 400))
    print("errors:", errs)
    ok = not bad and not errs and results["beer"].get("mp4") and results["fox"].get("mp4")
    print("RESULT:", "PASS" if ok else "FAIL")
    exit_code = 0 if ok else 1
finally:
    stop.set()
    srv.terminate()
    try:
        out, _ = srv.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        srv.kill()
        out, _ = srv.communicate()
    tail = out.decode(errors="replace")
    print("server log (tracebacks):", "Traceback" in tail)
    if "Traceback" in tail:
        print(tail[-4000:])
    sys.exit(locals().get("exit_code", 1))
