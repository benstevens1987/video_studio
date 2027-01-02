"""Approve several images, get example clips from all of them (server-owned clip rounds).

``MockModeServerTest`` runs the real ``python3 -m studio.server --mock`` and drives it over HTTP:
two images approved -> clips from both -> a clip approved. The other tests use the pipeline directly.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from studio.comfy import MockComfy
from studio.director import DirectorError, make_director
from studio.pipeline import Studio
from studio.projects import ProjectError
from studio.settings import SettingsError

ROOT = Path(__file__).resolve().parent.parent
IMAGE_MODELS = ["juggernaut_xl", "realvis_xl"]       # what Ben's Mac has installed
VIDEO_MODELS = ["ltxv_2b_distilled"]                 # LTX-Video 2B: one video model


def wait_until(fn, timeout=20.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("timed out")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def offline_data_dir(tmp: str) -> None:
    """Settings for a test data folder: offline director (no API calls, whatever the environment)."""
    Path(tmp, "settings.json").write_text(json.dumps({"director_provider": "offline"}))


class MockModeServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        offline_data_dir(cls.tmp.name)
        cls.port = free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
        cls.proc = subprocess.Popen([sys.executable, "-m", "studio.server", "--mock", "--port", str(cls.port),
                                     "--data-dir", cls.tmp.name], cwd=ROOT, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        cls.base = f"http://127.0.0.1:{cls.port}"
        try:
            wait_until(lambda: cls._up(), timeout=20)
        except AssertionError:
            cls.proc.kill()
            raise

    @classmethod
    def _up(cls):
        try:
            with urllib.request.urlopen(cls.base + "/api/health", timeout=2) as r:
                return r.status == 200
        except OSError:
            return False

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        cls.proc.stdout.close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Content-Type": "application/json", "Origin": self.base})  # as the page sends
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def project(self, pid):
        return self.call("GET", f"/api/projects/{pid}")[1]

    def test_approve_two_images_get_clips_from_both_and_approve_a_clip(self):
        status, h = self.call("GET", "/api/health")
        self.assertTrue(h["mock_mode"])
        status, p = self.call("POST", "/api/projects", {"brief": {"description": "A lighthouse keeper's last night on the rock",
                                                                  "aspect_ratio": "16:9"}})
        self.assertEqual(status, 201)
        pid = p["id"]

        # Exploration round: images of the idea from both image models.
        status, p = self.call("POST", f"/api/projects/{pid}/explore", {"models": IMAGE_MODELS})
        self.assertEqual(status, 202, p)
        p = wait_until(lambda: (lambda q: q if q["shots"] and len([c for c in q["shots"][0]["images"] if c["status"] == "done"]) == 2
                                else None)(self.project(pid)), timeout=30)
        shot = p["shots"][0]
        self.assertEqual(len(p["shots"]), 1)  # the full shot list comes later
        self.assertEqual(sorted(c["model_id"] for c in shot["images"]), sorted(IMAGE_MODELS))
        img_a, img_b = [c["id"] for c in shot["images"]]

        # Approve both.
        for cid in (img_a, img_b):
            status, p = self.call("POST", f"/api/projects/{pid}/candidates/{cid}/approve", {"approved": True})
            self.assertEqual(status, 200, p)
        self.assertEqual(sorted(p["exploration"]["approved_image_ids"]), sorted([img_a, img_b]))

        # The plan: number of clips and the time, before anything starts.
        status, plan = self.call("GET", f"/api/projects/{pid}/clips/plan?models={VIDEO_MODELS[0]}")
        self.assertEqual(status, 200, plan)
        self.assertEqual(sorted(plan["image_ids"]), sorted([img_a, img_b]))
        self.assertEqual(plan["clip_count"], 4)
        self.assertTrue(plan["one_at_a_time"])
        self.assertGreater(plan["estimate_seconds"], 0)
        self.assertEqual(self.project(pid)["shots"][0]["videos"], [])  # the plan changed nothing

        status, p = self.call("POST", f"/api/projects/{pid}/clips", {"models": VIDEO_MODELS})
        self.assertEqual(status, 202, p)
        rnd = p["clip_rounds"][-1]
        self.assertEqual((rnd["clip_count"], sorted(rnd["image_ids"])), (4, sorted([img_a, img_b])))

        p = wait_until(lambda: (lambda q: q if q["exploration"]["clip_rounds"][-1]["status"] == "done" else None)(self.project(pid)),
                       timeout=40)
        vids = p["shots"][0]["videos"]
        self.assertEqual(len(vids), 4)
        self.assertTrue(all(v["status"] == "done" for v in vids), [v["error"] for v in vids])
        self.assertEqual({v["source_image_id"] for v in vids}, {img_a, img_b})
        for img in (img_a, img_b):  # one video model, so the two clips of an image differ in movement
            moves = [v["motion_summary"] for v in vids if v["source_image_id"] == img]
            self.assertEqual(len(set(moves)), 2, moves)
        self.assertIsNone(p["shots"][0]["chosen_image_id"])  # the round never needed a chosen image

        # Approve one clip from the second image, reject another.
        pick = next(v for v in vids if v["source_image_id"] == img_b)
        other = next(v for v in vids if v["source_image_id"] == img_a)
        status, p = self.call("POST", f"/api/projects/{pid}/candidates/{pick['id']}/approve", {"approved": True})
        self.assertEqual(status, 200, p)
        status, p = self.call("POST", f"/api/projects/{pid}/candidates/{other['id']}/reject", {})
        self.assertEqual(status, 200, p)
        shot = p["shots"][0]
        self.assertEqual(p["exploration"]["approved_clip_ids"], [pick["id"]])
        self.assertIn(other["id"], p["exploration"]["rejected_ids"])
        self.assertEqual((shot["chosen_video_id"], shot["chosen_image_id"]), (pick["id"], img_b))
        self.assertEqual(shot["stage"], "done")

        # Ask for a change in words: a new take of that clip.
        status, p = self.call("POST", f"/api/projects/{pid}/candidates/{pick['id']}/changes", {"text": "slower, less shake"})
        self.assertEqual(status, 202, p)
        p = wait_until(lambda: (lambda q: q if any(v.get("parent_id") == pick["id"] and v["status"] == "done"
                                                   for v in q["shots"][0]["videos"]) else None)(self.project(pid)), timeout=30)
        take = next(v for v in p["shots"][0]["videos"] if v.get("parent_id") == pick["id"])
        self.assertIn("slower, less shake", take["prompt"])
        self.assertEqual(take["source_image_id"], img_b)
        self.assertEqual(p["pending"], [])

        # Approve and reject take real true/false values only; a rejected clip can't be changed.
        for bad in ("false", 0, 1, None, "yes"):
            status, err = self.call("POST", f"/api/projects/{pid}/candidates/{pick['id']}/approve", {"approved": bad})
            self.assertEqual(status, 400, (bad, err))
            status, err = self.call("POST", f"/api/projects/{pid}/candidates/{pick['id']}/reject", {"rejected": bad})
            self.assertEqual(status, 400, (bad, err))
        status, err = self.call("POST", f"/api/projects/{pid}/candidates/{other['id']}/changes", {"text": "brighter"})
        self.assertEqual(status, 400)
        self.assertIn("rejected", err["error"].lower() if isinstance(err, dict) and "error" in err else json.dumps(err))
        status, p = self.call("POST", f"/api/projects/{pid}/candidates/{other['id']}/approve", {"approved": False})
        self.assertEqual(status, 200, p)
        self.assertIn(other["id"], p["exploration"]["rejected_ids"])  # un-approving kept the rejection

        # Settings take 1 to 4 example clips per image.
        for bad in (0, 5, 6):
            status, _ = self.call("PATCH", "/api/settings", {"clips_per_image": bad})
            self.assertEqual(status, 400, bad)


class ClipRoundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        offline_data_dir(self.tmp.name)
        self.studio = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)

    def tearDown(self):
        self.studio.stop()
        self.tmp.cleanup()

    def idle(self, pid):
        return wait_until(lambda: (lambda p: p if not p["busy"] and not any(x.get("running") for x in p["pending"])
                                   else None)(self.studio.projects.get(pid)))

    def drain(self):
        while self.studio.process_next():
            pass

    def two_approved(self):
        s = self.studio
        pid = s.projects.create({"brief": {"description": "A fox crossing a snowy field at dawn"}})["id"]
        s.explore(pid, {"models": IMAGE_MODELS})
        self.idle(pid)
        self.drain()
        imgs = [c["id"] for c in s.projects.get(pid)["shots"][0]["images"]]
        for cid in imgs:
            s.approve(pid, cid)
        return pid, imgs

    def test_plan_spreads_models_and_estimates_time(self):
        s = self.studio
        pid, imgs = self.two_approved()
        plan = s.clip_plan(pid, {"models": ["ltxv_2b_distilled", "svd_xt"]})
        self.assertEqual(plan["clip_count"], 4)
        self.assertEqual({m["id"]: m["clips"] for m in plan["models"]}, {"ltxv_2b_distilled": 2, "svd_xt": 2})
        self.assertEqual([x["image_id"] for x in plan["slots"]], [imgs[0], imgs[0], imgs[1], imgs[1]])
        self.assertEqual(plan["estimate_seconds"], 2 * 390 + 2 * 500)  # est_seconds of each model
        plan = s.clip_plan(pid, {"models": VIDEO_MODELS, "clips_per_image": 3})
        self.assertEqual(plan["clip_count"], 6)
        self.assertEqual([x["take"] for x in plan["slots"]], [0, 1, 2, 0, 1, 2])

    def test_single_model_takes_differ_in_movement(self):
        s = self.studio
        pid, imgs = self.two_approved()
        s.start_clips(pid, {"models": VIDEO_MODELS, "clips_per_image": 3})
        p = self.idle(pid)
        vids = p["shots"][0]["videos"]
        self.assertEqual(len(vids), 6)
        for img in imgs:
            mine = [v for v in vids if v["source_image_id"] == img]
            # Each take is a different, complete movement with a few words on what it does.
            self.assertEqual(len({v["motion_summary"] for v in mine}), 3, [v["motion_summary"] for v in mine])
            self.assertEqual(len({v["prompt"] for v in mine}), 3)
            self.assertEqual([v["take"] for v in mine], [0, 1, 2])
        # Nothing new to make: every approved image already has clips.
        with self.assertRaises(Exception):
            s.start_clips(pid, {"models": VIDEO_MODELS})

    def test_round_survives_a_restart(self):
        s = self.studio
        pid, imgs = self.two_approved()
        # Director can't run yet (busy), so both images wait in the server's pending list.
        s.projects.mutate(pid, lambda p: p.update(busy={"action": "other", "message": "x", "started_at": "now"}))
        s.start_clips(pid, {"models": VIDEO_MODELS})
        p = s.projects.get(pid)
        self.assertEqual([x["image_id"] for x in p["pending"]], imgs)
        self.assertEqual(p["exploration"]["clip_rounds"][0]["status"], "planning")
        # A new process clears the stale busy flag and carries on by itself.
        s2 = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        try:
            wait_until(lambda: len(s2.projects.get(pid)["shots"][0]["videos"]) == 4 and not s2.projects.get(pid)["pending"])
            while s2.process_next():
                pass
            p = s2.projects.get(pid)
            self.assertEqual([v["status"] for v in p["shots"][0]["videos"]], ["done"] * 4)
            self.assertEqual(p["exploration"]["clip_rounds"][0]["status"], "done")
        finally:
            s2.stop()

    def test_cancel_clips_drops_waiting_and_queued_work(self):
        s = self.studio
        pid, imgs = self.two_approved()
        s.projects.mutate(pid, lambda p: p.update(busy={"action": "other", "message": "x", "started_at": "now"}))
        s.start_clips(pid, {"models": VIDEO_MODELS})
        s.projects.mutate(pid, lambda p: p.update(busy=None))
        s._advance(pid)          # first image: director writes prompts, its clips are queued
        self.idle(pid)
        p = s.cancel_clips(pid)
        self.assertEqual(p["pending"], [])
        self.assertTrue(all(v["status"] == "cancelled" for v in p["shots"][0]["videos"]))
        self.assertEqual(p["exploration"]["clip_rounds"][0]["status"], "cancelled")
        self.assertEqual(s.queue()["items"], [])
        # Those images can get new clips.
        self.assertEqual(sorted(s.clip_plan(pid, {"models": VIDEO_MODELS})["image_ids"]), sorted(imgs))

    def test_reject_image_and_clip(self):
        s = self.studio
        pid, imgs = self.two_approved()
        p = s.reject(pid, imgs[1])
        self.assertEqual(p["shots"][0]["images"][1]["approval"], "rejected")
        self.assertFalse(p["shots"][0]["images"][1]["favorite"])
        self.assertEqual(s.clip_plan(pid, {"models": VIDEO_MODELS})["image_ids"], [imgs[0]])
        with self.assertRaises(Exception):
            s.clip_plan(pid, {"models": VIDEO_MODELS, "image_ids": [imgs[1]]})
        p = s.reject(pid, imgs[1], rejected=False)  # undo
        self.assertIsNone(p["shots"][0]["images"][1]["approval"])

        s.start_clips(pid, {"models": VIDEO_MODELS, "image_ids": [imgs[0]]})
        self.idle(pid)
        self.drain()
        a, b = [v["id"] for v in s.projects.get(pid)["shots"][0]["videos"]]
        s.approve(pid, a)
        p = s.approve(pid, b)
        self.assertEqual(p["shots"][0]["chosen_video_id"], b)  # the newest approval is the picked clip
        p = s.reject(pid, b)
        self.assertEqual(p["shots"][0]["chosen_video_id"], a)  # falls back to the other approved clip
        p = s.approve(pid, a, approved=False)
        self.assertIsNone(p["shots"][0]["chosen_video_id"])

    def test_change_requests_wait_for_the_director(self):
        s = self.studio
        pid, imgs = self.two_approved()
        s.projects.mutate(pid, lambda p: p.update(busy={"action": "other", "message": "x", "started_at": "now"}))
        for cid in imgs:
            s.request_changes(pid, cid, "warmer light")
        self.assertEqual(len(s.projects.get(pid)["pending"]), 2)
        s.projects.mutate(pid, lambda p: p.update(busy=None))
        s._advance(pid)
        p = wait_until(lambda: (lambda q: q if len(q["shots"][0]["images"]) == 4 and not q["busy"] and not q["pending"]
                                else None)(s.projects.get(pid)))
        new = p["shots"][0]["images"][2:]
        self.assertEqual({c["parent_id"] for c in new}, set(imgs))
        self.assertTrue(all("warmer light" in c["prompt"] for c in new))
        with self.assertRaises(Exception):
            s.request_changes(pid, imgs[0], "  ")

    def test_old_projects_open_with_favorites_as_approvals(self):
        s = self.studio
        pid, imgs = self.two_approved()
        path = Path(self.tmp.name, "projects", pid, "project.json")
        raw = json.loads(path.read_text())
        raw.pop("pending"), raw.pop("clip_rounds")
        for c in raw["shots"][0]["images"]:
            c.pop("approval")
        raw["shots"][0]["images"][1]["favorite"] = False
        path.write_text(json.dumps(raw))
        s2 = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        try:
            p = s2.projects.get(pid)
            self.assertEqual([c["approval"] for c in p["shots"][0]["images"]], ["approved", None])
            self.assertEqual((p["pending"], p["clip_rounds"]), ([], []))
            self.assertEqual(p["exploration"]["approved_image_ids"], [imgs[0]])
        finally:
            s2.stop()

    def test_per_shot_routes_still_work(self):
        s = self.studio
        pid, imgs = self.two_approved()
        sid = s.projects.get(pid)["shots"][0]["id"]
        s.select(pid, imgs[0])
        s.start_videos(pid, sid, {"models": VIDEO_MODELS})
        self.idle(pid)
        self.drain()
        p = s.projects.get(pid)
        self.assertEqual(p["stage"], "pick_video")
        p = s.favorite(pid, p["shots"][0]["videos"][0]["id"], True)
        self.assertEqual(p["shots"][0]["videos"][0]["approval"], "approved")



class FailingDirector:
    """The offline director, except that the ``fail_on``-th motion-prompt call (1-based) fails."""

    def __init__(self, settings, fail_on=(2,)):
        self._d = make_director(settings)
        self.fail_on, self.calls = set(fail_on), 0

    def __getattr__(self, name):
        return getattr(self._d, name)

    def video_prompts(self, *a, **kw):
        self.calls += 1
        if self.calls in self.fail_on:
            raise DirectorError("The director timed out.")
        return self._d.video_prompts(*a, **kw)


class ClipRoundFixTests(unittest.TestCase):
    """Review findings: per-image failures, duplicate requests, failed rounds, approvals."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        offline_data_dir(self.tmp.name)
        self.studio = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        self.studio._director_override = FailingDirector(self.studio.settings.all(), fail_on=())

    def tearDown(self):
        self.studio.stop()
        self.tmp.cleanup()

    def idle(self, pid):
        return wait_until(lambda: (lambda p: p if not p["busy"] and not p["pending"] else None)(self.studio.projects.get(pid)))

    def approved(self, models):
        s = self.studio
        pid = s.projects.create({"brief": {"description": "A fox crossing a snowy field at dawn"}})["id"]
        s.explore(pid, {"models": models})
        self.idle(pid)
        while s.process_next():
            pass
        self.idle(pid)  # the director's automatic review of the images
        imgs = [c["id"] for c in s.projects.get(pid)["shots"][0]["images"]]
        for cid in imgs:
            s.approve(pid, cid)
        return pid, imgs

    def test_one_failed_image_out_of_three_is_kept_on_the_round(self):
        s = self.studio
        pid, imgs = self.approved(IMAGE_MODELS + ["dreamshaper_xl_lightning"])
        self.assertEqual(len(imgs), 3)
        s._director_override.fail_on = {2}
        s.start_clips(pid, {"models": VIDEO_MODELS})
        p = self.idle(pid)
        rnd = p["exploration"]["clip_rounds"][-1]
        # The third image's director call cleared last_error, but the round still knows.
        self.assertEqual([f["image_id"] for f in rnd["failed_images"]], [imgs[1]])
        self.assertIn("timed out", rnd["failed_images"][0]["message"])
        self.assertEqual({v["source_image_id"] for v in p["shots"][0]["videos"]}, {imgs[0], imgs[2]})
        while s.process_next():
            pass
        self.assertEqual(s.projects.get(pid)["exploration"]["clip_rounds"][-1]["status"], "done")
        # Try again for the failed image: a new round for it, and the old failure is cleared.
        p = s.start_clips(pid, {"models": VIDEO_MODELS, "image_ids": [imgs[1]]})
        p = self.idle(pid)
        rounds = p["exploration"]["clip_rounds"]
        self.assertEqual(len(rounds), 2)
        self.assertEqual([r["failed_images"] for r in rounds], [[], []])
        self.assertEqual(sum(v["source_image_id"] == imgs[1] for v in p["shots"][0]["videos"]), 2)

    def test_round_where_every_director_call_failed_is_failed(self):
        s = self.studio
        pid, imgs = self.approved(IMAGE_MODELS)
        s._director_override.fail_on = {1, 2}
        s.start_clips(pid, {"models": VIDEO_MODELS})
        p = self.idle(pid)
        rnd = p["exploration"]["clip_rounds"][-1]
        self.assertEqual(rnd["status"], "failed")
        self.assertEqual(sorted(f["image_id"] for f in rnd["failed_images"]), sorted(imgs))
        self.assertEqual(p["shots"][0]["videos"], [])

    def test_same_image_ids_sent_twice_make_no_duplicates(self):
        s = self.studio
        pid, imgs = self.approved(IMAGE_MODELS)
        # Director busy: the first request's images wait their turn.
        s.projects.mutate(pid, lambda p: p.update(busy={"action": "other", "message": "x", "started_at": "now"}))
        s.start_clips(pid, {"models": VIDEO_MODELS, "image_ids": imgs})
        p = s.start_clips(pid, {"models": VIDEO_MODELS, "image_ids": imgs})   # second click / second tab
        self.assertEqual(len(p["clip_rounds"]), 1)
        self.assertEqual(sorted(x["image_id"] for x in p["pending"]), sorted(imgs))
        self.assertEqual(s.clip_plan(pid, {"image_ids": imgs})["skipped_image_ids"], imgs)
        s.projects.mutate(pid, lambda p: p.update(busy=None))
        s._advance(pid)
        p = self.idle(pid)
        self.assertEqual(len(p["shots"][0]["videos"]), 4)
        # Clips still queued: asking again (a retry) still adds nothing.
        p = s.start_clips(pid, {"models": VIDEO_MODELS, "image_ids": [imgs[0]]})
        self.assertEqual((len(p["clip_rounds"]), len(p["shots"][0]["videos"])), (1, 4))
        while s.process_next():
            pass
        # Once its clips are finished, the same image may get new ones.
        s.start_clips(pid, {"models": VIDEO_MODELS, "image_ids": [imgs[0]]})
        p = self.idle(pid)
        self.assertEqual((len(p["clip_rounds"]), len(p["shots"][0]["videos"])), (2, 6))

    def test_unapproving_a_rejected_candidate_keeps_the_rejection(self):
        s = self.studio
        pid, imgs = self.approved(IMAGE_MODELS)
        s.reject(pid, imgs[0])
        p = s.approve(pid, imgs[0], approved=False)
        self.assertEqual(p["shots"][0]["images"][0]["approval"], "rejected")
        with self.assertRaisesRegex(ProjectError, "rejected"):
            s.request_changes(pid, imgs[0], "warmer light")

    def test_clips_per_image_setting_is_1_to_4(self):
        st = self.studio.settings
        for ok in (1, 4):
            self.assertEqual(st.update({"clips_per_image": ok})["clips_per_image"], ok)
        for bad in (0, 5, "lots", True):
            with self.assertRaises(SettingsError):
                st.update({"clips_per_image": bad})


if __name__ == "__main__":
    unittest.main()
