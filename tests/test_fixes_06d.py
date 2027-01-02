"""Findings from the review of pull request 12 (clips that move), fixed in task 06d.

(a) the offline director's "Try again with more movement" moves on to a new movement each time (the new
    clip keeps its take); (b) a still scene's Stable Video Diffusion takes stay low; (c) "standing still,
    then bolting away" is not a still scene, and a shot description the director wrote never makes one;
    (d) "shaky hands" and "handheld device" stay in a negative prompt; (e) a second "more movement" for
    the same clip is refused while the first is on its way; (f) the "looks alike" check decodes each clip
    once; (g) the person's words after " Also: " are kept in full, and the estimate counts the 8 clips
    (4 frames each) a review really sees.
"""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import motion
from studio.comfy import MockComfy
from studio.director import normalise_video_prompts
from studio.models import ModelRegistry
from studio.pipeline import MAX_CHANGE_TEXT, MORE_MOVEMENT, REVIEW_CLIPS, Studio
from studio.projects import ProjectError
from tests.test_clip_rounds import IMAGE_MODELS, offline_data_dir, wait_until
from tests.test_motion_06a import FOX, ClipBackend, Recorder, make_clip

FFMPEG = bool(shutil.which("ffmpeg"))


def settle(s, pid):
    """Let the director finish what is waiting, then run every queued job."""
    wait_until(lambda: not s.projects.get(pid)["busy"] and not s.projects.get(pid)["pending"])
    while s.process_next():
        pass
    return s.projects.get(pid)


class Base(unittest.TestCase):
    backend = None

    def studio(self, backend=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        s = Studio(tmp.name, backend=backend or MockComfy(delay=0.0), start_worker=False)
        s.settings.update({"auto_review": False})
        self.addCleanup(s.stop)
        return s

    def round(self, s, brief=FOX, per=1, models=("ltxv_2b",)):
        pid = s.projects.create({"brief": brief})["id"]
        s.explore(pid, {"models": IMAGE_MODELS[:1]})
        settle(s, pid)
        img = s.projects.get(pid)["shots"][0]["images"][0]["id"]
        s.approve(pid, img)
        s.start_clips(pid, {"models": list(models), "clips_per_image": per})
        return pid, settle(s, pid)["shots"][0]["videos"]


# (a) -----------------------------------------------------------------------------------------------
class OfflineMoreMovementTests(Base):
    def test_each_try_gets_the_next_movement(self):
        s = self.studio()
        pid, vids = self.round(s)
        c0 = vids[0]
        self.assertEqual(c0["take"], 0)
        s.request_changes(pid, c0["id"], "", more_movement=True)
        c1 = settle(s, pid)["shots"][0]["videos"][-1]
        self.assertEqual((c1["parent_id"], c1["take"]), (c0["id"], 1), "the new clip keeps its take")
        s.request_changes(pid, c1["id"], "", more_movement=True)
        c2 = settle(s, pid)["shots"][0]["videos"][-1]
        self.assertEqual((c2["parent_id"], c2["take"]), (c1["id"], 2))
        prompts = [c0["prompt"], c1["prompt"], c2["prompt"]]
        self.assertEqual(len(set(prompts)), 3, "three different movements, not the same one again")
        self.assertEqual(len({c0["motion_summary"], c1["motion_summary"], c2["motion_summary"]}), 3)


# (b) -----------------------------------------------------------------------------------------------
class StillSvdTests(unittest.TestCase):
    def test_still_scene_svd_takes_stay_low(self):
        svd = ModelRegistry().get("svd_xt")
        answer = {"prompts": [{"model_id": "svd_xt", "take": t, "motion_intensity": "low"} for t in range(3)]}
        still = normalise_video_prompts(answer, [svd], {"svd_xt": 3}, still=True)["svd_xt"]
        self.assertEqual([x["motion_intensity"] for x in still], ["low", "low", "low"])
        moving = normalise_video_prompts(answer, [svd], {"svd_xt": 3}, still=False)["svd_xt"]
        self.assertEqual(len({x["motion_intensity"] for x in moving}), 3, "moving scenes still get different ones")


# (c) -----------------------------------------------------------------------------------------------
class StillSceneWordsTests(Base):
    def test_movement_after_a_still_moment_is_not_a_still_scene(self):
        for text in ("a fox standing still, then bolting away", "A man sits still until the phone rings.",
                     "the deer stands still before it leaps the fence"):
            self.assertFalse(motion.wants_still({"description": text}), text)
        for text in ("A fox standing still in the snow.", "the cat stays still. Rain falls outside.",
                     "A still scene of a lake"):
            self.assertTrue(motion.wants_still({"description": text}), text)

    def test_a_shot_the_director_wrote_doesnt_make_the_scene_still(self):
        self.assertFalse(motion.wants_still(FOX, {"description": "The fox stands still in the snow"}))
        self.assertTrue(motion.wants_still(FOX, {"description": "The fox stands still in the snow",
                                                 "description_by": "person"}))

    def test_who_wrote_each_shot_is_kept(self):
        s = self.studio()
        pid = s.projects.create({"brief": FOX})["id"]
        s.generate_concepts(pid)
        p = wait_until(lambda: (lambda q: q if q["concepts"] and not q["busy"] else None)(s.projects.get(pid)))
        p = s.select_concept(pid, p["concepts"][0]["id"])
        self.assertNotIn("description_by", p["shots"][0], "the director's concept")
        p = s.update_shot(pid, p["shots"][0]["id"], {"description": "The fox stands perfectly still"})
        self.assertEqual(p["shots"][0]["description_by"], "person")
        self.assertTrue(motion.wants_still(p["brief"], p["shots"][0]))
        p = s.add_shot(pid, {"description": "The fox runs"})
        self.assertEqual(p["shots"][-1]["description_by"], "person")
        p = s.add_custom_concept(pid, {"title": "Mine", "shots": [{"description": "A still life of a lantern"}]})
        p = s.select_concept(pid, p["concepts"][-1]["id"])
        self.assertEqual(p["shots"][0].get("description_by"), "person")

    @unittest.skipUnless(FFMPEG, "ffmpeg is not installed")
    def test_barely_moves_shows_when_movement_follows(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clip = make_clip(Path(tmp.name) / "nearly.mp4", "nearly_still")
        s = self.studio(ClipBackend([clip]))
        pid, vids = self.round(s, {**FOX, "description": "A fox standing still, then bolting away"})
        self.assertTrue(vids[0]["motion_check"]["barely_moves"], vids[0]["motion_check"])
        self.assertFalse(vids[0]["motion_check"]["still_wanted"])


# (d) -----------------------------------------------------------------------------------------------
class NegativeTermsTests(unittest.TestCase):
    def test_whole_terms_only(self):
        self.assertEqual(motion.clean_negative("shaky hands, handheld device, blurry"),
                         "shaky hands, handheld device, blurry")
        self.assertEqual(motion.clean_negative("shaky, handheld, shaky camera, handheld footage, camera shake, "
                                               "low quality"), "low quality")


# (e) -----------------------------------------------------------------------------------------------
class OneMoreMovementAtATimeTests(Base):
    def test_second_request_is_refused_while_one_is_on_its_way(self):
        s = self.studio()
        pid, vids = self.round(s)
        c = vids[0]
        with mock.patch.object(s, "_advance"):          # keep it waiting for the director
            s.request_changes(pid, c["id"], "", more_movement=True)
            self.assertTrue(s.more_movement_pending(s.projects.get(pid), c["id"]))
            with self.assertRaisesRegex(ProjectError, "already on its way"):
                s.request_changes(pid, c["id"], "", more_movement=True)
        s._advance(pid)
        wait_until(lambda: not s.projects.get(pid)["busy"] and not s.projects.get(pid)["pending"])
        p = s.projects.get(pid)
        self.assertTrue(s.more_movement_pending(p, c["id"]), "its new take is queued")
        with self.assertRaises(ProjectError):
            s.request_changes(pid, c["id"], "", more_movement=True)
        p = settle(s, pid)
        self.assertFalse(s.more_movement_pending(p, c["id"]))
        self.assertEqual(sum(v.get("parent_id") == c["id"] for v in p["shots"][0]["videos"]), 1)
        s.request_changes(pid, c["id"], "", more_movement=True)     # finished: asking again is fine
        # Other changes in words are not held back by it.
        s.request_changes(pid, c["id"], "slower camera")


# (f) -----------------------------------------------------------------------------------------------
@unittest.skipUnless(FFMPEG, "ffmpeg is not installed")
class AlikeCacheTests(Base):
    def test_each_clip_is_decoded_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clips = [make_clip(Path(tmp.name) / f"{k}.mp4", k) for k in ("moving", "moving_back", "nearly_still")]
        s = self.studio(ClipBackend(clips))
        with mock.patch.object(motion, "samples_of", wraps=motion.samples_of) as decode:
            pid, vids = self.round(s, per=3)
        self.assertEqual(len(vids), 3)
        self.assertEqual(decode.call_count, 3, "three clips, three decodes (it was 1 + 2 + 3 before)")
        self.assertEqual(len({str(c.args[0]) for c in decode.call_args_list}), 3)


# (g) -----------------------------------------------------------------------------------------------
class TextAndEstimateTests(Base):
    def test_the_persons_words_are_kept_in_full(self):
        s = self.studio()
        pid, vids = self.round(s)
        words = ("x" * (MAX_CHANGE_TEXT - 3)) + "end"
        with mock.patch.object(s, "_advance"):
            p = s.request_changes(pid, vids[0]["id"], words, more_movement=True)
        item = p["pending"][-1]
        self.assertEqual(item["text"], MORE_MOVEMENT + " Also: " + words)
        self.assertTrue(item["text"].endswith("end"))

    def test_review_estimate_counts_eight_clips_of_four_frames(self):
        s = self.studio()
        s.settings.update({"auto_review": True})
        s._director_override = Recorder()
        pid = s.projects.create({"brief": FOX})["id"]
        s._director_override = None
        s.explore(pid, {"models": IMAGE_MODELS, "variations": 2})
        p = settle(s, pid)
        for c in p["shots"][0]["images"]:
            s.approve(pid, c["id"])
        s._director_override = Recorder()
        est = s.director_estimate(pid, {"step": "clips", "models": ["ltxv_2b"], "clips_per_image": 4})
        review = next(c for c in est["calls"] if c["action"] == "review")
        self.assertEqual(REVIEW_CLIPS, 8)
        self.assertEqual(review["images_per_call"], 8 * Studio.REVIEW_FRAMES, est["calls"])


if __name__ == "__main__":
    unittest.main()
