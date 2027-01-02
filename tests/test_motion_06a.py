"""Task 06a: example clips that really move.

Covered: the LTX-Video workflow values (start-image strength 1.0 by default, LTXVPreprocess compression
off by default and used only when ComfyUI has the node, both tunable per model); motion prompts that
describe the main action and never ban movement (Claude/ChatGPT prompts, the offline director, the
whole-video build); separate, complete takes from one director call per image; the check after each
clip on a still and a moving sample ("Barely moves", takes that look alike, a still scene left out,
"Try again with more movement"); the review seeing several frames of a clip in order; the only
installed video model named on the clips screen; and real_test.py's sweep.

Sample clips are made here with ffmpeg (lavfi); tests that need it are skipped without it. Nothing here
runs a real model: real movement is only measured on a Mac with ComfyUI (scripts/real_test.py --sweep).
"""
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from studio import director as D
from studio import media, motion, workflows
from studio.comfy import MockComfy
from studio.director import OfflineDirector, PromptDirector, normalise_video_prompts
from studio.models import ModelRegistry
from studio.pipeline import MORE_MOVEMENT, Studio
from studio.projects import ProjectError
from studio.settings import Settings, SettingsError
from tests.test_clip_rounds import IMAGE_MODELS, offline_data_dir, wait_until

FFMPEG = bool(shutil.which("ffmpeg"))
FOX = {"description": "A red fox exploring a snowy old town at night", "video_type": "short_film",
       "duration_seconds": 12}
# What the director wrote for Ben's real clips: the fox stands and holds still, motion banned.
OLD_PROMPT = ("A red fox stands on a snowy street. It holds still, then slowly turns its head. Soft light.")
OLD_NEGATIVE = "fast motion, camera shake, blurry, low quality, watermark, motion smear"


def make_clip(path: Path, kind: str) -> Path:
    """A 3 s sample clip: still (one grey frame), nearly_still (a grey frame with faint noise, like the
    real clips at about 1.5 of 255), moving (a white box crossing), fade (black to white over time)."""
    src = {
        "still": ["-f", "lavfi", "-i", "color=c=gray:s=160x90:d=3:r=24"],
        "nearly_still": ["-f", "lavfi", "-i", "color=c=gray:s=160x90:d=3:r=24,noise=alls=8:allf=t"],
        "moving": ["-f", "lavfi", "-i", "color=c=black:s=160x90:d=3:r=24", "-f", "lavfi", "-i",
                   "color=c=white:s=40x40:d=3:r=24", "-filter_complex", "[0][1]overlay=x='t*40':y=25"],
        "moving_back": ["-f", "lavfi", "-i", "color=c=black:s=160x90:d=3:r=24", "-f", "lavfi", "-i",
                        "color=c=white:s=40x40:d=3:r=24", "-filter_complex", "[0][1]overlay=x='120-t*40':y=25"],
        "fade": ["-f", "lavfi", "-i", "color=c=white:s=160x90:d=3:r=24,fade=in:0:72"],
    }[kind]
    subprocess.run(["ffmpeg", "-v", "error", "-y", *src, "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
                   check=True, timeout=60)
    return path


class ClipBackend(MockComfy):
    """MockComfy that records each graph and answers video jobs with the sample clips in ``clips``
    (in turn), so the check after each clip measures real files."""

    def __init__(self, clips=(), nodes=("LTXVPreprocess",)):
        super().__init__(delay=0.0)
        self.clips, self.graphs, self.nodes, self.i = list(clips), [], set(nodes), 0

    def has_node(self, class_type):
        return class_type in self.nodes

    def run(self, graph, on_progress=None, cancelled=None):
        self.graphs.append(graph)
        if "SaveVideo" in {n["class_type"] for n in graph.values()} and self.clips:
            path = self.clips[self.i % len(self.clips)]
            self.i += 1
            return [(Path(path).read_bytes(), "clip.mp4")]
        return super().run(graph, on_progress, cancelled)


def nodes_of(graph, cls):
    return [(nid, n) for nid, n in graph.items() if n["class_type"] == cls]


class Recorder(PromptDirector):
    """A director that records what it is asked and answers from ``answers`` (per action)."""
    name = "recorder"

    def __init__(self, answers=None):
        super().__init__()
        self.asked, self.answers = [], answers or {}

    def _call(self, action, content, schema, effort=None, max_tokens=0):
        self.asked.append({"action": action, "content": content, "schema": schema})
        a = self.answers.get(action)
        return a(content) if callable(a) else (a or {})


# 1 -- the workflow --------------------------------------------------------------------------------
class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.reg = ModelRegistry()

    def graph(self, mid="ltxv_2b", overrides=None, nodes=None):
        return workflows.build_video(self.reg.get(mid), "A fox walks", "", 1, "16:9", "start.png", 3.0,
                                     overrides, nodes=nodes)

    def test_defaults_keep_the_approved_picture(self):
        for mid in ("ltxv_2b", "ltxv_2b_distilled"):
            m = self.reg.get(mid)
            self.assertEqual((m["params"]["strength"], m["params"]["img_compression"]), (1.0, 0))
            g = self.graph(mid, nodes={"LTXVPreprocess"})
            (_, i2v), = nodes_of(g, "LTXVImgToVideo")
            self.assertEqual(i2v["inputs"]["strength"], 1.0)
            self.assertEqual(nodes_of(g, "LTXVPreprocess"), [], "compression is off by default")
            (load_id, _), = nodes_of(g, "LoadImage")
            self.assertEqual(i2v["inputs"]["image"], [load_id, 0])

    def test_strength_and_compression_are_tunable(self):
        g = self.graph(overrides={"strength": 0.15, "img_compression": 35}, nodes={"LTXVPreprocess"})
        (pre_id, pre), = nodes_of(g, "LTXVPreprocess")
        (load_id, _), = nodes_of(g, "LoadImage")
        (_, i2v), = nodes_of(g, "LTXVImgToVideo")
        self.assertEqual(pre["inputs"], {"image": [load_id, 0], "img_compression": 35})
        self.assertEqual(i2v["inputs"]["image"], [pre_id, 0], "the compressed picture is the start image")
        self.assertEqual(i2v["inputs"]["strength"], 0.15)

    def test_preprocess_only_when_comfyui_has_the_node(self):
        for nodes in (None, set(), {"SomethingElse"}):
            g = self.graph(overrides={"img_compression": 35}, nodes=nodes)
            self.assertEqual(nodes_of(g, "LTXVPreprocess"), [])

    def test_values_are_clamped_and_other_families_ignore_them(self):
        self.assertEqual(workflows.clean_params({"strength": 3, "img_compression": -5, "steps": 99, "x": True}),
                         {"strength": 1.0, "img_compression": 0})
        self.assertEqual(workflows.clean_params({"strength": True}), {})
        g = workflows.build_video(self.reg.get("wan22_ti2v_5b"), "p", "", 1, "16:9", "s.png", 3.0,
                                  {"strength": 0.2, "img_compression": 35}, nodes={"LTXVPreprocess"})
        self.assertEqual(nodes_of(g, "LTXVPreprocess"), [])

    def test_default_negative_never_bans_movement(self):
        g = self.graph()
        texts = [n["inputs"]["text"] for _, n in nodes_of(g, "CLIPTextEncode")]
        self.assertEqual(texts[1], workflows.DEFAULT_VIDEO_NEGATIVE)
        for banned in ("fast motion", "camera shake", "static", "jitter"):
            self.assertNotIn(banned, workflows.DEFAULT_VIDEO_NEGATIVE)

    def test_models_json_can_change_one_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "models.json").write_text(json.dumps([{"id": "ltxv_2b", "params": {"strength": 0.6}}]))
            m = ModelRegistry(tmp).get("ltxv_2b")
        self.assertEqual(m["params"]["strength"], 0.6)
        self.assertEqual(m["params"]["steps"], 30, "the other values are kept")

    def test_setting_model_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Settings(tmp)
            self.assertEqual(s.get("model_params"), {})
            s.update({"model_params": {"ltxv_2b": {"strength": 0.6, "img_compression": 35}}})
            self.assertEqual(s.get("model_params"), {"ltxv_2b": {"strength": 0.6, "img_compression": 35}})
            for bad in ({"ltxv_2b": {"strength": 2}}, {"ltxv_2b": {"steps": 4}}, {"ltxv_2b": 1}, [],
                        {"ltxv_2b": {"img_compression": True}}):
                with self.assertRaises(SettingsError, msg=bad):
                    s.update({"model_params": bad})
            for k in ("still_clip_below", "alike_clips_below"):
                s.update({k: 6})
                self.assertEqual(s.get(k), 6.0)
                with self.assertRaises(SettingsError):
                    s.update({k: 300})


class StudioWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        offline_data_dir(self.tmp.name)
        self.backend = ClipBackend()
        self.s = Studio(self.tmp.name, backend=self.backend, start_worker=False)

    def tearDown(self):
        self.s.stop()
        self.tmp.cleanup()

    def clip_graph(self, params=None, nodes=("LTXVPreprocess",)):
        s = self.s
        self.backend.nodes = set(nodes)
        self.backend.graphs.clear()
        pid = s.projects.create({"brief": FOX})["id"]
        s.explore(pid, {"models": IMAGE_MODELS[:1]})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        img = s.projects.get(pid)["shots"][0]["images"][0]["id"]
        s.approve(pid, img)
        s.start_clips(pid, {"models": ["ltxv_2b"], "clips_per_image": 1})
        wait_until(lambda: not s.projects.get(pid)["busy"] and not s.projects.get(pid)["pending"])
        if params:
            s.projects.mutate(pid, lambda p: p["shots"][0]["videos"][0].update(params=params))
        while s.process_next():
            pass
        g = next(g for g in self.backend.graphs if nodes_of(g, "SaveVideo"))
        return g, s.projects.get(pid)["shots"][0]["videos"][0]

    def test_the_setting_reaches_the_workflow(self):
        g, c = self.clip_graph()
        self.assertEqual(nodes_of(g, "LTXVImgToVideo")[0][1]["inputs"]["strength"], 1.0)
        self.assertEqual(nodes_of(g, "LTXVPreprocess"), [])
        self.s.settings.update({"model_params": {"ltxv_2b": {"strength": 0.5, "img_compression": 30}}})
        g, c = self.clip_graph()
        self.assertEqual(nodes_of(g, "LTXVImgToVideo")[0][1]["inputs"]["strength"], 0.5)
        self.assertEqual(nodes_of(g, "LTXVPreprocess")[0][1]["inputs"]["img_compression"], 30)
        self.assertEqual(c["params_used"], {"strength": 0.5, "img_compression": 30})
        # A clip's own values (scripts/real_test.py --sweep) win over the setting.
        g, c = self.clip_graph({"strength": 0.15, "img_compression": 0})
        self.assertEqual(nodes_of(g, "LTXVImgToVideo")[0][1]["inputs"]["strength"], 0.15)
        self.assertEqual(nodes_of(g, "LTXVPreprocess"), [])

    def test_no_preprocess_node_means_no_compression(self):
        self.s.settings.update({"model_params": {"ltxv_2b": {"img_compression": 35}}})
        g, c = self.clip_graph(nodes=())
        self.assertEqual(nodes_of(g, "LTXVPreprocess"), [])
        self.assertEqual(c["status"], "done")
        self.assertEqual(c["params_used"]["img_compression"], 0)
        self.assertIn("LTXVPreprocess", c["params_note"])


# 2 -- motion prompts ----------------------------------------------------------------------------
class PromptTests(unittest.TestCase):
    def test_guide_asks_for_the_main_action_and_never_bans_movement(self):
        g = D.VIDEO_GUIDE
        self.assertIn("MAIN ACTION", g)
        self.assertIn("within the first second", g)
        self.assertIn("in the order it happens", g)
        self.assertIn("never write that the subject stands, holds still", g)
        self.assertIn("never ban movement", g)
        self.assertIn("unless the person asked for a still scene", g)

    def test_the_request_names_the_takes_and_the_schema_has_take_and_summary(self):
        d = Recorder({"video_prompts": {"prompts": []}})
        models = [ModelRegistry().get("ltxv_2b")]
        d.video_prompts(FOX, [], None, {"description": "The fox explores"}, models, None, 3.0, takes={"ltxv_2b": 2})
        ask = d.asked[-1]
        text = ask["content"][-1]["text"]
        self.assertIn("ltxv_2b: 2 takes", text)
        self.assertIn("clearly different movements", text)
        self.assertIn("not the same prompt with a sentence added", text)
        self.assertNotIn("still scene", text.split("Takes per model")[1])
        props = ask["schema"]["properties"]["prompts"]["items"]["properties"]
        self.assertEqual(set(props), {"model_id", "take", "summary", "prompt", "negative_prompt", "motion_intensity"})
        self.assertEqual(len(d.asked), 1, "one call for all takes")

    def test_a_still_scene_is_allowed_when_asked_for(self):
        d = Recorder({"video_prompts": {"prompts": []}})
        brief = {**FOX, "description": "A still scene: a fox sits motionless in the snow"}
        d.video_prompts(brief, [], None, None, [ModelRegistry().get("ltxv_2b")], None, 3.0)
        self.assertIn(D.STILL_SCENE, d.asked[-1]["content"][-1]["text"])

    def test_wants_still(self):
        self.assertFalse(motion.wants_still(FOX))
        self.assertFalse(motion.wants_still({"description": "Animate this still image of a fox walking"}))
        for text in ("A still scene of a lake", "a static shot of the harbour", "the cat sits perfectly still",
                     "a cinemagraph of steam", "no movement, just light"):
            self.assertTrue(motion.wants_still({"description": text}), text)
        # A shot description counts when the person wrote it (06d: not when the director did).
        self.assertTrue(motion.wants_still(FOX, {"description": "Freeze-frame on the fox", "description_by": "person"}))
        self.assertFalse(motion.wants_still(FOX, {"description": "Freeze-frame on the fox"}))
        self.assertTrue(motion.wants_still(FOX, None, [{"role": "motion", "notes": "locked-off camera"}]))

    def test_negative_prompts_lose_words_that_ban_movement(self):
        self.assertEqual(motion.clean_negative(OLD_NEGATIVE), "blurry, low quality, watermark, motion smear")
        self.assertEqual(motion.clean_negative("Camera shake; shaky camera, excessive movement, motion, jitter"),
                         "jitter")
        self.assertEqual(motion.clean_negative(OLD_NEGATIVE, still=True), OLD_NEGATIVE)
        self.assertEqual(motion.clean_negative(""), "")

    def test_offline_takes_move_and_differ(self):
        models = [ModelRegistry().get("ltxv_2b"), ModelRegistry().get("svd_xt")]
        res = OfflineDirector().video_prompts(FOX, [], None, {"description": "The fox explores the old town"},
                                              models, None, 3.0, takes={"ltxv_2b": 3, "svd_xt": 2})
        p = normalise_video_prompts(res, models, {"ltxv_2b": 3, "svd_xt": 2})
        ltx = p["ltxv_2b"]
        self.assertEqual(len(ltx), 3)
        self.assertEqual(len({t["prompt"] for t in ltx}), 3)
        self.assertEqual(len({t["summary"] for t in ltx}), 3)
        for t in ltx:
            self.assertIsNone(motion.STILL_WORDS.search(t["prompt"]), t["prompt"])
            self.assertIn("The fox explores the old town", t["prompt"])
            self.assertIn("natural speed", t["prompt"])
            self.assertEqual(motion.clean_negative(t["negative_prompt"]), t["negative_prompt"])
        self.assertEqual(len({t["motion_intensity"] for t in p["svd_xt"]}), 2, "SVD takes differ in intensity")
        self.assertNotIn("low", {t["motion_intensity"] for t in p["svd_xt"]})
        # A still scene the person asked for: the offline director keeps the subject still.
        still = OfflineDirector().video_prompts({"description": "A still scene of a fox"}, [], None, None,
                                                models[:1], None, 3.0)
        self.assertIn("stays still, as asked", still["prompts"][0]["prompt"])

    def test_missing_or_repeated_takes_become_complete_different_prompts(self):
        models = [ModelRegistry().get("ltxv_2b")]
        takes = {"ltxv_2b": 3}
        walk = "A red fox walks steadily forward through fresh snow, past the camera. Natural speed."
        answer = {"prompts": [
            {"model_id": "ltxv_2b", "take": 0, "summary": "Walks past the camera", "prompt": walk,
             "negative_prompt": OLD_NEGATIVE, "motion_intensity": "medium"},
            {"model_id": "ltxv_2b", "take": 1, "summary": "Same again", "prompt": walk + " ",
             "negative_prompt": "", "motion_intensity": "high"}]}
        spare = OfflineDirector().video_prompts(FOX, [], None, None, models, None, 3.0, takes=takes)
        p = normalise_video_prompts(answer, models, takes, fallback=spare)["ltxv_2b"]
        self.assertEqual(p[0]["prompt"], walk)
        self.assertEqual(p[0]["negative_prompt"], "blurry, low quality, watermark, motion smear")
        self.assertNotEqual(p[1]["prompt"].strip(), walk.strip(), "the repeat is replaced by a different movement")
        self.assertFalse(p[1]["prompt"].startswith(walk), "never the same prompt with a sentence added")
        self.assertEqual(len({x["prompt"] for x in p}), 3)
        self.assertTrue(all(x["summary"] for x in p))

    def test_build_motion_prompts_follow_the_same_rules(self):
        # The whole-video build asks the director through the same helper (one take per shot).
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        s = Studio(tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        self.addCleanup(s.stop)
        rec = Recorder({"video_prompts": {"prompts": [
            {"model_id": "ltxv_2b", "take": 0, "summary": "Walks on", "prompt": "The fox walks on.",
             "negative_prompt": OLD_NEGATIVE, "motion_intensity": "medium"}]}})
        pid = s.projects.create({"brief": FOX})["id"]
        s.explore(pid, {"models": IMAGE_MODELS[:1]})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        snap = s.projects.get(pid)
        out = s._motion_prompts(rec, snap, snap["shots"][0]["id"], [ModelRegistry().get("ltxv_2b")], None,
                                {"ltxv_2b": 1})
        self.assertEqual(out["ltxv_2b"][0]["negative_prompt"], "blurry, low quality, watermark, motion smear")
        self.assertIn("MAIN ACTION", rec.asked[-1]["content"][-1]["text"])
        import inspect
        from studio import build
        self.assertIn("_motion_prompts", inspect.getsource(build.BuildMixin._start_build_step))


# 3 -- takes from one image ----------------------------------------------------------------------
class TakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        offline_data_dir(self.tmp.name)
        self.s = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)

    def tearDown(self):
        self.s.stop()
        self.tmp.cleanup()

    def approved(self, n=1):
        s = self.s
        pid = s.projects.create({"brief": FOX})["id"]
        s.explore(pid, {"models": IMAGE_MODELS[:n]})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        imgs = [c["id"] for c in s.projects.get(pid)["shots"][0]["images"]]
        for cid in imgs:
            s.approve(pid, cid)
        return pid, imgs

    def test_one_director_call_per_image_with_different_complete_takes(self):
        def answer(content):
            return {"prompts": [
                {"model_id": "ltxv_2b", "take": 0, "summary": "Walks past the camera",
                 "prompt": "A red fox walks steadily past the camera through the snow. Natural speed.",
                 "negative_prompt": "fast motion, low quality", "motion_intensity": "medium"},
                {"model_id": "ltxv_2b", "take": 1, "summary": "Turns and trots away",
                 "prompt": "The fox turns and trots away down the street as the camera follows. Natural speed.",
                 "negative_prompt": "camera shake, watermark", "motion_intensity": "high"}]}
        rec = Recorder({"video_prompts": answer})
        self.s._director_override = rec
        pid, imgs = self.approved(2)
        self.s.start_clips(pid, {"models": ["ltxv_2b"], "clips_per_image": 2})
        p = wait_until(lambda: (lambda q: q if not q["busy"] and not q["pending"] else None)(self.s.projects.get(pid)))
        calls = [a for a in rec.asked if a["action"] == "video_prompts"]
        self.assertEqual(len(calls), 2, "one director call for all takes of each image")
        self.assertIn("ltxv_2b: 2 takes", calls[0]["content"][-1]["text"])
        vids = p["shots"][0]["videos"]
        self.assertEqual(len(vids), 4)
        for img in imgs:
            mine = [v for v in vids if v["source_image_id"] == img]
            self.assertEqual([v["take"] for v in mine], [0, 1])
            self.assertEqual([v["motion_summary"] for v in mine], ["Walks past the camera", "Turns and trots away"])
            self.assertTrue(mine[1]["prompt"].startswith("The fox turns"), "a complete prompt of its own")
            self.assertNotIn("livelier", mine[1]["prompt"])
            self.assertEqual([v["negative_prompt"] for v in mine], ["low quality", "watermark"])
            self.assertEqual(len({v["seed"] for v in mine}), 2)

    def test_offline_round_makes_different_takes(self):
        pid, imgs = self.approved(1)
        self.s.start_clips(pid, {"models": ["ltxv_2b"], "clips_per_image": 2})
        p = wait_until(lambda: (lambda q: q if not q["busy"] and not q["pending"] else None)(self.s.projects.get(pid)))
        vids = p["shots"][0]["videos"]
        self.assertEqual([v["motion_summary"] for v in vids], ["Moves past the camera", "Turns and heads away"])
        self.assertNotEqual(vids[0]["prompt"], vids[1]["prompt"])
        self.assertFalse(vids[1]["prompt"].startswith(vids[0]["prompt"].rstrip(".")))


# 4 -- the check after each clip -----------------------------------------------------------------
@unittest.skipUnless(FFMPEG, "ffmpeg is not installed")
class CheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        d = Path(cls.dir.name)
        cls.clips = {k: make_clip(d / f"{k}.mp4", k) for k in ("still", "nearly_still", "moving", "moving_back", "fade")}

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def test_measure_a_still_and_a_moving_sample(self):
        still = motion.measure(self.clips["still"])
        nearly = motion.measure(self.clips["nearly_still"])
        moving = motion.measure(self.clips["moving"])
        self.assertEqual(still["frames"], 72)
        self.assertLess(still["movement"], 0.5)
        self.assertLess(nearly["movement"], motion.THRESHOLDS["still_below"], nearly)   # like the real ~1.5
        self.assertGreater(moving["movement"], 20, moving)
        self.assertTrue(motion.check(nearly, False)["barely_moves"])
        self.assertFalse(motion.check(moving, False)["barely_moves"])
        self.assertFalse(motion.check(nearly, True)["barely_moves"], "a still scene asked for isn't marked")
        self.assertTrue(motion.check(nearly, True)["still_wanted"])
        # The threshold is easy to change.
        self.assertFalse(motion.check(nearly, False, {"still_below": 0.0, "alike_below": 4})["barely_moves"])
        self.assertTrue(motion.check(moving, False, {"still_below": 100.0, "alike_below": 4})["barely_moves"])

    def test_compare_takes(self):
        a, b = motion.samples_of(self.clips["still"]), motion.samples_of(self.clips["nearly_still"])
        m1, m2 = motion.samples_of(self.clips["moving"]), motion.samples_of(self.clips["moving_back"])
        self.assertLess(motion.compare(a, b), motion.THRESHOLDS["alike_below"])
        self.assertGreater(motion.compare(m1, m2), motion.THRESHOLDS["alike_below"])

    def test_no_ffmpeg_no_label(self):
        with mock.patch.object(media, "which", return_value=None):
            self.assertIsNone(motion.measure(self.clips["moving"]))

    def studio(self, clips):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        s = Studio(tmp.name, backend=ClipBackend([self.clips[k] for k in clips]), start_worker=False)
        self.addCleanup(s.stop)
        return s

    def round(self, s, brief=FOX, per=2):
        pid = s.projects.create({"brief": brief})["id"]
        s.explore(pid, {"models": IMAGE_MODELS[:1]})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        img = s.projects.get(pid)["shots"][0]["images"][0]["id"]
        s.approve(pid, img)
        s.start_clips(pid, {"models": ["ltxv_2b"], "clips_per_image": per})
        wait_until(lambda: not s.projects.get(pid)["busy"] and not s.projects.get(pid)["pending"])
        while s.process_next():
            pass
        return pid, s.projects.get(pid)["shots"][0]["videos"]

    def test_two_nearly_still_takes_are_marked_and_nothing_is_redone(self):
        s = self.studio(["nearly_still", "still"])
        pid, vids = self.round(s)
        self.assertEqual(len(vids), 2, "it is a label, never an automatic retry")
        for v in vids:
            mc = v["motion_check"]
            self.assertTrue(mc["barely_moves"], mc)
            self.assertLess(mc["movement"], 4)
        self.assertEqual(vids[0]["motion_check"]["alike"], [vids[1]["id"]])
        self.assertEqual(vids[1]["motion_check"]["alike"], [vids[0]["id"]])
        self.assertEqual(s.queue()["items"], [])

    def test_moving_takes_are_not_marked(self):
        s = self.studio(["moving", "moving_back"])
        pid, vids = self.round(s)
        for v in vids:
            self.assertFalse(v["motion_check"]["barely_moves"], v["motion_check"])
            self.assertEqual(v["motion_check"]["alike"], [])

    def test_a_still_scene_asked_for_is_left_out(self):
        s = self.studio(["still", "nearly_still"])
        pid, vids = self.round(s, {**FOX, "description": "A still scene: a fox asleep in the snow"})
        for v in vids:
            self.assertFalse(v["motion_check"]["barely_moves"])
            self.assertTrue(v["motion_check"]["still_wanted"])
            self.assertEqual(v["motion_check"]["alike"], [])

    def test_the_thresholds_come_from_the_settings(self):
        s = self.studio(["moving"])
        s.settings.update({"still_clip_below": 200})
        pid, vids = self.round(s, per=1)
        self.assertTrue(vids[0]["motion_check"]["barely_moves"])
        self.assertEqual(vids[0]["motion_check"]["still_below"], 200)

    def test_try_again_with_more_movement(self):
        s = self.studio(["nearly_still", "moving"])
        pid, vids = self.round(s, per=1)
        c = vids[0]
        self.assertTrue(c["motion_check"]["barely_moves"])
        s.request_changes(pid, c["id"], "", more_movement=True)
        p = wait_until(lambda: (lambda q: q if not q["busy"] and not q["pending"] else None)(s.projects.get(pid)))
        new = p["shots"][0]["videos"][-1]
        self.assertEqual((new["parent_id"], new["more_movement"]), (c["id"], True))
        self.assertNotEqual(new["prompt"], c["prompt"], "the offline director uses its next movement")
        self.assertEqual(new["motion_summary"], "Turns and heads away")
        while s.process_next():
            pass
        new = s.projects.get(pid)["shots"][0]["videos"][-1]
        self.assertFalse(new["motion_check"]["barely_moves"])
        # A director that rewrites prompts gets the plain instruction, and its negative is cleaned.
        rec = Recorder({"refine": {"prompt": "The fox walks on through the snow.", "negative_prompt": OLD_NEGATIVE,
                                   "note": "More movement."}})
        s._director_override = rec
        s.request_changes(pid, c["id"], "", more_movement=True)
        p = wait_until(lambda: (lambda q: q if not q["busy"] and not q["pending"] else None)(s.projects.get(pid)))
        self.assertIn(MORE_MOVEMENT, rec.asked[-1]["content"][-1]["text"])
        new = p["shots"][0]["videos"][-1]
        self.assertEqual(new["negative_prompt"], "blurry, low quality, watermark, motion smear")
        with self.assertRaises(ProjectError):
            s.request_changes(pid, p["shots"][0]["images"][0]["id"], "", more_movement=True)


# 5 -- the review sees frames in order -----------------------------------------------------------
@unittest.skipUnless(FFMPEG, "ffmpeg is not installed")
class ReviewFramesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        offline_data_dir(self.tmp.name)
        fade = make_clip(Path(self.tmp.name) / "fade.mp4", "fade")
        self.s = Studio(self.tmp.name, backend=ClipBackend([fade]), start_worker=False)
        self.s.settings.update({"auto_review": False})

    def tearDown(self):
        self.s.stop()
        self.tmp.cleanup()

    @staticmethod
    def brightness(jpeg: bytes) -> int:
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", "scale=1:1,format=gray", "-f", "rawvideo",
                            "-"], input=jpeg, capture_output=True, timeout=30)
        return r.stdout[0]

    def test_frames_in_order(self):
        s = self.s
        pid = s.projects.create({"brief": FOX})["id"]
        s.explore(pid, {"models": IMAGE_MODELS[:1]})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        s.approve(pid, s.projects.get(pid)["shots"][0]["images"][0]["id"])
        s.start_clips(pid, {"models": ["ltxv_2b"], "clips_per_image": 2})
        wait_until(lambda: not s.projects.get(pid)["busy"] and not s.projects.get(pid)["pending"])
        while s.process_next():
            pass
        rec = Recorder({"review": lambda content: {"reviews": [], "pick_id": "", "summary": "ok"}})
        s._director_override = rec
        p = s.projects.get(pid)
        s.review(pid, p["shots"][0]["id"], "video")
        wait_until(lambda: not s.projects.get(pid)["busy"])
        content = next(a for a in rec.asked if a["action"] == "review")["content"]
        vids = p["shots"][0]["videos"]
        for v in vids:
            labels = [b["text"] for b in content if b["type"] == "text" and b["text"].startswith(f"Candidate {v['id']}, frame")]
            self.assertEqual(len(labels), s.REVIEW_FRAMES)
            self.assertEqual([lab.split(",")[1].split(" (")[0].strip() for lab in labels],
                             [f"frame {i} of 4" for i in range(1, 5)])
            times = [float(lab.split("at ")[1].split(" s")[0]) for lab in labels]
            self.assertEqual(times, sorted(times))
            self.assertGreater(times[-1] - times[0], 2.0, "from near the start to near the end")
            # The pictures really are in order: this sample brightens from black to white.
            idx = [i for i, b in enumerate(content) if b["type"] == "text" and b["text"] in labels]
            light = [self.brightness(__import__("base64").b64decode(content[i + 1]["source"]["data"])) for i in idx]
            self.assertEqual(light, sorted(light), light)
            self.assertGreater(light[-1] - light[0], 100)
        head = [b["text"] for b in content if b["type"] == "text" and b["text"].startswith("Candidate")
                and "frames in order" in b["text"]]
        self.assertEqual(len(head), 2)
        self.assertIn("measured movement", head[0])
        self.assertIn("frames in order from start to end", content[-1]["text"])


# 6 -- the only installed video model ------------------------------------------------------------
class OnlyModelTests(unittest.TestCase):
    def test_named_with_where_to_add_another(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        s = Studio(tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        self.addCleanup(s.stop)
        reg = s.registry
        have = {}
        for mid in ("juggernaut_xl", "ltxv_2b"):
            for f in reg.get(mid)["files"]:
                have.setdefault(f["folder"], set()).add(f["name"])
        with mock.patch.object(Studio, "installed", lambda self, refresh=False: have):
            m = s.models()
            only = m["install"]["only_video_model"]
            self.assertEqual((only["id"], only["short_name"]), ("ltxv_2b", "LTX-Video 2B"))
            self.assertIn("scripts/download_models.py --models wan22_ti2v_5b", only["add_hint"])
            self.assertIn("Nothing downloads by itself", only["add_hint"])
            for f in reg.get("svd_xt")["files"]:
                have.setdefault(f["folder"], set()).add(f["name"])
            self.assertIsNone(s.models()["install"]["only_video_model"], "two installed: nothing to say")
        self.assertIsNone(s.models()["install"]["only_video_model"], "unknown (demo mode): nothing to say")


# 7 -- real_test.py --sweep ----------------------------------------------------------------------
class SweepTests(unittest.TestCase):
    def test_parse(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("real_test", Path(__file__).resolve().parents[1] / "scripts" / "real_test.py")
        rt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rt)
        self.assertEqual(rt.parse_sweep("1.0:0, 1.0:35,0.15"),
                         [{"strength": 1.0, "img_compression": 0}, {"strength": 1.0, "img_compression": 35},
                          {"strength": 0.15, "img_compression": 0}])
        for bad in ("2:0", "1.0:200", "x", ""):
            with self.assertRaises(ValueError, msg=bad):
                rt.parse_sweep(bad)


if __name__ == "__main__":
    unittest.main()
