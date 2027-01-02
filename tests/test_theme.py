"""Task 04: agree the theme of the whole video after images and example clips are approved.

``MockModeThemeServerTest`` runs the real ``python3 -m studio.server --mock`` with the free offline
director and drives it over HTTP: approved image and clip -> theme proposed -> edited -> approved ->
edited again (needs approval again) -> approved again; the rest of the video is refused until then.
The other tests use the pipeline directly: edits made while the director writes, restarts, installed
models only, the paid director (budget and estimate) and projects saved before the theme step.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from studio import director as D
from studio.comfy import MockComfy
from studio.director import OfflineDirector
from studio.models import ModelRegistry
from studio.pipeline import Studio, plan_shot_count
from studio.projects import ProjectError
from tests.test_clip_rounds import free_port, offline_data_dir, wait_until
from tests.test_plan_cost import FakeAnthropic, claude_reply, schema_of

ROOT = Path(__file__).resolve().parent.parent
IMAGE_MODELS = ["juggernaut_xl", "realvis_xl"]
VIDEO_MODELS = ["ltxv_2b_distilled"]
FILM = {"description": "A short film about a lighthouse keeper who finds a message in a bottle",
        "video_type": "short_film", "duration_seconds": 15}


class MockModeThemeServerTest(unittest.TestCase):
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
            wait_until(cls._up, timeout=20)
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
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def project(self, pid):
        return self.call("GET", f"/api/projects/{pid}")[1]

    def theme_is(self, pid, *statuses):
        return wait_until(lambda: (lambda q: q if (q["theme"] or {}).get("status") in statuses else None)(self.project(pid)),
                          timeout=30)

    def test_propose_edit_approve_and_approve_again(self):
        status, p = self.call("POST", "/api/projects", {"brief": FILM})
        self.assertEqual(status, 201)
        pid = p["id"]
        self.assertIsNone(p["theme"])
        self.assertTrue(p["theme_required"])

        # Images, then example clips; approve one of each.
        self.call("POST", f"/api/projects/{pid}/explore", {"models": IMAGE_MODELS})
        p = wait_until(lambda: (lambda q: q if q["shots"] and sum(c["status"] == "done" for c in q["shots"][0]["images"]) == 2
                                else None)(self.project(pid)), timeout=30)
        img = p["shots"][0]["images"][0]["id"]
        status, _ = self.call("POST", f"/api/projects/{pid}/theme")
        self.assertEqual(status, 400, "no theme before an image and a clip are approved")
        self.call("POST", f"/api/projects/{pid}/candidates/{img}/approve", {})
        self.call("POST", f"/api/projects/{pid}/clips", {"models": VIDEO_MODELS, "clips_per_image": 1})
        p = wait_until(lambda: (lambda q: q if q["shots"][0]["videos"] and q["shots"][0]["videos"][0]["status"] == "done"
                                else None)(self.project(pid)), timeout=40)
        clip = p["shots"][0]["videos"][0]["id"]
        status, p = self.call("POST", f"/api/projects/{pid}/candidates/{clip}/approve", {})
        self.assertEqual(status, 200)
        self.assertEqual(p["stage"], "theme")
        self.assertEqual(self.call("GET", "/api/projects")[1][0]["theme_status"], "none")

        # The theme step has a line in the estimate (free offline).
        status, est = self.call("GET", f"/api/projects/{pid}/director/estimate?step=theme")
        self.assertEqual(status, 200, est)
        self.assertEqual([c["action"] for c in est["calls"]], ["theme"])
        self.assertEqual(est["calls"][0]["images_per_call"], 2)   # one approved image + one clip frame
        self.assertEqual(est["cost_usd"], 0.0)

        # Propose: the server writes it; never approved by itself.
        status, p = self.call("POST", f"/api/projects/{pid}/theme")
        self.assertEqual(status, 202, p)
        p = self.theme_is(pid, "proposed")
        t = p["theme"]
        self.assertIsNone(t["approved"])
        self.assertEqual(p["stage"], "theme")
        for k in ("visual_style", "mood", "setting", "idea", "lighting", "camera_style"):
            self.assertTrue(t[k].strip(), k)
        self.assertGreaterEqual(len(t["palette"]), 3)
        self.assertTrue(t["recurring"] and t["recurring"][0]["name"])
        self.assertIn(t["image_model"], IMAGE_MODELS)          # the model the approved image came from
        self.assertEqual(t["image_model"], p["shots"][0]["images"][0]["model_id"])
        self.assertEqual(t["video_model"], VIDEO_MODELS[0])
        self.assertEqual(len(t["shots"]), plan_shot_count(FILM, 3.0))   # 15 s at 3 s clips = 5 shots
        self.assertEqual(t["shots"][0]["description"], p["shots"][0]["description"])
        concept = next(c for c in p["concepts"] if c["id"] == p["concept_id"])
        self.assertEqual(concept["look"]["stage"], "theme")     # one place for the look: the concept's
        self.assertEqual(concept["mood"], t["mood"])
        self.assertEqual([x["stage"] for x in concept["look_history"]], ["start"])

        # The rest of the video waits for the approved theme.
        status, p = self.call("POST", f"/api/projects/{pid}/shots", {"description": "The keeper reads the note"})
        second = p["shots"][1]["id"]
        status, err = self.call("POST", f"/api/projects/{pid}/shots/{second}/images", {"models": IMAGE_MODELS})
        self.assertEqual(status, 400)
        self.assertIn("theme", err["error"].lower())

        # Edit any part; a model that isn't offered is refused.
        status, p = self.call("PATCH", f"/api/projects/{pid}/theme",
                              {"mood": "quiet wonder", "palette": "slate, lamp amber, sea green",
                               "recurring": [{"name": "the keeper", "description": "grey beard, yellow oilskin"}]})
        self.assertEqual(status, 200, p)
        self.assertEqual((p["theme"]["mood"], p["theme"]["palette"]), ("quiet wonder", ["slate", "lamp amber", "sea green"]))
        self.assertEqual(p["theme"]["status"], "proposed")
        status, err = self.call("PATCH", f"/api/projects/{pid}/theme", {"image_model": "no_such_model"})
        self.assertEqual(status, 400)
        status, err = self.call("PATCH", f"/api/projects/{pid}/theme", {"shots": []})
        self.assertEqual(status, 400)
        for bad in ("yes", 1, None):
            self.assertEqual(self.call("POST", f"/api/projects/{pid}/theme/approve", {"approved": bad})[0], 400)

        # Approve: saved, the shot list becomes the video's shots, its models the project's models.
        status, p = self.call("POST", f"/api/projects/{pid}/theme/approve", {})
        self.assertEqual(status, 200, p)
        t = p["theme"]
        self.assertEqual(t["status"], "approved")
        self.assertEqual(t["approved"]["version"], t["version"])
        self.assertEqual(t["approved"]["theme"]["mood"], "quiet wonder")
        self.assertEqual(len(p["shots"]), len(t["shots"]))
        self.assertEqual(p["shots"][1]["description"], t["shots"][1]["description"])
        self.assertEqual(p["options"]["video_models"], [t["video_model"]])
        self.assertNotEqual(p["stage"], "theme")
        self.assertEqual(p["shots"][0]["chosen_video_id"], clip, "everything already approved stays")

        # Change it later: needs approving again, and the rest of the video waits again.
        status, p = self.call("PATCH", f"/api/projects/{pid}/theme", {"lighting": "one warm lamp against blue night"})
        self.assertEqual(p["theme"]["status"], "needs_approval")
        self.assertEqual(p["stage"], "theme")
        self.assertEqual(p["theme"]["approved"]["theme"]["mood"], "quiet wonder", "the approved version is kept")
        second = p["shots"][1]["id"]
        status, err = self.call("POST", f"/api/projects/{pid}/shots/{second}/images", {"models": IMAGE_MODELS})
        self.assertEqual(status, 400)
        self.assertIn("approve it again", err["error"].lower())

        # Ask for a change in words: the director revises it, and it still needs approving.
        status, p = self.call("POST", f"/api/projects/{pid}/theme/changes", {"text": "more fog at sea"})
        self.assertEqual(status, 202, p)
        p = self.theme_is(pid, "needs_approval")
        self.assertIn("more fog at sea", p["theme"]["visual_style"])
        self.assertEqual(p["theme"]["mood"], "quiet wonder", "the rest of the theme is kept")
        self.assertEqual(p["theme"]["lighting"], "one warm lamp against blue night")
        self.assertEqual(self.call("POST", f"/api/projects/{pid}/theme/changes", {"text": " "})[0], 400)

        status, p = self.call("POST", f"/api/projects/{pid}/theme/approve", {"approved": True})
        self.assertEqual(p["theme"]["status"], "approved")
        self.assertEqual(p["theme"]["approved"]["theme"]["lighting"], "one warm lamp against blue night")
        status, p = self.call("POST", f"/api/projects/{pid}/shots/{second}/images", {"models": IMAGE_MODELS})
        self.assertEqual(status, 202, p)


class Base(unittest.TestCase):
    backend = None

    def setUp(self):
        self._env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("ANTHROPIC_")}
        self.tmp = tempfile.TemporaryDirectory()
        offline_data_dir(self.tmp.name)
        self.studio = Studio(self.tmp.name, backend=self.backend or MockComfy(delay=0.0), start_worker=False)

    def tearDown(self):
        self.studio.stop()
        self.tmp.cleanup()
        os.environ.update(self._env)

    def idle(self, pid, studio=None):
        s = studio or self.studio
        return wait_until(lambda: (lambda p: p if not p["busy"] and not p["pending"] else None)(s.projects.get(pid)))

    def drain(self):
        while self.studio.process_next():
            pass

    def ready(self, image_models=IMAGE_MODELS, brief=FILM):
        """A video with one approved image and one approved clip on the hero shot."""
        s = self.studio
        pid = s.projects.create({"brief": brief})["id"]
        s.explore(pid, {"models": image_models})
        self.idle(pid)
        self.drain()
        img = s.projects.get(pid)["shots"][0]["images"][0]["id"]
        s.approve(pid, img)
        s.start_clips(pid, {"models": VIDEO_MODELS, "clips_per_image": 1})
        self.idle(pid)
        self.drain()
        s.approve(pid, s.projects.get(pid)["shots"][0]["videos"][0]["id"])
        return pid


class ThemeTests(Base):
    def test_a_change_made_while_the_director_writes_is_kept(self):
        s = self.studio
        pid = self.ready()
        s.propose_theme(pid)
        self.idle(pid)
        release, started = threading.Event(), threading.Event()

        class SlowDirector(OfflineDirector):
            def theme(self, *a, **kw):
                started.set()
                release.wait(10)
                out = super().theme(*a, **kw)
                return {**out, "mood": "the director's mood", "lighting": "the director's light",
                        "camera_style": "the director's camera"}
        s._director_override = SlowDirector()
        s.request_theme_changes(pid, "darker")
        self.assertTrue(started.wait(5))
        p = s.projects.get(pid)
        self.assertEqual(p["theme"]["status"], "writing")
        with self.assertRaises(ProjectError):
            s.approve_theme(pid)                      # not while it is being written
        s.update_theme(pid, {"mood": "my mood", "lighting": "my light"})
        release.set()
        p = self.idle(pid)
        t = p["theme"]
        self.assertEqual((t["mood"], t["lighting"]), ("my mood", "my light"), "the person's change wins")
        self.assertEqual(t["camera_style"], "the director's camera")
        self.assertEqual(t["status"], "proposed")
        self.assertIn("Kept your changes to lighting, mood", p["activity"][-1]["text"])

    def test_writing_the_theme_survives_a_restart(self):
        s = self.studio
        pid = self.ready()
        s.projects.mutate(pid, lambda p: p.update(busy={"action": "other", "message": "x", "started_at": "now"}))
        p = s.propose_theme(pid)
        self.assertEqual(p["theme"]["status"], "writing")
        p = s.propose_theme(pid)                      # a second click adds nothing
        self.assertEqual(len([x for x in p["pending"] if x["t"] == "theme"]), 1)
        s2 = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        try:
            p = wait_until(lambda: (lambda q: q if q["theme"]["status"] == "proposed" else None)(s2.projects.get(pid)))
            self.assertIsNone(p["theme"]["approved"])
        finally:
            s2.stop()

    def test_a_failed_theme_is_reported_and_can_be_asked_again(self):
        s = self.studio
        pid = self.ready()

        class Broken(OfflineDirector):
            def theme(self, *a, **kw):
                raise D.DirectorError("no theme today")
        s._director_override = Broken()
        s.propose_theme(pid)
        p = self.idle(pid)
        self.assertEqual(p["theme"]["status"], "failed")
        self.assertEqual(p["theme"]["error"]["message"], "no theme today")
        self.assertEqual(p["stage"], "theme")
        s._director_override = None
        s.propose_theme(pid)
        p = self.idle(pid)
        self.assertEqual(p["theme"]["status"], "proposed")
        self.assertIsNone(p["theme"]["error"])

    def test_withdrawing_approval_and_the_shot_list(self):
        s = self.studio
        pid = self.ready(brief={**FILM, "duration_seconds": 30})
        s.propose_theme(pid)
        p = self.idle(pid)
        self.assertEqual(len(p["theme"]["shots"]), 10)
        s.update_theme(pid, {"shots": [{"description": "hero"}, "The bottle on the rocks", {"description": "Reading", "camera": "close-up"}]})
        p = s.approve_theme(pid)
        self.assertEqual([x["description"] for x in p["shots"]][1:], ["The bottle on the rocks", "Reading"])
        self.assertEqual(p["shots"][0]["images"][0]["approval"], "approved")
        p = s.approve_theme(pid, False)
        self.assertEqual(p["theme"]["status"], "proposed")
        self.assertEqual(p["stage"], "theme")

    def test_old_projects_still_open(self):
        s = self.studio
        pid = s.projects.create({"brief": FILM})["id"]
        path = Path(self.tmp.name, "projects", pid, "project.json")
        raw = json.loads(path.read_text())
        for k in ("theme", "theme_required"):
            raw.pop(k)
        raw["concepts"] = [{"id": "k1", "title": "t", "logline": "l", "visual_style": "v", "palette": ["a"],
                            "mood": "m", "setting": "s", "shots": []}]
        raw["concept_id"] = "k1"
        shot = lambda i, imgs: {"id": f"s{i}", "index": i, "description": "d", "camera": "", "image_prompts": {},  # noqa: E731
                                "video_prompts": {}, "images": imgs, "videos": [], "chosen_image_id": None,
                                "chosen_video_id": None, "image_review": None, "video_review": None}
        done = {"id": "c1", "kind": "image", "model_id": "juggernaut_xl", "prompt": "p", "status": "done", "favorite": True}
        raw["shots"] = [shot(0, [done]), shot(1, [{**done, "id": "c2"}]), shot(2, [])]
        path.write_text(json.dumps(raw))
        s2 = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        try:
            p = s2.projects.get(pid)
            self.assertIsNone(p["theme"])
            self.assertFalse(p["theme_required"], "work on later shots already started: carry on as before")
            self.assertEqual(p["shots"][0]["images"][0]["approval"], "approved")
            s2.start_images(pid, "s2", {"models": IMAGE_MODELS})   # allowed, as before the theme step
        finally:
            s2.stop()

    def test_estimate_theme_needs_approved_clips(self):
        s = self.studio
        pid = s.projects.create({"brief": FILM})["id"]
        with self.assertRaises(ProjectError):
            s.director_estimate(pid, {"step": "theme"})


KEEPER = [{"name": "the keeper", "description": "grey beard, yellow oilskin"}]
THEME_EDIT = {"lighting": "one warm lamp against blue night", "camera_style": "slow drifting crane moves",
              "recurring": KEEPER, "shots": [{"description": "hero"}, {"description": "The bottle on the rocks", "camera": "low angle"},
                                             {"description": "Reading the message", "camera": "close-up"}]}


class ReviewFixTests(Base):
    """Fixes from the review of pull request 8."""

    def proposed(self, brief=FILM):
        pid = self.ready(brief=brief)
        self.studio.propose_theme(pid)
        self.idle(pid)
        return pid

    def approved(self):
        pid = self.proposed()
        self.studio.update_theme(pid, THEME_EDIT)
        p = self.studio.approve_theme(pid)
        self.assertEqual(p["theme"]["status"], "approved")
        return pid

    def hero_clip(self, pid):
        return self.studio.projects.get(pid)["shots"][0]["videos"][0]["id"]

    # 1. the whole approved theme reaches every later shot's prompts (offline director)
    def test_later_shots_follow_the_whole_approved_theme_offline(self):
        s = self.studio
        seen = []

        class Recording(OfflineDirector):
            def image_prompts(self, brief, references, concept, shot, models, ref_images):
                seen.append(("image", shot["id"], concept))
                return super().image_prompts(brief, references, concept, shot, models, ref_images)

            def video_prompts(self, brief, references, concept, shot, models, still, clip_seconds=3.0, takes=None):
                seen.append(("video", shot["id"], concept))
                return super().video_prompts(brief, references, concept, shot, models, still, clip_seconds, takes)
        s._director_override = Recording()
        pid = self.approved()
        second = s.projects.get(pid)["shots"][1]["id"]
        s.start_images(pid, second, {"models": ["juggernaut_xl", "realvis_xl"]})
        p = self.idle(pid)
        for mid in ("juggernaut_xl", "realvis_xl"):   # sdxl-style and natural-language prompts
            prompt = p["shots"][1]["image_prompts"][mid]["prompt"]
            self.assertIn("one warm lamp against blue night", prompt, mid)
            self.assertIn("the keeper", prompt, mid)
        self.drain()
        p = s.projects.get(pid)
        s.select(pid, p["shots"][1]["images"][0]["id"])
        s.start_videos(pid, second, {"models": VIDEO_MODELS})
        p = self.idle(pid)
        motion = p["shots"][1]["video_prompts"][VIDEO_MODELS[0]]["prompt"]
        for words in ("one warm lamp against blue night", "slow drifting crane moves", "the keeper"):
            self.assertIn(words, motion)
        kinds = {k for k, sid, c in seen if sid == second and c.get("lighting") and c.get("recurring") == KEEPER}
        self.assertEqual(kinds, {"image", "video"})
        hero_calls = [c for k, sid, c in seen if sid == p["shots"][0]["id"]]
        self.assertTrue(hero_calls and not any(c.get("lighting") for c in hero_calls), "the hero shot isn't changed")

        # The approved version is used: an edit since approval isn't, until it's approved too.
        s.update_theme(pid, {"lighting": "harsh noon sun", "mood": "frantic"})
        p = s.projects.get(pid)
        c = s._shot_concept(p, second)
        self.assertEqual(c["lighting"], "one warm lamp against blue night")
        self.assertNotEqual(c["mood"], "frantic")
        self.assertEqual(s._concept(p)["mood"], "frantic")

    # 2. approve_theme checks again
    def test_approving_after_the_clip_is_withdrawn_is_refused(self):
        s = self.studio
        pid = self.proposed()
        clip = self.hero_clip(pid)
        s.approve(pid, clip, False)
        with self.assertRaises(ProjectError) as e:
            s.approve_theme(pid)
        self.assertIn("no longer has an approved image and an approved example clip", str(e.exception))
        self.assertIsNone(s.projects.get(pid)["theme"]["approved"])
        s.approve(pid, clip)
        self.assertEqual(s.approve_theme(pid)["theme"]["status"], "approved")
        s.approve_theme(pid, False)
        s.reject(pid, clip)
        with self.assertRaises(ProjectError):
            s.approve_theme(pid)

    def test_approving_after_a_concept_switch_is_refused_until_a_new_proposal(self):
        s = self.studio
        pid = self.proposed()
        old = s.projects.get(pid)["concept_id"]
        s.approve_theme(pid)
        new = s.add_custom_concept(pid, {"title": "Storm", "logline": "A storm night", "mood": "tense"})["concepts"][-1]["id"]
        p = s.select_concept(pid, new)
        self.assertEqual(p["theme"]["status"], "needs_proposal")
        self.assertIsNone(p["theme"]["approved"])
        self.assertEqual(p["stage"], "theme")
        second = p["shots"][1]["id"] if len(p["shots"]) > 1 else s.add_shot(pid, {"description": "x"})["shots"][1]["id"]
        with self.assertRaises(ProjectError) as e:
            s.start_images(pid, second, {"models": IMAGE_MODELS})
        self.assertIn("new theme", str(e.exception))
        with self.assertRaises(ProjectError) as e:
            s.approve_theme(pid)
        self.assertIn("another concept", str(e.exception))
        for call in (lambda: s.update_theme(pid, {"mood": "calm"}), lambda: s.request_theme_changes(pid, "calmer")):
            with self.assertRaises(ProjectError):
                call()
        s.propose_theme(pid)
        p = self.idle(pid)
        self.assertEqual((p["theme"]["status"], p["theme"]["mood"]), ("proposed", "tense"))
        self.assertEqual(s.approve_theme(pid)["theme"]["approved"]["concept_id"], new)
        p = s.select_concept(pid, old)             # switching back needs a new proposal too
        self.assertEqual(p["theme"]["status"], "needs_proposal")

    # 3. the hero shot is remembered by id and can't be moved or deleted around the gate
    def test_the_first_shot_is_no_way_round_the_gate(self):
        s = self.studio
        pid = self.proposed()
        p = s.projects.get(pid)
        while len(p["shots"]) < 3:
            p = s.add_shot(pid, {"description": f"later {len(p['shots'])}"})
        hero, later, last = (x["id"] for x in p["shots"][:3])
        self.assertEqual(p["hero_shot_id"], hero)
        with self.assertRaises(ProjectError) as e:
            s.update_shot(pid, later, {"index": 0})      # moving a later shot to index 0
        self.assertIn("stays first until the theme is approved", str(e.exception))
        with self.assertRaises(ProjectError):
            s.update_shot(pid, hero, {"index": 2})
        with self.assertRaises(ProjectError):
            s.delete_shot(pid, hero)
        p = s.projects.get(pid)
        self.assertEqual([x["id"] for x in p["shots"]][0], hero)
        p = s.update_shot(pid, last, {"index": 1})       # later shots may be reordered among themselves
        self.assertEqual([x["id"] for x in p["shots"]][:3], [hero, last, later])
        with self.assertRaises(ProjectError):
            s.start_images(pid, later, {"models": IMAGE_MODELS})

        s.approve_theme(pid)
        p = s.projects.get(pid)
        later = p["shots"][1]["id"]
        p = s.update_shot(pid, later, {"index": 0})      # allowed once the theme is approved
        self.assertEqual(p["shots"][0]["id"], later)
        self.assertEqual(p["hero_shot_id"], hero)
        self.assertEqual(p["exploration"]["shot_id"], hero)
        s.update_theme(pid, {"mood": "changed"})          # needs approval again
        with self.assertRaises(ProjectError):
            s.start_images(pid, later, {"models": IMAGE_MODELS})   # index 0 now, but not the hero
        with self.assertRaises(ProjectError):
            s.delete_shot(pid, hero)

    # 4. a waiting theme request that can no longer start is kept on theme.error
    def test_a_waiting_request_that_cannot_start_is_reported_with_the_words(self):
        s = self.studio
        pid = self.proposed()
        s.projects.mutate(pid, lambda p: p.update(busy={"action": "other", "message": "x", "started_at": "now"}))
        s.request_theme_changes(pid, "more fog at sea")
        s.approve(pid, self.hero_clip(pid), False)
        s.projects.mutate(pid, lambda p: p.update(busy=None))
        s._advance(pid)
        p = s.projects.get(pid)
        self.assertFalse([x for x in p["pending"] if x["t"] == "theme"])
        err = p["theme"]["error"]
        self.assertEqual(err["text"], "more fog at sea")
        self.assertIn("could not start", err["message"])
        self.assertIn("no longer has an approved image", err["message"])
        self.assertIn("more fog at sea", p["activity"][-1]["text"])

    # 5. an offline revision replaces the earlier wording
    def test_an_offline_revision_replaces_the_earlier_wording(self):
        s = self.studio
        pid = self.proposed()
        base = s.projects.get(pid)["theme"]["visual_style"]
        s.request_theme_changes(pid, "more fog at sea")
        self.assertEqual(self.idle(pid)["theme"]["visual_style"], f"{base}, more fog at sea")
        s.request_theme_changes(pid, "warmer sunset tones")
        vs = self.idle(pid)["theme"]["visual_style"]
        self.assertEqual(vs, f"{base}, warmer sunset tones")
        self.assertNotIn("fog", vs)
        s.update_theme(pid, {"visual_style": "my own style"})   # the person's wording is kept
        s.request_theme_changes(pid, "rain")
        self.assertEqual(self.idle(pid)["theme"]["visual_style"], "my own style, rain")


class InstalledOnly(MockComfy):
    """ComfyUI that has Juggernaut XL and LTX-Video 2B distilled, and nothing else."""

    def installed_files(self, folders):
        reg = ModelRegistry()
        out = {f: set() for f in folders}
        for mid in ("juggernaut_xl", "ltxv_2b_distilled"):
            for f in reg.get(mid)["files"]:
                out.setdefault(f["folder"], set()).add(f["name"])
        return out


class InstalledModelsTests(Base):
    backend = InstalledOnly(delay=0.0)

    def test_only_installed_models_are_offered(self):
        s = self.studio
        pid = self.ready(image_models=["juggernaut_xl"])
        s.propose_theme(pid)
        t = self.idle(pid)["theme"]
        self.assertEqual([m["id"] for m in t["model_choices"]["image"]], ["juggernaut_xl"])
        self.assertEqual([m["id"] for m in t["model_choices"]["video"]], ["ltxv_2b_distilled"])
        self.assertEqual((t["image_model"], t["video_model"]), ("juggernaut_xl", "ltxv_2b_distilled"))
        with self.assertRaises(ProjectError) as e:
            s.update_theme(pid, {"image_model": "realvis_xl"})
        self.assertIn("isn't an installed image model", str(e.exception))


class PaidThemeTests(unittest.TestCase):
    model = "claude-opus-5"

    def setUp(self):
        self._env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("ANTHROPIC_")}

        def reply(kw):
            props = schema_of(kw)["properties"]
            if "lighting" in props:
                return {"visual_style": "storm-lit 35mm", "palette": ["slate", "amber", "sea green"], "mood": "hopeful",
                        "setting": "a rock lighthouse", "idea": "a small world opened by a bottle",
                        "lighting": "lamp against storm", "camera_style": "slow push-ins",
                        "recurring": [{"name": "the keeper", "description": "grey beard"}],
                        "image_model": props["image_model"]["enum"][0], "video_model": props["video_model"]["enum"][0],
                        "shots": [{"description": f"shot {i}", "camera": "wide"} for i in range(5)],
                        "note": "kept the storm light"}
            return claude_reply(kw)
        self.fake = FakeAnthropic(reply)
        self._saved = sys.modules.get("anthropic")
        sys.modules["anthropic"] = self.fake.module
        self.tmp = tempfile.TemporaryDirectory()
        Path(self.tmp.name, "settings.json").write_text(json.dumps({"auto_review": False, "director_model": self.model}))
        self.studio = Studio(self.tmp.name, backend=InstalledOnly(delay=0.0), start_worker=False)
        self.studio._director_override = D.ClaudeDirector(self.model, "high", api_key="sk-test")

    def tearDown(self):
        self.studio.stop()
        self.tmp.cleanup()
        if self._saved is None:
            sys.modules.pop("anthropic", None)
        else:
            sys.modules["anthropic"] = self._saved
        os.environ.update(self._env)

    def idle(self, pid):
        return wait_until(lambda: (lambda p: p if not p["busy"] and not p["pending"] else None)(self.studio.projects.get(pid)))

    def ready(self):
        s = self.studio
        pid = s.projects.create({"brief": FILM})["id"]
        s.explore(pid, {"models": ["juggernaut_xl"]})
        self.idle(pid)
        while s.process_next():
            pass
        s.approve(pid, s.projects.get(pid)["shots"][0]["images"][0]["id"])
        s.start_clips(pid, {"models": VIDEO_MODELS, "clips_per_image": 1})
        self.idle(pid)
        while s.process_next():
            pass
        s.approve(pid, s.projects.get(pid)["shots"][0]["videos"][0]["id"])
        return pid

    def test_the_theme_call_sees_the_approved_work_and_offers_installed_models_only(self):
        s = self.studio
        pid = self.ready()
        est = s.director_estimate(pid, {"step": "theme"})
        self.assertEqual([(c["action"], c["images_per_call"]) for c in est["calls"]], [("theme", 2)])
        self.assertGreater(est["cost_usd"], 0)
        before = len(self.fake.calls)
        s.propose_theme(pid)
        p = self.idle(pid)
        kw = self.fake.calls[before]
        props = schema_of(kw)["properties"]
        self.assertEqual(props["image_model"]["enum"], ["juggernaut_xl"])
        self.assertEqual(props["video_model"]["enum"], ["ltxv_2b_distilled"])
        self.assertEqual(sum(b.get("type") == "image" for b in kw["messages"][0]["content"]), 2)
        t = p["theme"]
        self.assertEqual((t["status"], t["source"], t["model"]), ("proposed", "claude", self.model))
        self.assertEqual(t["lighting"], "lamp against storm")
        self.assertEqual(p["concepts"][0]["look"]["model"], self.model)
        self.assertIsNone(t["approved"])
        self.assertEqual(s.settings.budget_state()["calls"], len(self.fake.calls))  # counted in the month's spend

    def test_later_shots_follow_the_whole_approved_theme_with_claude(self):
        s = self.studio
        pid = self.ready()
        s.propose_theme(pid)
        self.idle(pid)
        p = s.approve_theme(pid)
        second = p["shots"][1]["id"]

        def text_of(kw):
            return "\n".join(b.get("text", "") for b in kw["messages"][0]["content"] if b.get("type") == "text")
        before = len(self.fake.calls)
        s.start_images(pid, second, {"models": ["juggernaut_xl"]})
        self.idle(pid)
        sent = text_of(self.fake.calls[before])
        for words in ("Lighting (approved theme): lamp against storm", "Camera style (approved theme): slow push-ins",
                      "the keeper (grey beard)", "Visual style: storm-lit 35mm"):
            self.assertIn(words, sent)
        while s.process_next():
            pass
        s.select(pid, s.projects.get(pid)["shots"][1]["images"][0]["id"])
        before = len(self.fake.calls)
        s.start_videos(pid, second, {"models": VIDEO_MODELS})
        self.idle(pid)
        sent = text_of(self.fake.calls[before])
        self.assertIn("Lighting (approved theme): lamp against storm", sent)
        self.assertIn("the keeper (grey beard)", sent)

    def test_the_monthly_limit_stops_the_theme_before_sending(self):
        s = self.studio
        pid = self.ready()
        s.settings.update({"monthly_budget_usd": round(s.settings.budget_state()["spent_usd"] + 0.05, 2)})
        before = len(self.fake.calls)
        s.propose_theme(pid)
        p = self.idle(pid)
        self.assertEqual(len(self.fake.calls), before, "nothing was sent")
        self.assertEqual(p["theme"]["status"], "failed")
        self.assertEqual(p["last_error"]["reason"], "budget")
        self.assertFalse(s.director_estimate(pid, {"step": "theme"})["budget"]["fits"])

    def test_a_step_does_not_fit_when_its_last_call_would_be_stopped(self):
        """Leftover (a) of PR 7: every call but the last at its typical cost, plus the most the last can cost."""
        s = self.studio
        pid = s.projects.create({"brief": {**FILM, "duration_seconds": 30}})["id"]
        est = s.director_estimate(pid, {"step": "video"})
        typical, most, worst = est["cost_usd"], est["max_call_cost_usd"], est["worst_case_usd"]
        self.assertGreater(worst, max(typical, most))
        left = round((max(typical, most) + worst) / 2, 2)   # typical and the largest call each fit alone
        s.settings.update({"monthly_budget_usd": left})
        s.settings.usage.update({"month": datetime.now().strftime("%Y-%m"), "month_cost_usd": 0.0})
        est = s.director_estimate(pid, {"step": "video"})
        self.assertFalse(est["budget"]["fits"])
        self.assertIn("the last one could need up to", est["message"])
        s.settings.update({"monthly_budget_usd": round(worst + 0.01, 2)})
        self.assertTrue(s.director_estimate(pid, {"step": "video"})["budget"]["fits"])


if __name__ == "__main__":
    unittest.main()
