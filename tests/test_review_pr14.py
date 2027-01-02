"""Fixes from the automated review of pull request 14 (task 06c): the idea words that misfired, the SDXL
moment only for a person eating or drinking, cold first pictures kept out of quick or heavy, memory freed
after a failed heavy image job, the hero shot everywhere, the remembered choice saved only for an accepted
round, the recommended preset, and the small ones."""
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from studio import ideas, workflows
from studio.comfy import ComfyError, MockComfy
from studio.director import sdxl_moment
from studio.models import ModelRegistry
from studio.pipeline import Studio
from studio.projects import ProjectError, new_shot
from studio.settings import Settings
from tests.test_clip_rounds import offline_data_dir, wait_until
from tests.test_image_models_06c import BURGER, REG, Base, node

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import download_models  # noqa: E402
import models_status  # noqa: E402

BEER = "someone drinking a bottle of beer"


# 1 -- the words of an idea ---------------------------------------------------------------------------------
class NeedsTests(unittest.TestCase):
    def test_common_words_no_longer_misfire(self):
        for text in ("A new type of running shoe on a white table", "A bit of sunshine over the hills",
                     "A social feed app on a phone", "A car model reveal", "The soup tastes great",
                     "Ice-cold energy drinks on a beach", "Bite-sized snacks", "A record player on a shelf",
                     "Fish fingers on a plate", "A new watch face", "Baby spinach salad", "Hold music for a call centre"):
            self.assertEqual(ideas.needs(text), set(), text)
        self.assertEqual(ideas.needs("A drawing room with a fireplace"), set(), "no anime for a drawing room")

    def test_people_eating_and_drinking_still_count(self):
        self.assertEqual(ideas.needs(BURGER["description"]), {"touch", "people"})
        self.assertEqual(ideas.needs(BEER), {"touch", "people"})
        self.assertEqual(ideas.needs("She sips a latte"), {"touch", "people"}, "a short verb right after a person")
        self.assertEqual(ideas.needs("A man happily eats a taco"), {"touch", "people"})
        self.assertEqual(ideas.needs("A fashion model on a runway"), {"people"})
        self.assertEqual(ideas.needs("A pencil drawing of a fox"), {"anime"})
        self.assertEqual(ideas.needs("A cat drinking milk"), {"touch"}, "an animal drinking: no person")

    def test_person_action(self):
        self.assertEqual(ideas.person_action(BURGER["description"]), "eat")
        self.assertEqual(ideas.person_action(BEER), "drink")
        self.assertIsNone(ideas.person_action("The soup tastes great"))
        self.assertIsNone(ideas.person_action("A cat drinking milk"))
        self.assertIsNone(ideas.person_action("A woman holding a phone"), "holding is touch, not eating")


# 2 -- one clear moment, only for a person eating or drinking -----------------------------------------------
class MomentTests(unittest.TestCase):
    def test_no_rewrite_without_a_person(self):
        self.assertEqual(sdxl_moment("The soup tastes great"), "The soup tastes great")
        self.assertEqual(sdxl_moment("A cat drinking milk"), "A cat drinking milk")

    def test_the_drink_is_held_in_what_the_idea_names(self):
        beer = sdxl_moment(BEER)
        self.assertIn("about to sip from a bottle of beer", beer)
        self.assertIn("the bottle held just below the lips", beer)
        self.assertNotIn("cup", beer)
        self.assertIn("the can held", sdxl_moment("A woman drinking from a can of cola"))
        self.assertIn("the glass held", sdxl_moment("A man drinking a glass of red wine"))
        self.assertIn("the mug held", sdxl_moment("Someone drinking tea from a mug"))
        self.assertIn("the bottle held", sdxl_moment("A man drinks beer at a bar"), "beer with no vessel: a bottle")
        self.assertIn("the cup held", sdxl_moment("She sips a latte"))

    def test_eating_keeps_the_burger_moment(self):
        words = sdxl_moment(BURGER["description"])
        self.assertIn("A person about to bite into the juiciest burger", words)
        self.assertIn("is about to bite into", sdxl_moment("A man eats a taco"))


# 3 -- a cold first picture doesn't change the tier ---------------------------------------------------------
class RecordingBackend:
    """MockComfy's pictures, timed like a real ComfyUI (not demo mode), recording what it is asked."""
    mock = False

    def __init__(self, fail=False):
        self._m = MockComfy(delay=0.0)
        self.calls, self.fail = [], fail

    def __getattr__(self, name):
        return getattr(self._m, name)

    def run(self, graph, on_progress=None, cancelled=None):
        self.calls.append("run")
        if self.fail:
            raise ComfyError("ComfyUI stopped the job.")
        return self._m.run(graph, on_progress, cancelled)

    def free(self):
        self.calls.append("free")
        return True


class Fresh(unittest.TestCase):
    def studio(self, backend=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        s = Studio(tmp.name, backend=backend or MockComfy(delay=0.0), start_worker=False)
        s.settings.update({"auto_review": False, "variations_per_model": 1})
        self.addCleanup(s.stop)
        return s


class ColdTests(Fresh):
    def test_a_slow_first_picture_keeps_a_quick_model_quick(self):
        s = self.studio()
        z = REG.get("z_image_turbo")
        s.settings.record_time("z_image_turbo", 400, cold=True)    # loading from disk, then the picture
        self.assertEqual(s.model_tier(z), "quick", "a cold run never decides the tier")
        t = s.image_time(z)
        self.assertEqual((t["eta_seconds"], t["timed"], t["first_only"]), (400, True, True),
                         "shown honestly: the only time seen, said to include loading")
        s.settings.record_time("z_image_turbo", 60)
        t = s.image_time(z)
        self.assertEqual((t["eta_seconds"], t["load_seconds"], t["first_only"]), (60, 340, False))
        self.assertEqual(s.round_seconds([z], 2), 60 * 2 + 340, "the load once per round, not per picture")
        for _ in range(3):
            s.settings.record_time("z_image_turbo", 500, cold=True)
        self.assertEqual(s.model_tier(z), "quick", "several cold runs still don't")
        for _ in range(3):
            s.settings.record_time("z_image_turbo", 400)
        self.assertEqual(s.model_tier(z), "heavy", "slow pictures with the model loaded do")

    def test_times_kept_before_the_change_still_count(self):
        s = self.studio()
        s.settings.model_stats["z_image_turbo"] = {"runs": 3, "avg_seconds": 50.0}
        self.assertEqual(s.tier_seconds("z_image_turbo"), 50.0)
        s.settings.record_time("z_image_turbo", 400, cold=True)
        st = s.settings.model_stats["z_image_turbo"]
        self.assertEqual((st["warm_runs"], st["warm_avg_seconds"], st["cold_runs"]), (3, 50.0, 1))
        self.assertEqual(s.model_tier(REG.get("z_image_turbo")), "quick")
        self.assertEqual(Settings(s.settings.stats_path.parent).model_stats["z_image_turbo"]["cold_runs"], 1, "saved")

    def test_the_worker_marks_the_first_picture_of_a_model_cold(self):
        b = RecordingBackend()
        s = self.studio(b)
        pid = s.projects.create({"brief": BURGER})["id"]
        s.explore(pid, {"models": ["z_image_turbo"], "variations": 2})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        imgs = s.projects.get(pid)["shots"][0]["images"]
        self.assertEqual([c["cold_start"] for c in imgs], [True, False])
        st = s.settings.model_stats["z_image_turbo"]
        self.assertEqual((st["cold_runs"], st["warm_runs"]), (1, 1))
        self.assertTrue(s.is_loaded("z_image_turbo"))
        s.check_memory(b, {"min_free_gb": 0})   # nothing needed: nothing freed, still loaded
        self.assertTrue(s.is_loaded("z_image_turbo"))

    def test_a_model_freed_after_every_job_counts_its_real_time(self):
        s = self.studio(RecordingBackend())
        pid = s.projects.create({"brief": BURGER})["id"]
        s.explore(pid, {"models": ["qwen_image_2512"], "variations": 2})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        imgs = s.projects.get(pid)["shots"][0]["images"]
        self.assertEqual([c["cold_start"] for c in imgs], [False, False], "it loads every time, so that is its time")
        self.assertFalse(s.is_loaded("qwen_image_2512"))


# 4 -- a failed heavy image job frees its memory ------------------------------------------------------------
class FreeAfterFailureTests(Fresh):
    def failed_round(self, model_id, setup=None):
        b = RecordingBackend(fail=True)
        s = self.studio(b)
        if setup:
            setup(s)
        pid = s.projects.create({"brief": BURGER})["id"]
        s.explore(pid, {"models": [model_id]})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        c = s.projects.get(pid)["shots"][0]["images"][0]
        self.assertEqual(c["status"], "failed")
        return b, s

    def test_a_heavy_image_model_frees_memory_after_failing(self):
        b, _ = self.failed_round("qwen_image_2512")
        self.assertEqual(b.calls[-1], "free", "as a failed video job does")

    def test_heavy_by_its_time_on_this_mac_too(self):
        def slow(s):
            for _ in range(3):
                s.settings.record_time("z_image_turbo", 400)
        b, s = self.failed_round("z_image_turbo", slow)
        self.assertEqual(s.model_tier(REG.get("z_image_turbo")), "heavy")
        self.assertEqual(b.calls[-1], "free", "model_tier, not the entry's own word")

    def test_a_quick_one_doesnt(self):
        b, s = self.failed_round("z_image_turbo")
        self.assertNotIn("free", b.calls)
        self.assertFalse(s.is_loaded("z_image_turbo"), "but its next job counts as cold")


# 5 -- the hero shot everywhere ------------------------------------------------------------------------------
class HeroShotTests(Base):
    def test_offers_and_idea_follow_the_hero_after_shots_move(self):
        s = self.studio()
        pid, p = self.first_round(s, ["z_image_turbo"])
        hero = p["shots"][0]["id"]

        def move(p):   # a new shot put first, as moving shots around does: the hero stays the hero
            other = new_shot(1, "A sunset over the hills", "static")
            p["shots"].insert(0, other)
        s.projects.mutate(pid, move)
        p = s.projects.get(pid)
        self.assertNotEqual(p["shots"][0]["id"], hero)
        self.assertEqual(p["hero_shot_id"], hero)
        texts = ideas.idea_texts(p)
        self.assertNotIn("A sunset over the hills", texts)
        plan = s.image_plan(pid)
        self.assertEqual(plan["stage"], "done", "the hero's images, not the new first shot's (none)")
        self.assertEqual(plan["stronger"]["state"], "offer")
        s.stronger_images(pid, {})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        shots = {x["id"]: x for x in s.projects.get(pid)["shots"]}
        self.assertIn("qwen_image_2512", {c["model_id"] for c in shots[hero]["images"]})
        self.assertFalse(s.projects.get(pid)["shots"][0]["images"])

    def test_the_app_uses_the_hero_shot(self):
        js = (REPO / "studio" / "static" / "app.js").read_text()
        self.assertEqual(js.count("shots[0]"), 1, "only heroShot's fallback for projects saved before the id")


# 6 -- the remembered choice only for an accepted round ----------------------------------------------------
class RememberTests(Base):
    def test_a_refused_round_changes_nothing(self):
        s = self.studio()
        pid = s.projects.create({"brief": BURGER})["id"]
        with self.assertRaises((KeyError, ProjectError)):
            s.start_images(pid, "no-such-shot", {"models": ["flux2_klein_4b"], "remember": True})
        with self.assertRaises(KeyError):
            s.start_images("no-such-video", "x", {"models": ["flux2_klein_4b"], "remember": True})
        self.assertIsNone(s.settings.get("default_image_models"))

    def test_a_shot_waiting_for_the_theme_changes_nothing(self):
        s = self.studio()
        pid, p = self.first_round(s, ["z_image_turbo"])
        s.projects.mutate(pid, lambda p: p["shots"].append(new_shot(1, "The burger on its own", "static")))
        later = s.projects.get(pid)["shots"][-1]["id"]
        with self.assertRaisesRegex(ProjectError, "theme"):
            s.start_images(pid, later, {"models": ["flux2_klein_4b"], "remember": True})
        self.assertIsNone(s.settings.get("default_image_models"))


# 7 -- the recommended preset ------------------------------------------------------------------------------
class PresetTests(unittest.TestCase):
    def test_recommended_leaves_out_qwen_image(self):
        ids = download_models.preset_ids(REG, "recommended")
        self.assertNotIn("qwen_image_2512", ids)
        self.assertIn("z_image_turbo", ids)
        self.assertAlmostEqual(download_models.total_gb(REG.all_files(set(ids))), 130, delta=1)
        self.assertAlmostEqual(download_models.total_gb(REG.all_files(set(download_models.preset_ids(REG, "starter")))),
                               30, delta=1)
        self.assertIn("qwen_image_2512", download_models.preset_ids(REG, "all"))
        self.assertIn("~130 GB", download_models.__doc__)
        self.assertIn("~130 GB", (REPO / "README.md").read_text())


# 8 -- the small ones ---------------------------------------------------------------------------------------
class FluxDevTests(Base):
    installed = "juggernaut_xl,z_image_turbo,flux_dev"

    def test_flux_dev_is_a_stronger_model(self):
        s = self.studio()
        self.assertEqual(s.model_tier(REG.get("flux_dev")), "heavy", "about 11 min a picture")
        plan = s.first_round(["z_image_turbo", "flux_dev"], {})
        self.assertEqual((plan["model_ids"], plan["later_model_ids"]), (["z_image_turbo"], ["flux_dev"]))
        pid, _ = self.first_round(s, ["z_image_turbo"])
        self.assertEqual(s.image_plan(pid)["stronger"]["model"]["id"], "flux_dev", "Qwen-Image isn't installed")
        self.assertIn("FLUX.1 dev (~11 min a picture) is heavy", (REPO / "README.md").read_text())


class QwenFileTests(unittest.TestCase):
    def test_the_bf16_file_doesnt_stand_in_for_the_gguf(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        files = {f["folder"]: set() for f in REG.all_files()}
        for f in REG.all_files({"qwen_image_2512"}):
            files[f["folder"]].add(f["name"])
        files["unet"].discard("qwen-image-2512-Q8_0.gguf")
        files.setdefault("diffusion_models", set()).add("qwen_image_2512_bf16.safetensors")
        files["unet"].add("qwen_image_2512_bf16.safetensors")
        files["_nodes"] = {"UnetLoaderGGUF"}
        s = Studio(tmp.name, backend=MockComfy(delay=0.0, installed=files), start_worker=False)
        self.addCleanup(s.stop)
        st = s._model_status(REG.get("qwen_image_2512"), s.installed())
        self.assertFalse(st["installed"])
        self.assertIn("qwen-image-2512-Q8_0.gguf", [f["name"] for f in st["missing_files"]])


class NegativeTests(unittest.TestCase):
    def negative(self, cfg):
        m = REG.get("qwen_image_2512")
        m["params"] = {**m["params"], "cfg": cfg}
        g = workflows.build_image(m, "a burger", "blurry", 1, "16:9")
        return g[node(g, "KSampler")["inputs"]["negative"][0]]["class_type"]

    def test_the_negative_is_zeroed_at_cfg_1_or_less(self):
        self.assertEqual(self.negative(1.0), "ConditioningZeroOut", "ignored at cfg 1 even when one is given")
        self.assertEqual(self.negative(0.8), "ConditioningZeroOut")
        self.assertEqual(self.negative(4.0), "CLIPTextEncode")


class StopTests(Fresh):
    def test_stop_waits_for_a_director_call_still_writing(self):
        """The cause of "Directory not empty" in a test's rmtree: a director thread still saving the project
        (or the worker a picture) after stop(), while the temporary folder was being removed."""
        from studio.director import OfflineDirector
        real = OfflineDirector.image_prompts

        def slow(self_, *a, **k):
            time.sleep(0.4)
            return real(self_, *a, **k)
        s = self.studio()
        pid = s.projects.create({"brief": BURGER})["id"]
        with mock.patch.object(OfflineDirector, "image_prompts", slow):
            s.explore(pid, {"models": ["z_image_turbo"]})
            wait_until(lambda: s._threads)
            s.stop()
        self.assertFalse([t for t in s._threads if t.is_alive()], "nothing left to write into the folder")


class StatusTests(Base):
    def test_the_licence_is_said_once(self):
        s = self.studio()
        text = models_status.report(s)
        block = text.split("Qwen-Image 2512  (qwen_image_2512)")[1].split("[")[0]
        self.assertEqual(block.count("licence:"), 1, block)


if __name__ == "__main__":
    unittest.main()
