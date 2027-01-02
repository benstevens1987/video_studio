"""Task 05: make the rest of the video from the approved theme with one action.

``MockModeBuildServerTest`` runs the real ``python3 -m studio.server --mock`` with the free offline
director: a 30-second idea goes from approved theme to one MP4 with a single POST (the MP4 is
checked when ffmpeg is installed). The other tests drive the pipeline directly: a failed shot, a
cancel, a restart, pause/resume, the monthly limit, redoing one shot, the export with short music,
and the fixes from the review of pull request 8.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from studio import director as D
from studio import media
from studio.comfy import ComfyError, MockComfy
from studio.director import OfflineDirector
from studio.pipeline import Studio
from studio.projects import ProjectError
from tests.test_clip_rounds import free_port, offline_data_dir, wait_until

ROOT = Path(__file__).resolve().parent.parent
IMAGE_MODELS = ["juggernaut_xl"]
VIDEO_MODELS = ["ltxv_2b_distilled"]
IDEA_30S = {"description": "A short film about a lighthouse keeper who finds a message in a bottle",
            "video_type": "short_film", "duration_seconds": 30}
IDEA_12S = {**IDEA_30S, "duration_seconds": 12}      # 4 shots of 3 s: quicker tests
HAVE_FFMPEG = bool(shutil.which("ffmpeg")) and bool(shutil.which("ffprobe"))


class FailingImages(MockComfy):
    """Fails the image runs numbered in ``fail`` (1 = the first image run after ``arm()``)."""

    def __init__(self, fail=(2,)):
        super().__init__(delay=0.0)
        self.fail, self.count, self.armed = set(fail), 0, False
        self.graphs = []

    def arm(self):
        self.armed, self.count = True, 0

    def run(self, graph, on_progress=None, cancelled=None):
        self.graphs.append(graph)
        if self.armed and "SaveImage" in {n["class_type"] for n in graph.values()}:
            self.count += 1
            if self.count in self.fail:
                raise ComfyError("ComfyUI ran out of memory.")
        return super().run(graph, on_progress, cancelled)


class FakeExport:
    """Stands in for ffmpeg: records what would be joined and writes a small file."""

    def __init__(self):
        self.calls = []

    def __call__(self, clips, out, w, h, end_card=None, music=None, fps=24, shot_seconds=None, notes=None):
        self.calls.append({"clips": [c.name for c in clips], "shot_seconds": shot_seconds, "music": music,
                           "end_card": end_card})
        out.write_bytes(b"fake mp4")
        return out


class Base(unittest.TestCase):
    brief = IDEA_12S

    def setUp(self):
        self._env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("ANTHROPIC_")}
        self.tmp = tempfile.TemporaryDirectory()
        offline_data_dir(self.tmp.name)
        self.backend = FailingImages(fail=())
        self.studio = Studio(self.tmp.name, backend=self.backend, start_worker=False)
        self.export = FakeExport()
        self._patches = [mock.patch.object(media, "export_ad", self.export),
                         mock.patch.object(media, "duration_seconds", lambda path: 12.0)]
        for x in self._patches:
            x.start()

    def tearDown(self):
        for x in self._patches:
            x.stop()
        self.studio.stop()
        self.tmp.cleanup()
        os.environ.update(self._env)

    def idle(self, pid, studio=None):
        s = studio or self.studio
        return wait_until(lambda: (lambda p: p if not p["busy"] and not p["pending"] else None)(s.projects.get(pid)))

    def drain(self, studio=None):
        s = studio or self.studio
        while s.process_next():
            pass

    def approved_theme(self, brief=None):
        """A video whose theme is approved: one approved image and clip on the hero shot."""
        s = self.studio
        pid = s.projects.create({"brief": brief or self.brief})["id"]
        s.explore(pid, {"models": IMAGE_MODELS})
        self.idle(pid)
        self.drain()
        s.approve(pid, s.projects.get(pid)["shots"][0]["images"][0]["id"])
        s.start_clips(pid, {"models": VIDEO_MODELS, "clips_per_image": 1})
        self.idle(pid)
        self.drain()
        s.approve(pid, s.projects.get(pid)["shots"][0]["videos"][0]["id"])
        s.propose_theme(pid)
        self.idle(pid)
        p = s.approve_theme(pid)
        self.assertEqual(p["theme"]["status"], "approved")
        return pid

    def run_build(self, pid, studio=None, until=("done", "needs_retry", "failed", "paused", "cancelled")):
        """Let the director and the GPU queue work until the build stops."""
        s = studio or self.studio
        for _ in range(500):
            self.idle(pid, s)
            if not s.process_next():
                b = s.projects.get(pid)["build"]
                if b["status"] == "joining":
                    wait_until(lambda: s.projects.get(pid)["build"]["status"] != "joining")
                    b = s.projects.get(pid)["build"]
                if b["status"] in until:
                    return s.projects.get(pid)
        self.fail("the build never stopped")

    def build_jobs_queued(self, pid, studio=None):
        s = studio or self.studio
        p = s.projects.get(pid)
        ids = {c["id"] for sh in p["shots"] for c in sh["images"] + sh["videos"] if c.get("build_id")}
        return [cid for q_pid, cid in s._queue if q_pid == pid and cid in ids]


class BuildTests(Base):
    def test_one_action_makes_every_shot_and_joins_them_in_order(self):
        s = self.studio
        pid = self.approved_theme(IDEA_30S)
        p = s.projects.get(pid)
        n = len(p["shots"])
        self.assertEqual(n, 10, "30 s of 3 s shots")
        plan = s.build_plan(pid)
        self.assertEqual((plan["shot_count"], plan["shots_to_make"], plan["shots_kept"]), (10, 9, 1))
        self.assertEqual((plan["images_to_make"], plan["clips_to_make"]), (9, 9))
        self.assertEqual(plan["image_model"]["id"], p["theme"]["approved"]["theme"]["image_model"])
        self.assertEqual(plan["video_model"]["id"], p["theme"]["approved"]["theme"]["video_model"])
        # Built-in times (corrected to the measured run on Ben's Mac) until the studio measures its own.
        self.assertEqual(plan["image_model"]["eta_seconds"], 120)
        self.assertEqual(plan["video_model"]["eta_seconds"], 390)
        self.assertEqual(plan["image_model"]["basis"], "default")
        self.assertGreaterEqual(plan["estimate_seconds"], 9 * 120 + 9 * 390)
        self.assertEqual(plan["video_seconds"], 30.0)
        self.assertEqual(plan["consistency"]["method"], "image_to_image")
        hero_img = p["shots"][0]["chosen_image_id"]
        self.assertEqual(plan["consistency"]["base_image_id"], hero_img)

        s.start_build(pid)
        self.backend.graphs.clear()
        p = self.run_build(pid)
        b = p["build"]
        self.assertEqual(b["status"], "done", b["message"])
        self.assertEqual(b["counts"], {"kept": 1, "made": 9, "failed": 0, "in_progress": 0, "waiting": 0})
        self.assertEqual(b["fraction"], 1.0)
        self.assertTrue(all(sh["chosen_video_id"] for sh in p["shots"]))
        # One MP4 of every shot in order, each held to the clip length: 10 x 3 s = 30 s.
        self.assertEqual(len(self.export.calls), 1)
        call = self.export.calls[0]
        order = [next(v["file"] for v in sh["videos"] if v["id"] == sh["chosen_video_id"]) for sh in p["shots"]]
        self.assertEqual(call["clips"], order)
        self.assertEqual(call["shot_seconds"], 3.0)
        self.assertIsNone(call["end_card"], "a short film has no end card")
        export = next(e for e in p["exports"] if e["id"] == b["export_id"])
        self.assertEqual(export["status"], "done")
        # Each new image is made image-to-image from the approved image, with the theme's models.
        for sh in p["shots"][1:]:
            img = next(c for c in sh["images"] if c["id"] == sh["chosen_image_id"])
            self.assertEqual((img["model_id"], img["init_image_id"], img["denoise"]), ("juggernaut_xl", hero_img, 0.7))
            self.assertTrue(img["build_id"])
            clip = next(c for c in sh["videos"] if c["id"] == sh["chosen_video_id"])
            self.assertEqual((clip["model_id"], clip["source_image_id"]), ("ltxv_2b_distilled", img["id"]))
        image_graphs = [g for g in self.backend.graphs if "SaveImage" in {n["class_type"] for n in g.values()}]
        self.assertEqual(len(image_graphs), 9)
        for g in image_graphs:
            ks = next(n for n in g.values() if n["class_type"] == "KSampler")
            self.assertEqual(ks["inputs"]["denoise"], 0.7)
            self.assertIn("LoadImage", {n["class_type"] for n in g.values()})
        # The hero shot (approved by the person) is kept as it was.
        self.assertEqual(len(p["shots"][0]["videos"]), 1)

    def test_measured_times_replace_the_defaults(self):
        s = self.studio
        pid = self.approved_theme()
        s.settings.record_time("juggernaut_xl", 200)
        s.settings.record_time("ltxv_2b_distilled", 500)
        plan = s.build_plan(pid)
        self.assertEqual((plan["image_model"]["eta_seconds"], plan["image_model"]["basis"]), (200, "measured"))
        self.assertEqual((plan["video_model"]["eta_seconds"], plan["video_model"]["basis"]), (500, "measured"))
        self.assertGreaterEqual(plan["estimate_seconds"], 3 * 200 + 3 * 500)

    def test_not_before_the_theme_is_approved(self):
        s = self.studio
        pid = self.approved_theme()
        s.update_theme(pid, {"mood": "stormy"})
        with self.assertRaises(ProjectError) as e:
            s.start_build(pid)
        self.assertIn("Approve it again", str(e.exception))
        self.assertIsNone(s.projects.get(pid)["build"])

    def test_a_failed_shot_lets_the_others_finish_and_can_be_retried(self):
        s = self.studio
        pid = self.approved_theme()
        self.backend.fail = {2}          # the second new image fails
        self.backend.arm()
        s.start_build(pid)
        p = self.run_build(pid)
        b = p["build"]
        self.assertEqual(b["status"], "needs_retry", b["message"])
        self.assertEqual((b["counts"]["made"], b["counts"]["failed"]), (2, 1))
        failed = [x for x in b["shots"] if x["state"] == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual((failed[0]["failed_step"], failed[0]["can_retry"]), ("image", True))
        self.assertIn("out of memory", failed[0]["error"])
        self.assertIn("failed", b["message"])
        self.assertFalse(self.export.calls, "no video with a shot missing")
        others = [x for x in b["shots"] if x["state"] == "done" and not x["kept"]]
        before = {x["shot_id"]: (x["image_id"], x["video_id"]) for x in others}

        s.retry_build_shot(pid, failed[0]["shot_id"])
        p = self.run_build(pid)
        b = p["build"]
        self.assertEqual(b["status"], "done", b["message"])
        self.assertEqual({x["shot_id"]: (x["image_id"], x["video_id"]) for x in b["shots"] if x["shot_id"] in before},
                         before, "the other shots weren't made again")
        self.assertEqual(len(self.export.calls), 1)
        with self.assertRaises(ProjectError):
            s.retry_build_shot(pid, failed[0]["shot_id"])     # not failed any more

    def test_a_failed_clip_is_retried_from_its_image(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        self.idle(pid)
        while True:   # run the images; fail the first clip by hand (cancelled = failed shot)
            p = s.projects.get(pid)
            clip = next((c for sh in p["shots"] for c in sh["videos"] if c.get("build_id") and c["status"] == "queued"), None)
            if clip:
                break
            self.assertTrue(s.process_next())
            self.idle(pid)
        s.cancel(pid, clip["id"])
        p = self.run_build(pid)
        st = next(x for x in p["build"]["shots"] if x["state"] == "failed")
        self.assertEqual((st["failed_step"], st["error"]), ("clip", "It was cancelled."))
        img = st["image_id"]
        s.retry_build_shot(pid, st["shot_id"])
        p = self.run_build(pid)
        self.assertEqual(p["build"]["status"], "done")
        st = next(x for x in p["build"]["shots"] if x["shot_id"] == st["shot_id"])
        self.assertEqual(st["image_id"], img, "the image is kept; only the clip is made again")

    def test_cancel_keeps_finished_shots_and_a_new_start_makes_only_the_rest(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        self.idle(pid)
        for _ in range(4):        # 3 images, then the first clip
            self.assertTrue(s.process_next())
            self.idle(pid)
        p = s.projects.get(pid)
        done_shots = [x for x in p["build"]["shots"] if x["state"] == "done" and not x["kept"]]
        self.assertEqual(len(done_shots), 1)
        s.projects.mutate(pid, lambda q: q.update(busy={"action": "other", "message": "x", "started_at": "now"}))
        s._build_tick(pid)
        p = s.cancel_build(pid)
        s.projects.mutate(pid, lambda q: q.update(busy=None))
        b = p["build"]
        self.assertEqual(b["status"], "cancelled")
        self.assertIn("1 finished shot kept", b["message"])
        self.assertFalse([x for x in p["pending"] if x.get("t") == "build"], "waiting director turns dropped")
        self.assertFalse(self.build_jobs_queued(pid), "queued jobs cancelled")
        self.assertFalse(s.process_next())
        self.assertTrue(p["shots"][done_shots[0]["index"]]["chosen_video_id"], "the finished shot is kept")
        with self.assertRaises(ProjectError):
            s.redo_build_shot(pid, done_shots[0]["shot_id"])

        plan = s.build_plan(pid)
        self.assertEqual(plan["shots_kept"], 2)             # the hero and the finished shot
        self.assertEqual(plan["images_to_make"], 0, "the images made before the cancel are used")
        self.assertEqual(plan["clips_to_make"], 2)
        s.start_build(pid)
        p = self.run_build(pid)
        self.assertEqual(p["build"]["status"], "done")

    def test_the_build_carries_on_after_a_restart(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        self.idle(pid)
        self.assertTrue(s.process_next())          # one image done, its motion prompt written
        self.idle(pid)
        s.projects.mutate(pid, lambda q: q.update(busy={"action": "other", "message": "x", "started_at": "now"}))
        self.assertTrue(s.process_next())          # a second image done; its motion prompt waits

        def cut_off(q):                            # ... and the server stops while that call runs
            item = next(x for x in q["pending"] if x["t"] == "build")
            item["running"] = True
        s.projects.mutate(pid, cut_off)
        p = s.projects.get(pid)
        self.assertEqual(p["build"]["status"], "running")
        self.assertEqual(p["build"]["counts"]["in_progress"], 3)
        s.stop()
        s2 = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        try:
            p = s2.projects.get(pid)
            self.assertEqual(p["build"]["status"], "running")
            self.assertTrue(self.build_jobs_queued(pid, s2), "queued images are back in the queue")
            p = self.run_build(pid, s2)
            b = p["build"]
            self.assertEqual(b["status"], "done", b["message"])
            self.assertEqual(b["counts"]["made"], 3)
            self.assertTrue(all(sh["chosen_video_id"] for sh in p["shots"]))
        finally:
            s2.stop()

    def test_a_paused_build_stays_paused_after_a_restart_and_resumes(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        self.idle(pid)
        self.assertTrue(self.build_jobs_queued(pid))
        p = s.pause_build(pid)
        self.assertEqual((p["build"]["status"], p["build"]["pause_reason"]), ("paused", "you"))
        self.assertFalse(self.build_jobs_queued(pid), "nothing new starts")
        self.assertFalse(s.process_next())
        s.stop()
        s2 = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        try:
            self.assertFalse(self.build_jobs_queued(pid, s2), "still paused after the restart")
            p = s2.resume_build(pid)
            self.assertEqual(p["build"]["status"], "running")
            self.assertTrue(self.build_jobs_queued(pid, s2))
            view = s2.build_view(pid)
            self.assertGreater(view["remaining_seconds"], 0)
            p = self.run_build(pid, s2)
            self.assertEqual(p["build"]["status"], "done")
        finally:
            s2.stop()

    def test_the_monthly_limit_pauses_the_build_in_plain_words(self):
        s = self.studio
        pid = self.approved_theme()
        calls = {"n": 0}

        class Limited(OfflineDirector):
            def image_prompts(self, *a, **kw):
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise D.BudgetError("This month's director budget is used up.")
                return super().image_prompts(*a, **kw)
        s._director_override = Limited()
        s.start_build(pid)
        p = self.run_build(pid)
        b = p["build"]
        self.assertEqual((b["status"], b["pause_reason"]), ("paused", "budget"))
        self.assertIn("monthly limit is reached", b["message"])
        self.assertIn("nothing was charged", b["message"])
        self.assertIn("Resume", b["message"])
        self.assertEqual(b["counts"]["failed"], 0, "no shot is failed by the limit")
        made = [x for x in b["shots"] if x["image_id"] and not x["kept"]]
        self.assertEqual(len(made), 1, "the shot made before the limit is kept")

        s._director_override = None
        s.resume_build(pid)
        p = self.run_build(pid)
        self.assertEqual(p["build"]["status"], "done")

    def test_a_theme_change_pauses_the_build(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        self.idle(pid)
        s.update_theme(pid, {"lighting": "harsh noon sun"})
        self.assertTrue(s.process_next())
        p = s.projects.get(pid)
        self.assertEqual((p["build"]["status"], p["build"]["pause_reason"]), ("paused", "theme"))
        self.assertIn("Approve the theme again", p["build"]["message"])
        with self.assertRaises(ProjectError):
            s.resume_build(pid)
        s.approve_theme(pid)
        s.resume_build(pid)
        p = self.run_build(pid)
        self.assertEqual(p["build"]["status"], "done")

    def test_redo_one_shot_without_redoing_the_rest(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        p = self.run_build(pid)
        self.assertEqual(p["build"]["status"], "done")
        before = {sh["id"]: (sh["chosen_image_id"], sh["chosen_video_id"]) for sh in p["shots"]}
        third = p["shots"][2]["id"]
        with self.assertRaises(ProjectError):
            s.redo_build_shot(pid, third, "sideways")
        p = s.redo_build_shot(pid, third)
        self.assertEqual(p["build"]["status"], "running")
        self.assertEqual(before[third], (p["shots"][2]["chosen_image_id"], p["shots"][2]["chosen_video_id"]),
                         "the old take stays picked until the new one is done")
        p = self.run_build(pid)
        after = {sh["id"]: (sh["chosen_image_id"], sh["chosen_video_id"]) for sh in p["shots"]}
        self.assertEqual({k: v for k, v in after.items() if k != third}, {k: v for k, v in before.items() if k != third})
        self.assertNotEqual(after[third][0], before[third][0])
        self.assertNotEqual(after[third][1], before[third][1])
        self.assertEqual(p["build"]["status"], "done")
        self.assertEqual(len(self.export.calls), 2, "joined again with the new shot")
        self.assertEqual(len(p["build"]["exports"]), 2)

        # Only a new clip from the same image.
        p = s.redo_build_shot(pid, third, "clip")
        p = self.run_build(pid)
        sh = p["shots"][2]
        self.assertEqual(sh["chosen_image_id"], after[third][0])
        self.assertNotEqual(sh["chosen_video_id"], after[third][1])

    def test_music_and_end_card_go_to_the_join(self):
        s = self.studio
        pid = self.approved_theme()
        ref = s.refs.add_upload(b"ID3" + b"\x00" * 200, "song.mp3", "audio/mpeg")
        self.assertEqual((ref.kind, ref.media_type), ("audio", "audio/mpeg"))
        plan = s.build_plan(pid, {"music_reference_id": ref.id, "end_card": True})
        self.assertEqual(plan["video_seconds"], 4 * 3 + 2.5)
        with self.assertRaises(ProjectError):
            s.build_plan(pid, {"music_reference_id": "nope"})
        s.start_build(pid, {"music_reference_id": ref.id, "end_card": True})
        p = self.run_build(pid)
        self.assertEqual(p["build"]["status"], "done")
        call = self.export.calls[0]
        self.assertEqual(Path(call["music"]).name, s.refs.path_for(ref).name)
        self.assertTrue(call["end_card"])

    def test_second_start_while_running_is_refused(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        with self.assertRaises(ProjectError) as e:
            s.start_build(pid)
        self.assertIn("already being made", str(e.exception))
        s.cancel_build(pid)
        self.idle(pid)

    def test_deleting_a_shot_mid_build(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        self.idle(pid)
        p = s.projects.get(pid)
        s.delete_shot(pid, p["shots"][3]["id"])
        p = self.run_build(pid)
        self.assertEqual(p["build"]["status"], "done")
        self.assertEqual(p["build"]["shot_count"], 3)


class ExportMusicTests(unittest.TestCase):
    def ffmpeg_cmd(self, music):
        seen = {}

        def run(cmd, **kw):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp, "a.gif")
            clip.write_bytes(b"x")
            song = Path(tmp, "m.mp3")
            song.write_bytes(b"x")
            with mock.patch.object(media, "which", lambda c: "/usr/bin/" + c), \
                    mock.patch.object(media.subprocess, "run", run):
                media.export_ad([clip, clip], Path(tmp, "o.mp4"), 1280, 720, None, song if music else None,
                                shot_seconds=3.0)
        return seen["cmd"]

    def test_short_music_never_cuts_the_video(self):
        cmd = self.ffmpeg_cmd(music=True)
        graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("apad=whole_dur=6.000,atrim=duration=6.000[outa]", graph,
                      "music is padded with silence and trimmed to the video's length")
        self.assertNotIn("-shortest", cmd, "the music never decides the length")
        self.assertEqual(cmd[cmd.index("-t") + 1], "6.000")
        self.assertIn("[outa]", cmd)
        self.assertIn("tpad=stop_mode=clone:stop_duration=3.000,trim=duration=3.000", graph)

    def test_no_music_no_audio(self):
        cmd = self.ffmpeg_cmd(music=False)
        self.assertNotIn("[outa]", cmd)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is not installed")
    def test_real_export_with_short_music_is_as_long_as_the_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            clips = []
            for i in range(4):
                c = Path(tmp, f"c{i}.gif")
                c.write_bytes(media.placeholder_gif(160, 90, i))    # 1.9 s each: held to 3 s
                clips.append(c)
            song = Path(tmp, "song.m4a")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                            "-c:a", "aac", str(song)], check=True, timeout=60)
            out = Path(tmp, "o.mp4")
            media.export_ad(clips, out, 320, 180, None, song, shot_seconds=3.0)
            self.assertAlmostEqual(media.duration_seconds(out), 12.0, delta=0.3)
            long_song = Path(tmp, "long.m4a")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
                            "-c:a", "aac", str(long_song)], check=True, timeout=60)
            media.export_ad(clips, out, 320, 180, None, long_song, shot_seconds=3.0)
            self.assertAlmostEqual(media.duration_seconds(out), 12.0, delta=0.3, msg="long music is cut")


class ReviewFixTests(Base):
    """Leftovers from the review of pull request 8."""

    def test_a_theme_written_for_a_concept_switched_away_from_is_thrown_away(self):
        s = self.studio
        pid = s.projects.create({"brief": self.brief})["id"]
        s.explore(pid, {"models": IMAGE_MODELS})
        self.idle(pid)
        self.drain()
        s.approve(pid, s.projects.get(pid)["shots"][0]["images"][0]["id"])
        s.start_clips(pid, {"models": VIDEO_MODELS, "clips_per_image": 1})
        self.idle(pid)
        self.drain()
        s.approve(pid, s.projects.get(pid)["shots"][0]["videos"][0]["id"])
        release, started = threading.Event(), threading.Event()

        class Slow(OfflineDirector):
            def theme(self, *a, **kw):
                started.set()
                release.wait(10)
                return {**super().theme(*a, **kw), "mood": "the old concept's mood"}
        s._director_override = Slow()
        s.propose_theme(pid)
        self.assertTrue(started.wait(5))
        new = s.add_custom_concept(pid, {"title": "Storm", "logline": "A storm night", "mood": "tense"})["concepts"][-1]["id"]
        s.select_concept(pid, new)
        release.set()
        p = self.idle(pid)
        self.assertIn(p["theme"]["status"] if p["theme"] else "none", ("none", "needs_proposal"))
        self.assertNotEqual((p["theme"] or {}).get("mood"), "the old concept's mood")
        self.assertIn("thrown away", p["activity"][-1]["text"])
        concept = next(c for c in p["concepts"] if c["id"] == new)
        self.assertEqual(concept["mood"], "tense", "the new concept's look isn't touched")

    def test_the_first_shot_cannot_be_deleted_after_approval_either(self):
        s = self.studio
        pid = self.approved_theme()
        p = s.projects.get(pid)
        hero = p["hero_shot_id"]
        with self.assertRaises(ProjectError) as e:
            s.delete_shot(pid, hero)
        self.assertIn("can't be deleted", str(e.exception))
        p = s.update_shot(pid, p["shots"][1]["id"], {"index": 0})     # moved: still found by id
        with self.assertRaises(ProjectError):
            s.delete_shot(pid, hero)
        self.assertTrue(any(x["id"] == hero for x in s.projects.get(pid)["shots"]))
        s.delete_shot(pid, p["shots"][2]["id"])                          # other shots can go

    def test_theme_shots_find_the_first_shot_by_id(self):
        s = self.studio
        pid = self.approved_theme()
        p = s.projects.get(pid)
        hero = p["hero_shot_id"]
        ids = [x["id"] for x in p["shots"]]
        p = s.update_shot(pid, ids[1], {"index": 0})                    # hero now second
        self.assertEqual([x["id"] for x in p["shots"]][:2], [ids[1], hero])
        plan = [{"description": f"plan {i}", "camera": f"cam {i}"} for i in range(len(ids))]
        s.update_theme(pid, {"shots": plan})
        p = s.approve_theme(pid)
        order = [x["id"] for x in p["shots"]]
        self.assertEqual(order[:2], [ids[1], hero], "the hero stays where it was moved to")
        by_id = {x["id"]: x for x in p["shots"]}
        self.assertNotEqual(by_id[hero]["description"], "plan 0", "the hero keeps its own wording")
        self.assertEqual(by_id[ids[1]]["description"], "plan 1", "the first later shot takes the plan's second shot")
        self.assertEqual([by_id[i]["description"] for i in ids[2:]], [f"plan {i}" for i in range(2, len(ids))])
        self.assertEqual(p["hero_shot_id"], hero)


class MockModeBuildServerTest(unittest.TestCase):
    """The real server in --mock mode: approved theme -> one POST -> one MP4 of about 30 seconds."""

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
                                   headers={"Content-Type": "application/json", "Origin": self.base})  # as the page sends
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def project(self, pid):
        return self.call("GET", f"/api/projects/{pid}")[1]

    def wait(self, pid, test, timeout=60):
        return wait_until(lambda: (lambda p: p if test(p) else None)(self.project(pid)), timeout=timeout, step=0.2)

    def test_thirty_second_idea_to_one_mp4(self):
        self.call("PATCH", "/api/settings", {"monthly_budget_usd": 0})
        _, p = self.call("POST", "/api/projects", {"brief": IDEA_30S})
        pid = p["id"]
        self.call("POST", f"/api/projects/{pid}/explore", {"models": IMAGE_MODELS})
        p = self.wait(pid, lambda p: p["shots"] and any(c["status"] == "done" for c in p["shots"][0]["images"]))
        self.call("POST", f"/api/projects/{pid}/candidates/{p['shots'][0]['images'][0]['id']}/approve", {})
        self.call("POST", f"/api/projects/{pid}/clips", {"models": VIDEO_MODELS, "clips_per_image": 1})
        p = self.wait(pid, lambda p: any(c["status"] == "done" for c in p["shots"][0]["videos"]))
        self.call("POST", f"/api/projects/{pid}/candidates/{p['shots'][0]['videos'][0]['id']}/approve", {})
        self.call("POST", f"/api/projects/{pid}/theme")
        self.wait(pid, lambda p: p["theme"] and p["theme"]["status"] == "proposed")
        status, p = self.call("POST", f"/api/projects/{pid}/theme/approve", {})
        self.assertEqual((status, p["theme"]["status"]), (200, "approved"))

        status, plan = self.call("GET", f"/api/projects/{pid}/build/plan")
        self.assertEqual(status, 200, plan)
        self.assertEqual((plan["shot_count"], plan["shots_to_make"]), (10, 9))
        self.assertGreater(plan["finishes_in_seconds"], 60 * 60, "a real run takes over an hour")
        self.assertEqual(plan["video_seconds"], 30.0)

        status, p = self.call("POST", f"/api/projects/{pid}/build", {})     # the one action
        self.assertEqual((status, p["build"]["status"]), (202, "running"))
        status, view = self.call("GET", f"/api/projects/{pid}/build")
        self.assertEqual(status, 200)
        self.assertIn("remaining_seconds", view)
        p = self.wait(pid, lambda p: p["build"]["status"] not in ("running", "joining"), timeout=120)
        b = p["build"]
        self.assertEqual(b["counts"]["made"], 9, b["message"])
        if not HAVE_FFMPEG:
            self.assertEqual(b["status"], "failed")
            self.assertIn("ffmpeg", b["message"])
            return
        self.assertEqual(b["status"], "done", b["message"])
        export = next(e for e in p["exports"] if e["id"] == b["export_id"])
        self.assertTrue(export["file"].endswith(".mp4"))
        self.assertAlmostEqual(export["duration"], 30.0, delta=1.0)
        with urllib.request.urlopen(self.base + export["file_url"], timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertGreater(len(r.read()), 1000)


if __name__ == "__main__":
    unittest.main()
