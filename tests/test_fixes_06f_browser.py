"""Found in a browser run of pull request 15 (task 06f): thing pictures in the queue (KeyError 'id' turned
into 404 on every route), a stray KeyError answered as "Not found", and a POST body left in a kept-alive
connection (the next request got 501)."""
import http.client
import json
import threading
import time
import unittest

from studio.projects import ProjectError
from studio.server import create_server
from tests.test_clip_rounds import wait_until
from tests.test_things_06f import Base, BEER, FOX


class ServerBase(Base):
    def setUp(self):
        super().setUp()
        self.srv = create_server("127.0.0.1", 0, self.tmp.name, studio=self.s)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.settle)   # runs first: no director call still saving when the folder goes

    def settle(self):
        wait_until(lambda: not any((self.s.projects.get(x["id"]) or {}).get("busy") for x in self.s.projects.list()), timeout=20)

    def call(self, method, path, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        headers = {"Content-Type": "application/json"} if data is not None else {}
        self.conn.request(method, path, body=data, headers=headers)
        r = self.conn.getresponse()
        text = r.read()
        try:
            out = json.loads(text) if text else None
        except ValueError:
            out = text
        return r.status, out

    def ok(self, method, path, body=None):
        status, out = self.call(method, path, body)
        self.assertNotIn(status, (404, 500, 501), f"{method} {path}: {status} {out}")
        return status, out


class ThingPicturesInTheQueueTests(ServerBase):
    def queued(self):
        pid, _ = self.planned()
        self.s.start_thing_pictures(pid)   # no worker: they stay queued
        p = self.s.projects.get(pid)
        self.assertTrue(p["things"]["images"])
        return pid, p

    def test_queue_names_the_thing_instead_of_a_shot(self):
        pid, p = self.queued()
        first = p["things"]["images"][0]

        def run(p):   # one of them running, as when the worker has picked it up
            c = p["things"]["images"][0]
            c.update(status="running", started_ts=time.time(), progress=0.3)
        self.s.projects.mutate(pid, run)
        q = self.s.queue()
        mine = [x for x in q["items"] if x["project_id"] == pid]
        self.assertEqual(len(mine), len(p["things"]["images"]))
        names = {x["name"] for x in p["things"]["items"]}
        for it in mine:
            self.assertIsNone(it["shot_id"])
            self.assertIsNone(it["shot_index"])
            self.assertIn(it["thing_name"], names)
        self.assertEqual(next(x for x in mine if x["candidate_id"] == first["id"])["status"], "running")

    def test_every_route_answers_while_thing_pictures_wait(self):
        pid, p = self.queued()
        other = self.s.projects.create({"brief": FOX})["id"]   # a second project at the same time
        self.ok("GET", "/api/queue")
        self.ok("GET", f"/api/projects/{pid}/images/plan")
        self.ok("GET", f"/api/projects/{pid}/clips/plan")
        self.ok("GET", f"/api/projects/{pid}/things/pictures")
        self.ok("POST", f"/api/projects/{pid}/things/pictures", {})
        self.ok("POST", f"/api/projects/{pid}/clips", {})
        self.ok("GET", f"/api/projects/{other}")
        self.ok("GET", f"/api/projects/{other}/images/plan")
        self.ok("GET", f"/api/projects/{other}/clips/plan")
        self.ok("POST", f"/api/projects/{other}/clips", {})
        self.ok("GET", "/api/projects")
        # start_clips and clip_plan directly, too
        with self.assertRaises(Exception) as e:
            self.s.start_clips(pid, {})
        self.assertNotIsInstance(e.exception, KeyError)
        try:
            self.s.clip_plan(pid)
        except ProjectError:
            pass   # no video model installed here: a plain 400, not a KeyError

    def test_events_payload_carries_the_queue(self):
        pid, _ = self.queued()
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/events")
        r = conn.getresponse()
        self.assertEqual(r.status, 200)
        self.assertEqual(r.fp.readline().strip(), b"event: hello")
        r.fp.readline(), r.fp.readline()
        self.s.projects.mutate(pid, lambda p: p.update(name="Beer advert"))
        line = r.fp.readline().strip()
        while line != b"event: change":
            line = r.fp.readline().strip()
        data = json.loads(r.fp.readline().decode().split("data: ", 1)[1])
        self.assertIn(pid, data["project_ids"])
        self.assertTrue(any(x.get("thing_name") for x in data["queue"]["items"]))

    def test_deleting_and_picking_a_thing_picture(self):
        pid, p = self.queued()
        c = p["things"]["images"][0]
        self.s.cancel(pid, c["id"])
        status, _ = self.call("POST", f"/api/projects/{pid}/candidates/{c['id']}/select", {})
        self.assertEqual(status, 400)   # approved with Choose one, not picked like a shot's image
        self.ok("DELETE", f"/api/projects/{pid}/candidates/{c['id']}")


class NotFoundTests(ServerBase):
    def test_only_a_missing_thing_is_404_a_bug_is_500(self):
        self.assertEqual(self.call("GET", "/api/projects/ffffff")[0], 404)
        self.assertEqual(self.call("GET", "/api/projects/ffffff/images/plan")[0], 404)
        pid = self.s.projects.create({"brief": BEER})["id"]

        def broken(_pid):
            return {}["id"]
        self.s.image_plan = broken
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status, out = self.call("GET", f"/api/projects/{pid}/images/plan")
        self.assertEqual(status, 500)
        self.assertNotIn("Not found", out["error"])
        self.assertIn("KeyError", err.getvalue())   # the traceback is in the log
        self.assertEqual(self.call("GET", "/api/queue")[0], 200)   # and the connection still works


class KeepAliveTests(ServerBase):
    def test_a_post_whose_body_isnt_read_doesnt_break_the_next_request(self):
        pid = self.s.projects.create({"brief": BEER})["id"]
        status, _ = self.call("POST", f"/api/projects/{pid}/things/plan", raw=b"{}")
        self.assertEqual(status, 202)
        self.assertEqual(self.call("GET", "/api/queue")[0], 200)
        for path in (f"/api/projects/{pid}/build/resume", f"/api/projects/{pid}/theme"):
            status, _ = self.call("POST", path, raw=b'{"some": "body the route ignores"}')
            self.assertNotEqual(status, 501, path)
            self.assertEqual(self.call("GET", "/api/queue")[0], 200, f"after {path}")
        self.assertEqual(self.call("GET", f"/api/projects/{pid}")[0], 200)


if __name__ == "__main__":
    unittest.main()
