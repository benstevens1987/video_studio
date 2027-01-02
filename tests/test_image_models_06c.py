"""Task 06c: more image models (Z-Image Turbo, FLUX.2 klein 4B, Qwen-Image 2512, Animagine XL 4.0), quick
ones first, the model chooser, and "Try again with these fixes" / "Try the stronger model"."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import ideas, workflows
from studio.comfy import MockComfy
from studio.director import sdxl_moment
from studio.models import ModelRegistry
from studio.pipeline import Studio
from studio.projects import ProjectError
from tests.test_clip_rounds import offline_data_dir, wait_until

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import download_models  # noqa: E402

BURGER = {"description": "A person eating the juiciest burger you've ever seen", "aspect_ratio": "16:9"}
REG = ModelRegistry()


def classes(graph):
    return [n["class_type"] for n in graph.values()]


def node(graph, cls):
    return next(n for n in graph.values() if n["class_type"] == cls)


class WorkflowTests(unittest.TestCase):
    def test_z_image_turbo_follows_the_template_with_fp16(self):
        g = workflows.build_image(REG.get("z_image_turbo"), "a burger", "", 1, "1:1")
        c = classes(g)
        for n in ("UNETLoader", "ModelComputeDtype", "ModelSamplingAuraFlow", "CLIPLoader", "ConditioningZeroOut",
                  "EmptySD3LatentImage", "KSampler", "VAEDecode"):
            self.assertIn(n, c)
        self.assertEqual(node(g, "ModelComputeDtype")["inputs"]["dtype"], "fp16")
        self.assertEqual(node(g, "CLIPLoader")["inputs"]["type"], "lumina2")
        k = node(g, "KSampler")["inputs"]
        self.assertEqual((k["steps"], k["cfg"], k["sampler_name"], k["scheduler"]), (8, 1, "res_multistep", "simple"))
        self.assertTrue(set(workflows.image_nodes(REG.get("z_image_turbo"))) <= set(c), "the nodes checked before a run")

    def test_flux2_klein_uses_references(self):
        m = REG.get("flux2_klein_4b")
        g = workflows.build_image(m, "a burger", "", 1, "16:9")
        self.assertIn("Flux2Scheduler", classes(g))
        self.assertNotIn("ReferenceLatent", classes(g))
        g = workflows.build_image(m, "a burger", "", 1, "16:9", init_image="a.png", reference_images=["b.png", "c.png"])
        self.assertEqual(classes(g).count("ReferenceLatent"), 6, "three pictures, on the prompt and on the negative")
        self.assertEqual(classes(g).count("LoadImage"), 3)
        self.assertEqual(node(g, "CLIPLoader")["inputs"]["type"], "flux2")

    def test_qwen_image_sizes_lora_and_gguf(self):
        m = REG.get("qwen_image_2512")
        g = workflows.build_image(m, "a burger", "", 1, "16:9")
        lat = node(g, "EmptySD3LatentImage")["inputs"]
        self.assertEqual((lat["width"], lat["height"]), (1664, 928))
        self.assertIn("UnetLoaderGGUF", classes(g))
        self.assertIn("LoraLoaderModelOnly", classes(g))
        self.assertNotIn("ModelComputeDtype", classes(g), "Qwen-Image stays in bf16: ComfyUI excludes fp16 for it")
        self.assertEqual(workflows.image_size("9:16", "qwen_image"), (928, 1664))

    def test_animagine_uses_the_sdxl_workflow_and_its_negative(self):
        g = workflows.build_image(REG.get("animagine_xl_4"), "1girl, eating a burger", "", 1, "1:1")
        self.assertIn("CheckpointLoaderSimple", classes(g))
        negs = [n["inputs"].get("text", "") for n in g.values() if n["class_type"] == "CLIPTextEncode"]
        self.assertTrue(any("lowres" in t for t in negs))
        self.assertIn("dreamshaper_xl_lightning", [m["id"] for m in REG.list("image")])

    def test_no_fp8_or_fp4_files_and_licences_recorded(self):
        for m in REG.list("image"):
            self.assertTrue(m.get("license"), m["id"])
            for f in m["files"]:
                self.assertNotRegex(f["name"].lower(), r"fp8|fp4|nvfp4", m["id"])


class Base(unittest.TestCase):
    installed = "juggernaut_xl,realvis_xl,z_image_turbo,flux2_klein_4b,qwen_image_2512"

    def studio(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        ids = set(self.installed.split(","))
        files: dict = {f["folder"]: set() for f in REG.all_files()}
        for f in REG.all_files(ids):
            files[f["folder"]].add(f["name"])
        files["_nodes"] = {"UnetLoaderGGUF"}
        s = Studio(tmp.name, backend=MockComfy(delay=0.0, installed=files), start_worker=False)
        s.settings.update({"auto_review": False, "variations_per_model": 1})
        self.addCleanup(s.stop)
        return s

    def first_round(self, s, models=None):
        pid = s.projects.create({"brief": BURGER})["id"]
        s.explore(pid, {"models": models} if models else {})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        return pid, s.projects.get(pid)


class TierTests(Base):
    def test_quick_or_heavy_from_measured_times(self):
        s = self.studio()
        z = REG.get("z_image_turbo")
        self.assertEqual(s.model_tier(z), "quick")
        self.assertEqual(s.model_tier(REG.get("qwen_image_2512")), "heavy")
        s.settings.record_time("z_image_turbo", 400)
        self.assertEqual(s.model_tier(z), "heavy", "measured slower than 3 min a picture on this Mac")
        self.assertTrue(s.image_time(z)["timed"])
        s.settings.update({"heavy_image_seconds": 600})
        self.assertEqual(s.model_tier(z), "quick")


class ChooserTests(Base):
    def test_burger_idea_ticks_the_models_best_at_people_and_unticks_old_sdxl(self):
        s = self.studio()
        self.assertEqual(ideas.needs(BURGER["description"]), {"touch", "people"})
        ch = s.image_choices(brief=BURGER)
        self.assertNotIn("juggernaut_xl", ch["ticked"])
        self.assertNotIn("realvis_xl", ch["ticked"])
        self.assertIn("z_image_turbo", ch["ticked"])
        self.assertIn("older SDXL", ch["unticked_note"])
        self.assertEqual([r["id"] for r in ch["heavy"]], ["qwen_image_2512"])
        self.assertEqual(ch["quick"][0]["id"], "z_image_turbo", "the best at people first")
        missing = {r["id"]: r for r in ch["not_installed"]}
        self.assertIn("animagine_xl_4", missing)
        self.assertIn("--models animagine_xl_4", missing["animagine_xl_4"]["command"])
        self.assertGreater(missing["animagine_xl_4"]["download_gb"], 6)

    def test_first_round_runs_quick_models_and_keeps_heavy_for_later(self):
        s = self.studio()
        plan = s.first_round(["z_image_turbo", "qwen_image_2512"], {})
        self.assertEqual((plan["model_ids"], plan["later_model_ids"]), (["z_image_turbo"], ["qwen_image_2512"]))
        heavy = s.first_round(["qwen_image_2512"], {})
        self.assertEqual(heavy["model_ids"], ["qwen_image_2512"])
        self.assertTrue(heavy["heavy_only"])

    def test_remember_keeps_the_choice(self):
        s = self.studio()
        pid = s.projects.create({"brief": BURGER})["id"]
        s.explore(pid, {})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        sid = s.projects.get(pid)["shots"][0]["id"]
        s.projects.mutate(pid, lambda p: p["shots"][0].update(images=[], image_prompts={}))
        s.start_images(pid, sid, {"models": ["flux2_klein_4b", "qwen_image_2512"], "remember": True})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        self.assertEqual(s.settings.get("default_image_models"), ["flux2_klein_4b", "qwen_image_2512"])
        models = {c["model_id"] for c in s.projects.get(pid)["shots"][0]["images"]}
        self.assertEqual(models, {"flux2_klein_4b"})


class OfferTests(Base):
    def test_stronger_offer_and_its_refusals(self):
        s = self.studio()
        pid, p = self.first_round(s, ["z_image_turbo"])
        plan = s.image_plan(pid)
        self.assertEqual(plan["stage"], "done")
        self.assertEqual(plan["stronger"]["state"], "offer")
        self.assertEqual(plan["stronger"]["model"]["id"], "qwen_image_2512")
        self.assertFalse(plan["stronger"]["model"]["timed"])
        img = p["shots"][0]["images"][0]["id"]
        s.approve(pid, img)
        with self.assertRaisesRegex(ProjectError, "approved an image"):
            s.stronger_images(pid, {})
        s.approve(pid, img, False)
        s.reject(pid, img, True, "The burger has no patty")
        s.stronger_images(pid, {"comment": "Show the patty"})
        with self.assertRaises(ProjectError):
            s.stronger_images(pid, {})   # on its way (or still being written)
        wait_until(lambda: not s.projects.get(pid)["busy"])
        shot = s.projects.get(pid)["shots"][0]
        self.assertEqual(s.image_plan(pid)["stronger"]["state"], "busy")
        self.assertIn("qwen_image_2512", {c["model_id"] for c in shot["images"]})
        self.assertIn(img, {c["id"] for c in shot["images"]}, "earlier images are kept")
        self.assertEqual(shot["image_rounds"][-1]["kind"], "stronger")

    def test_verdict_under_the_limit_offers_fixes(self):
        s = self.studio()
        pid, p = self.first_round(s, ["z_image_turbo"])

        def review(p):
            sh = p["shots"][0]
            sh["image_review"] = {"at": "2027-01-01T00:00:00Z", "main_flaw": "The bite looks like a flap of cheese.\nMore."}
            for c in sh["images"]:
                c["review"] = {"score": 5, "issues": "bad hands"}
        s.projects.mutate(pid, review)
        plan = s.image_plan(pid)
        self.assertFalse(plan["verdict"]["good_enough"])
        self.assertEqual(plan["verdict"]["flaw"].rstrip("."), "The bite looks like a flap of cheese")
        self.assertEqual(plan["fixes"]["model_ids"], ["z_image_turbo"])
        s.image_fixes(pid, {"comment": "patty visible"})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        self.assertEqual(s.projects.get(pid)["shots"][0]["image_rounds"][-1]["kind"], "fixes")


class NoHeavyInstalledTests(Base):
    installed = "juggernaut_xl,z_image_turbo"

    def test_says_which_model_to_add_and_its_size(self):
        s = self.studio()
        pid, _ = self.first_round(s, ["z_image_turbo"])
        st = s.image_plan(pid)["stronger"]
        self.assertEqual(st["state"], "add")
        self.assertEqual(st["add"]["id"], "qwen_image_2512")
        self.assertGreater(st["add"]["download_gb"], 30)
        with self.assertRaisesRegex(ProjectError, "download_models.py --models qwen_image_2512"):
            s.stronger_images(pid, {})


class DownloadTests(unittest.TestCase):
    def test_total_counts_shared_files_once(self):
        files = REG.all_files(["z_image_turbo", "flux2_klein_4b"])
        self.assertAlmostEqual(download_models.total_gb(files), 28.8, delta=0.1)
        self.assertEqual(sum(f["name"] == "qwen_3_4b.safetensors" for f in files), 1)

    def test_plan_space_and_confirm(self):
        files = REG.all_files(["qwen_image_2512"])
        text = download_models.plan_text(files, files, 100)
        self.assertIn("qwen-image-2512-Q8_0.gguf", text)
        self.assertIn("40.0 GB", text)
        self.assertTrue(download_models.space_problem(files, 30))
        self.assertFalse(download_models.space_problem(files, 100))
        self.assertTrue(download_models.confirm("?", ask=lambda q: "y"))
        self.assertFalse(download_models.confirm("?", ask=lambda q: ""))

        def eof(q):
            raise EOFError
        self.assertFalse(download_models.confirm("?", ask=eof))


class PromptTests(unittest.TestCase):
    def test_sdxl_moment_and_no_melting_next_to_a_face(self):
        words = sdxl_moment(BURGER["description"]).lower()
        self.assertIn("in front of", words)
        self.assertNotIn("drip", words)
        self.assertNotRegex(words.replace("melted cheese on the patty", ""), r"melt", "melting only on the patty, never by the face")


if __name__ == "__main__":
    unittest.main()
