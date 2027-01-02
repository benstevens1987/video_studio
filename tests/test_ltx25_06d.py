"""Task 06d: LTX 2.5 (22B distilled) as the second, stronger video model.

Covered: the workflow against ComfyUI's own template (tests/fixtures/video_ltx2_5_i2v.json, the
template ComfyUI 0.42.5 ships) and the node inputs of ComfyUI 0.42.5; the 8n+1 frame rule and the
5-second limit; quick before heavy (LTX-Video 2B makes the example clips, LTX 2.5 only when chosen, with
the time shown first); the preview quality and its own time; the free-memory check and its plain message;
jobs of over an hour (progress across phases, a long decode without progress, time left, cancel, the
time limit, ComfyUI not answering for a while); the licence; the director's prompt guide; and the
int8-convrot files being found. Nothing here runs a real model.
"""
import copy
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from studio import comfy as C
from studio import local_comfy, tiers, workflows
from studio.comfy import ComfyClient, ComfyError, MockComfy, Phases, _WsProgress
from studio.director import LTX25_GUIDE, OfflineDirector, PromptDirector
from studio.models import ModelRegistry
from studio.pipeline import Studio, remaining_seconds
from tests.test_clip_rounds import IMAGE_MODELS, offline_data_dir, wait_until
from tests.test_motion_06a import FOX, Recorder

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "video_ltx2_5_i2v.json").read_text())
LTX25 = "ltx25_22b"
# The files ComfyUI lists on Ben's Mac.
BEN_FILES = {
    "diffusion_models": {"ltx-2.5-22b-distilled-transformer-comfy-int8-convrot.safetensors"},
    "text_encoders": {"gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot.safetensors", "t5xxl_fp16.safetensors"},
    "vae": {"ltx-2.5-video-vae-bf16.safetensors", "ltx-2.5-audio-vae-bf16.safetensors"},
    "latent_upscale_models": {"ltx-2.5-latent-spatial-upscaler-x2-bf16-1.0.safetensors"},
    "checkpoints": {"ltxv-2b-0.9.8-distilled.safetensors", "ltx-video-2b-v0.9.5.safetensors",
                    "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors", "RealVisXL_V5.0_fp16.safetensors"},
}
# Inputs of each node in ComfyUI 0.42.5 (comfy_extras/nodes_lt.py, nodes_lt_audio.py, nodes_lt_upsampler.py,
# nodes_hunyuan.py, nodes_custom_sampler.py, nodes_video.py and nodes.py): required, then optional.
COMFY_0425 = {
    "UNETLoader": ({"unet_name", "weight_dtype"}, set()),
    "CLIPLoader": ({"clip_name", "type"}, {"device"}),
    "VAELoader": ({"vae_name"}, set()),
    "LoadImage": ({"image"}, set()),
    "ImageScale": ({"image", "upscale_method", "width", "height", "crop"}, set()),
    "LTXVPreprocess": ({"image", "img_compression"}, set()),
    "CLIPTextEncode": ({"text", "clip"}, set()),
    "LTXVConditioning": ({"positive", "negative", "frame_rate"}, set()),
    "EmptyLTXVLatentVideo": ({"width", "height", "length", "batch_size"}, set()),
    "LTXVImgToVideoInplace": ({"vae", "image", "latent", "strength"}, {"bypass"}),
    "LTXVEmptyLatentAudio": ({"frames_number", "frame_rate", "batch_size", "audio_vae"}, set()),
    "LTXVConcatAVLatent": ({"video_latent", "audio_latent"}, set()),
    "LTXVSeparateAVLatent": ({"av_latent"}, set()),
    "LTXVDualCFGGuider": ({"model", "positive", "negative", "video_cfg", "audio_cfg"}, set()),
    "RandomNoise": ({"noise_seed"}, set()),
    "KSamplerSelect": ({"sampler_name"}, set()),
    "ManualSigmas": ({"sigmas"}, set()),
    "SamplerCustomAdvanced": ({"noise", "guider", "sampler", "sigmas", "latent_image"}, set()),
    "LatentUpscaleModelLoader": ({"model_name"}, set()),
    "LTXVLatentUpsampler": ({"samples", "upscale_model", "vae"}, set()),
    "VAEDecodeTiled": ({"samples", "vae", "tile_size", "overlap", "temporal_size", "temporal_overlap"}, set()),
    "CreateVideo": ({"images", "fps"}, {"audio", "bit_depth", "colorspace"}),
    "SaveVideo": ({"video", "filename_prefix", "format"}, {"codec"}),
}
# Template nodes the studio leaves out on purpose, and why.
LEFT_OUT = {
    "TextGenerateLTX2Prompt": "the prompt enhancer (the director writes the prompt)",
    "ComfySwitchNode": "switches between the enhanced and the plain prompt",
    "PreviewAny": "shows the enhanced prompt in the UI",
    "PrimitiveBoolean": "UI switches (enhance, text-to-video)",
    "PrimitiveInt": "UI values (width, height, duration, frame rate), written into the nodes instead",
    "PrimitiveStringMultiline": "the prompt box",
    "ComfyMathExpression": "UI arithmetic (half size, length = seconds x fps + 1), done in Python",
    "ResizeImageMaskNode": "replaced by ImageScale to the clip's size",
    "LTXVAudioVAEDecode": "the sound is left out for now",
}
SUBSTITUTE = {"ResizeImageMaskNode": "ImageScale"}


def types(graph):
    return [n["class_type"] for n in graph.values()]


def of(graph, cls):
    return [(nid, n) for nid, n in graph.items() if n["class_type"] == cls]


def sigmas(text):
    return [round(float(x), 4) for x in re.findall(r"[-+]?\d*\.?\d+", str(text))]


def template_node(cls, match=None):
    """The template's node of type ``cls`` whose widget values match ``{index: value}``."""
    for n in FIXTURE["nodes"]:
        if n["type"] == cls and all(n["widgets_values"][i] == v for i, v in (match or {}).items()):
            return n
    raise AssertionError(f"{cls} not in the template")


def build(quality="full", seconds=3.0, aspect="16:9", model=None):
    m = model or ModelRegistry().get(LTX25)
    return workflows.build_video(m, "A fox walks", "", 7, aspect, "start.png", seconds, None, quality=quality)


# 1 -- the workflow against ComfyUI's template ----------------------------------------------------------
class TemplateTests(unittest.TestCase):
    def setUp(self):
        self.g = build()
        self.edges = set()
        for n in self.g.values():
            for name, v in n["inputs"].items():
                if isinstance(v, list):
                    self.edges.add((n["class_type"], name, self.g[v[0]]["class_type"]))

    def test_same_nodes_as_the_template_except_what_is_left_out_on_purpose(self):
        tpl = {n["type"] for n in FIXTURE["nodes"]}
        kept = {SUBSTITUTE.get(t, t) for t in tpl if t not in LEFT_OUT or t in SUBSTITUTE}
        ours = set(types(self.g)) - {"LoadImage", "SaveVideo"}   # outside the subgraph in the template
        self.assertEqual(ours, kept)
        self.assertEqual({n["type"] for n in FIXTURE["outer_nodes"]} - {"ResolutionSelector"}, {"LoadImage", "SaveVideo"})
        self.assertEqual(len(of(self.g, "SamplerCustomAdvanced")), 2, "two stages")
        self.assertEqual(len(of(self.g, "CLIPLoader")), 1, "no Gemma 4 E2B loader: no prompt enhancer")

    def test_same_wiring_as_the_template(self):
        nodes = {n["id"]: n for n in FIXTURE["nodes"]}
        missing = []
        for n in FIXTURE["nodes"]:
            if n["type"] in LEFT_OUT and n["type"] not in SUBSTITUTE:
                continue
            for name, src in n["inputs"].items():
                if src["from"] == "subgraph input" or nodes[src["from"]]["type"] in LEFT_OUT \
                        and nodes[src["from"]]["type"] not in SUBSTITUTE:
                    continue                       # a UI value: a plain input in the studio's graph
                edge = (SUBSTITUTE.get(n["type"], n["type"]), name, SUBSTITUTE.get(src["type"], src["type"]))
                if edge not in self.edges:
                    missing.append(edge)
        self.assertEqual(missing, [])

    def test_same_values_as_the_template(self):
        g = self.g
        (_, unet), = of(g, "UNETLoader")
        self.assertEqual(unet["inputs"]["unet_name"], template_node("UNETLoader")["widgets_values"][0])
        (_, clip), = of(g, "CLIPLoader")
        self.assertEqual([clip["inputs"][k] for k in ("clip_name", "type")],
                         template_node("CLIPLoader", {0: "gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot.safetensors"})["widgets_values"][:2])
        self.assertEqual(sorted(n["inputs"]["vae_name"] for _, n in of(g, "VAELoader")),
                         sorted(n["widgets_values"][0] for n in FIXTURE["nodes"] if n["type"] == "VAELoader"))
        (_, up), = of(g, "LatentUpscaleModelLoader")
        self.assertEqual(up["inputs"]["model_name"], template_node("LatentUpscaleModelLoader")["widgets_values"][0])
        self.assertEqual({n["inputs"]["sampler_name"] for _, n in of(g, "KSamplerSelect")}, {"euler_ancestral"})
        ours = [sigmas(n["inputs"]["sigmas"]) for _, n in of(g, "ManualSigmas")]
        theirs = [sigmas(n["widgets_values"][0]) for n in FIXTURE["nodes"] if n["type"] == "ManualSigmas"]
        self.assertEqual(sorted(ours), sorted(theirs))
        self.assertEqual(ours[0], [1.0, 0.9938, 0.9875, 0.9812, 0.975, 0.9094, 0.725, 0.4219, 0.0])
        self.assertEqual(ours[1], [0.85, 0.725, 0.4219, 0.0])
        for _, n in of(g, "LTXVDualCFGGuider"):
            self.assertEqual((n["inputs"]["video_cfg"], n["inputs"]["audio_cfg"]), (1.0, 1.0))
        self.assertEqual([n["widgets_values"] for n in FIXTURE["nodes"] if n["type"] == "LTXVDualCFGGuider"], [[1, 1], [1, 1]])
        i2v = [n["inputs"]["strength"] for _, n in of(g, "LTXVImgToVideoInplace")]
        self.assertEqual(i2v, [0.7, 1.0])
        self.assertEqual(sorted(n["widgets_values"][0] for n in FIXTURE["nodes"] if n["type"] == "LTXVImgToVideoInplace"), [0.7, 1])
        (_, cond), = of(g, "LTXVConditioning")
        self.assertEqual(cond["inputs"]["frame_rate"], 24.0)
        self.assertEqual(template_node("PrimitiveInt", {0: 24})["title"], "Frame Rate")
        (_, noise2), = [x for x in of(g, "RandomNoise") if x[1]["inputs"]["noise_seed"] != 7]
        self.assertEqual(noise2["inputs"]["noise_seed"], template_node("RandomNoise", {1: "fixed"})["widgets_values"][0])

    def test_what_differs_from_the_template_is_what_worked_on_the_mac(self):
        (_, pre), = of(self.g, "LTXVPreprocess")
        self.assertEqual(pre["inputs"]["img_compression"], 35)
        self.assertEqual(template_node("LTXVPreprocess")["widgets_values"], [18])
        # Both stages start from the same preprocessed picture.
        (pre_id, _), = of(self.g, "LTXVPreprocess")
        self.assertEqual([n["inputs"]["image"] for _, n in of(self.g, "LTXVImgToVideoInplace")], [[pre_id, 0]] * 2)
        (_, dec), = of(self.g, "VAEDecodeTiled")
        self.assertEqual((dec["inputs"]["tile_size"], dec["inputs"]["overlap"]), (192, 48))
        self.assertEqual(template_node("VAEDecodeTiled")["widgets_values"], [512, 64, 64, 16])
        (_, empty), = of(self.g, "EmptyLTXVLatentVideo")
        self.assertEqual((empty["inputs"]["width"], empty["inputs"]["height"]), (512, 288), "half size first")
        (_, scale), = of(self.g, "ImageScale")
        self.assertEqual((scale["inputs"]["width"], scale["inputs"]["height"]), (1024, 576))

    def test_the_sound_is_left_out(self):
        self.assertNotIn("LTXVAudioVAEDecode", types(self.g))
        (_, video), = of(self.g, "CreateVideo")
        self.assertNotIn("audio", video["inputs"])
        self.assertFalse(ModelRegistry().get(LTX25)["audio"])

    def test_every_node_fits_comfyui_0_42_5(self):
        for quality in ("full", "preview"):
            for aspect in workflows.VIDEO_SIZES["ltx25"]:
                g = build(quality, aspect=aspect)
                for nid, n in g.items():
                    req, opt = COMFY_0425[n["class_type"]]
                    have = set(n["inputs"])
                    self.assertTrue(req <= have, (n["class_type"], req - have))
                    self.assertTrue(have <= req | opt, (n["class_type"], have - req - opt))
                    for v in n["inputs"].values():
                        if isinstance(v, list):
                            self.assertIn(v[0], g, "links point at nodes in the graph")
                            self.assertLess(int(v[0]), int(nid), "nodes come after what they use")
                for _, n in of(g, "EmptyLTXVLatentVideo"):
                    self.assertEqual((n["inputs"]["width"] % 32, n["inputs"]["height"] % 32), (0, 0), aspect)
                first = next(iter(workflows.LTX25_PHASES[quality]))
                later = {n["class_type"] for n in g.values() if n.get("_meta", {}).get("phase") not in (None, first)}
                self.assertEqual(later, {"SamplerCustomAdvanced", "LTXVSeparateAVLatent", "VAEDecodeTiled",
                                         "CreateVideo", "SaveVideo"} | ({"LTXVLatentUpsampler"} if quality == "full" else set()),
                                 "only the nodes doing the work carry the later phases")

    def test_preview_stops_after_the_first_stage(self):
        g = build("preview")
        self.assertEqual(len(of(g, "SamplerCustomAdvanced")), 1)
        for cls in ("LTXVLatentUpsampler", "LatentUpscaleModelLoader"):
            self.assertEqual(of(g, cls), [])
        (sep_id, _), = of(g, "LTXVSeparateAVLatent")
        (_, dec), = of(g, "VAEDecodeTiled")
        self.assertEqual(dec["inputs"]["samples"], [sep_id, 0])
        m = ModelRegistry().get(LTX25)
        self.assertEqual(workflows.describe_video(m, "16:9", 3.0, "preview")["width"], 512)
        self.assertEqual(workflows.describe_video(m, "16:9", 3.0, "full")["width"], 1024)
        self.assertEqual(m["example_quality"], "preview")

    def test_other_models_are_unchanged(self):
        reg = ModelRegistry()
        g = workflows.build_video(reg.get("ltxv_2b"), "A fox walks", "", 1, "16:9", "s.png", 3.0, quality="preview")
        self.assertIn("LTXVImgToVideo", types(g))
        self.assertFalse(any("_meta" in n for n in g.values()))


# 2 -- frames ---------------------------------------------------------------------------------------------
class FrameTests(unittest.TestCase):
    def test_8n_plus_1_and_at_most_5_seconds(self):
        m = ModelRegistry().get(LTX25)
        self.assertEqual(m["max_seconds"], 5.0)
        for seconds in (0.5, 1, 2, 2.5, 3, 4, 4.5, 5, 6, 10):
            n = workflows.model_frames(m, seconds)
            self.assertEqual((n - 1) % 8, 0, seconds)
            self.assertLessEqual(n, 121, seconds)
        self.assertEqual(workflows.model_frames(m, 3), 73, "the start-to-finish test clip")
        self.assertEqual(workflows.model_frames(m, 5), 121)
        self.assertEqual(workflows.model_frames(m, 6), 121, "6 s ran out of memory: capped at 5")
        self.assertEqual(workflows.clip_seconds_for(m, 10), 5.0)
        self.assertEqual(workflows.frame_count(3, 24, 8), 73)

    def test_every_length_in_the_graph_agrees(self):
        for seconds in (3, 5, 8):
            g = build(seconds=seconds)
            (_, empty), = of(g, "EmptyLTXVLatentVideo")
            (_, audio), = of(g, "LTXVEmptyLatentAudio")
            (_, dec), = of(g, "VAEDecodeTiled")
            n = empty["inputs"]["length"]
            self.assertEqual(audio["inputs"]["frames_number"], n)
            latent = (n - 1) // 8 + 1
            self.assertGreaterEqual(dec["inputs"]["temporal_size"] // 8, latent, "the whole clip in one time piece")
            self.assertEqual(dec["inputs"]["temporal_size"] % 4, 0)


# helpers for the pipeline tests ------------------------------------------------------------------------
class HeavyBackend(MockComfy):
    """Demo backend that reports memory and records what the studio asks of it."""

    def __init__(self, free_gb=50.0, after_free_gb=None, total_gb=64.0, files=None, fail=None):
        super().__init__(delay=0.0)
        self.free_gb, self.after_free_gb, self.total_gb = free_gb, after_free_gb, total_gb
        self.calls, self.graphs, self.files, self.fail = [], [], files, fail

    def installed_files(self, folders):
        if self.files is None:
            return None
        return {**{f: set(self.files.get(f, ())) for f in folders}, "_nodes": set()}

    def memory(self):
        self.calls.append("memory")
        if self.free_gb is None:
            return None
        return {"free_gb": self.free_gb, "total_gb": self.total_gb, "device": "mps"}

    def free(self):
        self.calls.append("free")
        if self.after_free_gb is not None:
            self.free_gb = self.after_free_gb
        return True

    def run(self, graph, on_progress=None, cancelled=None):
        self.calls.append("run")
        self.graphs.append(graph)
        if self.fail and any(n["class_type"] == "SamplerCustomAdvanced" for n in graph.values()):
            raise ComfyError(self.fail)
        return super().run(graph, on_progress, cancelled)


class StudioBase(unittest.TestCase):
    def studio(self, backend=None, **settings):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        s = Studio(tmp.name, backend=backend or HeavyBackend(), start_worker=False)
        s.settings.update({"auto_review": False, **settings})
        s.memory_wait_seconds = 0.2
        self.addCleanup(s.stop)
        return s

    def approved(self, s, brief=FOX, images=1):
        pid = s.projects.create({"brief": brief})["id"]
        s.explore(pid, {"models": IMAGE_MODELS[:images]})
        self.settle(s, pid)
        for c in s.projects.get(pid)["shots"][0]["images"]:
            s.approve(pid, c["id"])
        return pid

    @staticmethod
    def settle(s, pid):
        wait_until(lambda: not s.projects.get(pid)["busy"] and not s.projects.get(pid)["pending"])
        while s.process_next():
            pass
        return s.projects.get(pid)


# 3 -- quick before heavy ---------------------------------------------------------------------------------
class QuickBeforeHeavyTests(StudioBase):
    def test_the_shared_rule(self):
        reg = ModelRegistry()
        self.assertEqual(tiers.tier(reg.get(LTX25)), tiers.HEAVY)
        self.assertEqual(tiers.tier(reg.get("ltxv_2b_distilled")), tiers.QUICK)
        self.assertEqual(tiers.tier(reg.get("juggernaut_xl")), tiers.QUICK, "the same rule serves images")
        ms = [reg.get(i) for i in (LTX25, "ltxv_2b", "wan21_i2v_14b", "svd_xt")]
        self.assertEqual([m["id"] for m in tiers.quick_first(ms)], ["ltxv_2b", "svd_xt", LTX25, "wan21_i2v_14b"])
        self.assertEqual([m["id"] for m in tiers.automatic(ms)], ["ltxv_2b", "svd_xt"])
        self.assertFalse(reg.get(LTX25)["default"])

    def test_example_clips_never_use_it_by_themselves(self):
        s = self.studio(HeavyBackend(files=BEN_FILES))
        self.assertEqual(s.models(refresh=True)["install"]["installed"].count(LTX25), 1, "it is installed")
        self.assertNotIn(LTX25, s._default_models("video"))
        s.settings.update({"default_video_models": [LTX25, "ltxv_2b_distilled"]})
        self.assertEqual(s._default_models("video"), ["ltxv_2b_distilled"], "not even when put in the defaults")
        pid = self.approved(s)
        s.projects.mutate(pid, lambda p: p.setdefault("options", {}).update(video_models=[LTX25]))
        plan = s.clip_plan(pid)
        self.assertEqual({m["id"] for m in plan["models"]}, {"ltxv_2b_distilled"})
        self.assertFalse(plan["heavy"])
        s.start_clips(pid)
        p = self.settle(s, pid)
        self.assertEqual({v["model_id"] for v in p["shots"][0]["videos"]}, {"ltxv_2b_distilled"})
        self.assertNotIn("memory", s.backend.calls, "nothing heavy ran")

    def test_chosen_after_the_quick_clips_with_the_time_first(self):
        s = self.studio()
        pid = self.approved(s)
        s.start_clips(pid, {"models": ["ltxv_2b_distilled"]})
        p = self.settle(s, pid)
        img = p["shots"][0]["images"][0]["id"]
        plan = s.clip_plan(pid, {"models": [LTX25], "image_ids": [img]})
        self.assertEqual((plan["image_ids"], plan["skipped_image_ids"]), ([img], []),
                         "an image with LTX-Video 2B clips still gets its first LTX 2.5 clip")
        self.assertEqual((plan["heavy"], plan["quality"], plan["clip_count"]), (True, "preview", 1))
        row = plan["models"][0]
        self.assertEqual((row["tier"], row["quality"], row["timed"]), ("heavy", "preview", False))
        self.assertEqual(row["eta_seconds"], 720)
        self.assertEqual(row["range_seconds"], [360, 1500])
        self.assertIn("$10 million", row["license"])
        full = s.clip_plan(pid, {"models": [LTX25], "image_ids": [img], "quality": "full"})
        self.assertEqual(full["estimate_seconds"], 2400)
        s.start_clips(pid, {"models": [LTX25], "image_ids": [img]})
        p = self.settle(s, pid)
        strong = [v for v in p["shots"][0]["videos"] if v["model_id"] == LTX25]
        self.assertEqual(len(strong), 1)
        self.assertEqual((strong[0]["quality"], strong[0]["status"]), ("preview", "done"))
        (_, empty), = of(s.backend.graphs[-1], "EmptyLTXVLatentVideo")
        self.assertEqual(empty["inputs"]["width"], 512)
        self.assertEqual(of(s.backend.graphs[-1], "LTXVLatentUpsampler"), [], "the preview stops after stage 1")
        self.assertFalse(strong[0]["sound"])
        # Asked again for the same image: it already has one, so nothing new starts.
        self.assertEqual(s.clip_plan(pid, {"models": [LTX25]})["image_ids"], [])
        # "Make it full quality": the same take with both stages.
        p = s.regenerate(pid, strong[0]["id"], {"quality": "full", "seed": "same"})
        self.assertEqual(s.queue()["items"][0]["quality"], "full")
        p = self.settle(s, pid)
        full_clip = p["shots"][0]["videos"][-1]
        self.assertEqual((full_clip["quality"], full_clip["quality_of"], full_clip["seed"]),
                         ("full", strong[0]["id"], strong[0]["seed"]))
        self.assertEqual(full_clip["prompt"], strong[0]["prompt"])
        g = s.backend.graphs[-1]
        self.assertEqual(len(of(g, "SamplerCustomAdvanced")), 2)

    def test_the_theme_keeps_the_quick_model_first(self):
        s = self.studio()
        pid = self.approved(s)
        s.start_clips(pid, {"models": [LTX25]})
        p = self.settle(s, pid)
        s.approve(pid, p["shots"][0]["videos"][0]["id"])
        ids = [m["id"] for m in s.theme_models(s.projects.get(pid))["video"]]
        self.assertEqual(ids[-1], LTX25, "approved or not, the heavy one is the theme's model only if picked")

    def test_times_per_quality_and_measured_times(self):
        s = self.studio()
        self.assertEqual((s.eta_seconds(LTX25, "preview"), s.eta_seconds(LTX25, "full")), (720, 2400))
        self.assertEqual(s.eta_seconds(LTX25), 2400, "full is the default quality")
        s.settings.update({"clip_seconds": 5})
        self.assertEqual(s.eta_seconds(LTX25, "full"), 4000, "scaled to a 5 s clip")
        s.settings.update({"clip_seconds": 8})
        self.assertEqual(s.eta_seconds(LTX25, "full"), 4000, "never more than 5 s")
        s.settings.update({"clip_seconds": 3})
        s.settings.record_time(Studio.stats_key(ModelRegistry().get(LTX25), LTX25, "preview"), 900)
        self.assertEqual(s.eta_seconds(LTX25, "preview"), 900)
        self.assertEqual(s.eta_seconds(LTX25, "full"), 2400, "each quality is timed on its own")
        info = s.quality_info(ModelRegistry().get(LTX25))
        self.assertEqual((info["preview"]["timed"], info["preview"]["range_seconds"]), (True, None))
        self.assertFalse(info["full"]["timed"])

    def test_the_demo_shows_the_choice_and_the_time(self):
        s = self.studio(MockComfy(delay=0.0))
        strong = s.models()["install"]["stronger_video_model"]
        self.assertEqual((strong["id"], strong["short_name"], strong["example_quality"]), (LTX25, "LTX 2.5", "preview"))
        self.assertEqual(set(strong["qualities"]), {"preview", "full"})
        self.assertEqual(strong["qualities"]["full"]["range_seconds"], [1200, 3600])
        self.assertIn("left out", strong["sound"])
        s.settings.update({"clip_seconds": 6})
        self.assertIn("at most 5 seconds", s.models()["install"]["stronger_video_model"]["clip_seconds_note"])

    def test_a_6_second_setting_makes_a_5_second_clip(self):
        s = self.studio(clip_seconds=6)
        pid = self.approved(s)
        s.start_clips(pid, {"models": [LTX25], "quality": "full"})
        p = self.settle(s, pid)
        v = p["shots"][0]["videos"][0]
        self.assertEqual((v["duration"], v["status"]), (5.04, "done"))
        (_, empty), = of(s.backend.graphs[-1], "EmptyLTXVLatentVideo")
        self.assertEqual(empty["inputs"]["length"], 121)


# 4 -- memory -------------------------------------------------------------------------------------------
class MemoryTests(StudioBase):
    def clip(self, backend, **settings):
        s = self.studio(backend, **settings)
        pid = self.approved(s)
        backend.calls.clear()
        s.start_clips(pid, {"models": [LTX25]})
        return s, pid, self.settle(s, pid)["shots"][0]["videos"][0]

    def test_too_little_memory_gives_a_plain_message_and_nothing_runs(self):
        s, pid, v = self.clip(HeavyBackend(free_gb=12.4, after_free_gb=13.0))
        self.assertEqual(v["status"], "failed")
        self.assertIn("Not enough free memory for LTX 2.5: ComfyUI reports 13 GB free of 64 GB", v["error"])
        self.assertIn("needs about 32 GB", v["error"])
        self.assertIn("never restarts it", v["error"])
        self.assertEqual(s.backend.calls[:2], ["memory", "free"], "it checks, then asks ComfyUI to free memory")
        self.assertNotIn("run", s.backend.calls)

    def test_enough_once_comfyui_has_freed_it(self):
        s, pid, v = self.clip(HeavyBackend(free_gb=10, after_free_gb=44))
        self.assertEqual(v["status"], "done")
        self.assertEqual(v["memory_free_gb"], 44)
        calls = s.backend.calls
        self.assertLess(calls.index("free"), calls.index("run"))
        self.assertEqual(calls[-1], "free", "and again afterwards: ComfyUI doesn't free this model well")

    def test_unknown_memory_just_starts(self):
        s, pid, v = self.clip(HeavyBackend(free_gb=None))
        self.assertEqual(v["status"], "done")

    def test_the_need_can_be_changed_without_code(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        Path(tmp.name, "models.json").write_text(json.dumps([{"id": LTX25, "min_free_gb": 10}]))
        self.assertEqual(ModelRegistry(tmp.name).get(LTX25)["min_free_gb"], 10)

    def test_running_out_of_memory_in_comfyui_is_said_plainly(self):
        s, pid, v = self.clip(HeavyBackend(fail="ComfyUI error: MPS backend out of memory (MPS allocated: 60 GB)"))
        self.assertEqual(v["status"], "failed")
        self.assertIn("ran out of memory while making this 3-second LTX 2.5 clip", v["error"])
        self.assertIn("preview", v["error"])
        self.assertEqual(s.backend.calls[-1], "free")

    def test_comfy_client_reads_the_mac_memory(self):
        stats = {"system": {"ram_total": 68_719_476_736, "ram_free": 20e9},
                 "devices": [{"name": "mps", "type": "mps", "vram_total": 68_719_476_736, "vram_free": 41.2e9}]}
        self.assertEqual(C.memory_from_stats(stats), {"free_gb": 41.2, "total_gb": 68.7, "device": "mps"})
        cpu = {"system": {"ram_total": 32e9, "ram_free": 8e9}, "devices": [{"type": "cpu", "vram_total": 0}]}
        self.assertEqual(C.memory_from_stats(cpu)["free_gb"], 8.0)
        self.assertIsNone(C.memory_from_stats({}))
        client = ComfyClient("http://127.0.0.1:1")
        with mock.patch.object(client, "_req", return_value=stats):
            self.assertEqual(client.memory()["free_gb"], 41.2)
        with mock.patch.object(client, "_req", side_effect=ComfyError("down")):
            self.assertIsNone(client.memory())
            self.assertFalse(client.free())


# 5 -- jobs of over an hour -------------------------------------------------------------------------------
class FakeClock:
    """time.time / time.sleep for ComfyClient.run: each sleep moves the clock on."""

    def __init__(self, step=30.0):
        self.now, self.step = 1_000_000.0, step

    def time(self):
        return self.now

    def sleep(self, _):
        self.now += self.step


class FakeComfyApi:
    """Answers ComfyClient._req like ComfyUI would for one long job. ``finish_at``: seconds after the
    start when the history says done; ``down``: (from, to) seconds when it doesn't answer at all;
    ``restarted``: ComfyUI came back from the gap without the job (in neither its queue nor its history);
    ``history_lag``: seconds after finishing during which the job is in neither (it just left the queue)."""

    def __init__(self, clock, finish_at=None, down=None, restarted=False, history_lag=0.0):
        self.clock, self.finish_at, self.down = clock, finish_at, down
        self.restarted, self.history_lag = restarted, history_lag
        self.start = clock.now
        self.seen = []

    def __call__(self, method, path, body=None, headers=None, timeout=30):
        self.seen.append((method, path))
        t = self.clock.now - self.start
        if path == "/prompt":
            return {"prompt_id": "job1"}
        down = self.down and self.down[0] <= t < self.down[1]
        lost = self.restarted and self.down and t >= self.down[1]
        if path == "/queue" and method == "GET":
            if down:
                raise ComfyError("Can't reach ComfyUI at http://127.0.0.1:8188 (timed out). Is it running?")
            if lost or (self.finish_at is not None and t >= self.finish_at):
                return {"queue_running": [], "queue_pending": []}
            return {"queue_running": [[0, "job1", {}, {}, []]], "queue_pending": []}
        if path.startswith("/history"):
            if down:
                raise ComfyError("Can't reach ComfyUI at http://127.0.0.1:8188 (timed out). Is it running?")
            if lost:
                return {}
            if self.finish_at is not None and t >= self.finish_at + self.history_lag:
                return {"job1": {"status": {"status_str": "success", "completed": True},
                                 "outputs": {"9": {"videos": [{"filename": "clip.mp4", "type": "output"}]}}}}
            return {}
        if path.startswith("/view"):
            return b"mp4"
        return {}


class LongJobTests(unittest.TestCase):
    def client(self, clock, **api):
        c = ComfyClient("http://127.0.0.1:1")
        fake = FakeComfyApi(clock, **api)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(c, "_req", side_effect=fake).start()
        mock.patch.object(C.time, "time", side_effect=clock.time).start()
        mock.patch.object(C.time, "sleep", side_effect=clock.sleep).start()
        return c, fake

    def test_a_job_of_80_minutes_finishes(self):
        clock = FakeClock()
        c, fake = self.client(clock, finish_at=80 * 60)
        seen = []
        out = c.run(build(), lambda f, st: seen.append((f, st)))
        self.assertEqual(out, [(b"mp4", "clip.mp4")])
        self.assertGreater(clock.now - fake.start, 3600)
        self.assertGreater(len(seen), 100, "progress kept being reported")
        self.assertNotIn(("POST", "/interrupt"), fake.seen)

    def test_comfyui_not_answering_during_a_long_decode_is_waited_out(self):
        clock = FakeClock()
        c, fake = self.client(clock, finish_at=70 * 60, down=(40 * 60, 48 * 60))   # 8 min without an answer
        self.assertEqual(c.run(build()), [(b"mp4", "clip.mp4")])

    def test_but_not_for_ever(self):
        clock = FakeClock()
        c, fake = self.client(clock, finish_at=90 * 60, down=(30 * 60, 60 * 60))
        with self.assertRaisesRegex(ComfyError, "stopped answering for 10 min.*doesn't restart it"):
            c.run(build())

    def test_the_time_limit_stops_the_job_in_comfyui(self):
        clock = FakeClock(step=60)
        c, fake = self.client(clock, finish_at=None)
        c.timeout = 3 * 3600
        with self.assertRaisesRegex(ComfyError, r"Stopped after 3 h [01] min: that is this job's time limit \(3 h 0 min\)"):
            c.run(build())
        self.assertIn(("POST", "/interrupt"), fake.seen)
        self.assertIn(("POST", "/queue"), fake.seen)

    def test_the_time_limit_counts_from_when_comfyui_starts_it(self):
        """A job that waits 50 minutes in ComfyUI's own queue still gets its full hour once it starts."""
        clock = FakeClock(step=60)
        c, fake = self.client(clock, finish_at=None)
        c.timeout = 3600
        threads = []
        real_start = _WsProgress.start

        def start(ws):
            threads.append(ws)
            real_start(ws)

        def progress(frac, stage):
            ws = threads[-1]
            if ws.started_at is None and clock.now - fake.start >= 50 * 60:
                ws.handle("execution_start", {"prompt_id": "job1"})   # what ComfyUI sends when it starts
        with mock.patch.object(_WsProgress, "start", start):
            with self.assertRaisesRegex(ComfyError, "time limit"):
                c.run(build(), progress)
        self.assertGreaterEqual(clock.now - fake.start, 110 * 60, "50 min waiting + the 1 h limit")

    def test_cancel_during_a_long_decode(self):
        clock = FakeClock()
        c, fake = self.client(clock, finish_at=None)
        with self.assertRaisesRegex(ComfyError, "Cancelled"):
            c.run(build(), cancelled=lambda: clock.now - fake.start > 65 * 60)
        self.assertIn(("POST", "/interrupt"), fake.seen)

    def test_progress_across_the_phases_and_through_a_silent_decode(self):
        g = build()
        ws = _WsProgress("http://127.0.0.1:1", "cid", "job1", g)
        ids = {n["class_type"]: [k for k, v in g.items() if v["class_type"] == n["class_type"]] for n in g.values()}
        s1, s2 = ids["SamplerCustomAdvanced"]
        seen = []

        def msg(kind, **data):
            ws.handle(kind, {"prompt_id": "job1", **data})
            seen.append((round(ws.fraction, 3), ws.stage))
        msg("execution_start")
        self.assertIsNotNone(ws.started_at)
        msg("executing", node=ids["UNETLoader"][0])
        for i in range(1, 9):
            msg("progress", node=s1, value=i, max=8)
        msg("executing", node=ids["LTXVLatentUpsampler"][0])
        for i in range(1, 4):
            msg("progress", node=s2, value=i, max=3)
        msg("executing", node=ids["VAEDecodeTiled"][0])
        fracs = [f for f, _ in seen]
        self.assertEqual(fracs, sorted(fracs), "never goes backwards")
        stages = [st for _, st in seen]
        self.assertEqual(list(dict.fromkeys(stages)), ["queued", "Loading the models", "Stage 1 of 2 (half size)",
                                                        "Upscaling", "Stage 2 of 2 (full size)", "Decoding"])
        self.assertAlmostEqual(seen[-1][0], 0.6, places=2, msg="the decode is 40% of the job and sends nothing")
        # Phase messages for other jobs are ignored.
        ws.handle("progress", {"prompt_id": "other", "node": s1, "value": 8, "max": 8})
        self.assertAlmostEqual(ws.fraction, 0.6, places=2)

    def test_time_left_uses_the_time_spent(self):
        self.assertEqual(remaining_seconds(3600, 0.6, 1000), (2600, False), "the bar says 40% left, time says more")
        self.assertEqual(remaining_seconds(3600, 0.6, 3000), (1440, False))
        self.assertEqual(remaining_seconds(3600, 0.6, 3700), (0.0, True), "past the estimate: unknown, said plainly")
        self.assertEqual(remaining_seconds(3600, 0.0, None), (3600, False), "queued")
        left, over = remaining_seconds(3600, 0.99, 3700)
        self.assertEqual((round(left), over), (36, False), "saving the file")

    def test_the_queue_says_when_a_job_runs_past_its_estimate(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        s = Studio(tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        self.addCleanup(s.stop)
        pid = s.projects.create({"brief": FOX})["id"]
        s.explore(pid, {"models": IMAGE_MODELS[:1]})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        img = s.projects.get(pid)["shots"][0]["images"][0]["id"]
        s.approve(pid, img)
        s.start_clips(pid, {"models": [LTX25], "quality": "full"})
        wait_until(lambda: not s.projects.get(pid)["busy"] and not s.projects.get(pid)["pending"])
        (_, cid), = list(s._queue)
        s._queue.clear()
        s._running = (pid, cid)
        s._update(pid, cid, status="running", stage="Decoding", progress=0.6, started_ts=time.time() - 70 * 60)
        item = s.queue()["items"][0]
        self.assertEqual((item["over_estimate"], item["eta_seconds"], item["stage"]), (True, 0, "Decoding"))
        self.assertGreaterEqual(item["elapsed_seconds"], 70 * 60)
        self.assertEqual((item["tier"], item["quality"], item["expected_seconds"]), ("heavy", "full", 2400))
        s._update(pid, cid, started_ts=time.time() - 20 * 60)
        item = s.queue()["items"][0]
        self.assertEqual(item["over_estimate"], False)
        self.assertEqual(round(item["eta_seconds"] / 60), 20, "the 40% the bar shows, not less")
        s._running = None

    def test_each_heavy_job_gets_its_own_time_limit(self):
        class Client(ComfyClient):
            def __init__(self):
                super().__init__("http://127.0.0.1:1", timeout=60)
                self.limits = []

            def health(self):
                return {"ok": True}   # it "answers": jobs only start while ComfyUI does (task 06g)

            def installed_files(self, folders):
                return None

            def upload_image(self, path):
                return "start.png"

            def memory(self):
                return None

            def free(self):
                return True

            def run(self, graph, on_progress=None, cancelled=None):
                self.limits.append(self.timeout)
                return MockComfy(delay=0).run(graph, on_progress, cancelled)
        client = Client()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        s = Studio(tmp.name, backend=client, start_worker=False)
        self.addCleanup(s.stop)
        pid = s.projects.create({"brief": FOX})["id"]
        s.explore(pid, {"models": IMAGE_MODELS[:1]})
        wait_until(lambda: not s.projects.get(pid)["busy"])
        while s.process_next():
            pass
        s.approve(pid, s.projects.get(pid)["shots"][0]["images"][0]["id"])
        s.start_clips(pid, {"models": [LTX25, "ltxv_2b_distilled"], "clips_per_image": 2})
        wait_until(lambda: not s.projects.get(pid)["busy"] and not s.projects.get(pid)["pending"])
        while s.process_next():
            pass
        self.assertEqual(client.limits[0], C.DEFAULT_TIME_LIMIT, "the image")
        self.assertEqual(client.limits[1:], [3 * 3600, C.DEFAULT_TIME_LIMIT])

    def test_phases_without_meta_keep_the_old_progress(self):
        self.assertFalse(Phases({"1": {"class_type": "KSampler", "inputs": {}}}))
        ws = _WsProgress("http://127.0.0.1:1", "cid", "job1", {"1": {"class_type": "KSampler", "inputs": {}}})
        ws.handle("progress", {"prompt_id": "job1", "node": "1", "value": 5, "max": 10})
        self.assertEqual((ws.fraction, ws.stage), (0.5, "sampling"))


# 6 -- licence, prompts, files --------------------------------------------------------------------------
class LicenceAndPromptTests(unittest.TestCase):
    def test_the_licence_in_plain_words(self):
        m = ModelRegistry().get(LTX25)
        self.assertIn("LTX-2.x Community License", m["license"])
        self.assertIn("under $10 million a year", m["license"])
        self.assertIn("commercial use included", m["license"])
        self.assertTrue(m["license_url"].endswith("LICENSE-2_x"))
        self.assertTrue(any("Over $10 million" in x for x in m["license_details"]))

    def test_the_directors_guide_for_ltx_2_5(self):
        for words in ("ONE continuous action", "must stay the same", "Natural pace", "provided start image",
                      "never ban movement"):
            self.assertIn(words, LTX25_GUIDE)
        rec = Recorder({"video_prompts": {"prompts": []}})
        m = ModelRegistry().get(LTX25)
        rec.video_prompts(FOX, [], None, {"description": "The fox walks"}, [m], None, 3.0)
        self.assertIn(LTX25_GUIDE, rec.asked[-1]["content"][-1]["text"])
        rec.refine(FOX, m, "video", "A fox walks", "", "more movement")
        self.assertIn(LTX25_GUIDE, json.dumps(rec.asked[-1]["content"]))
        two_b = ModelRegistry().get("ltxv_2b")
        rec.video_prompts(FOX, [], None, None, [two_b], None, 3.0)
        self.assertNotIn(LTX25_GUIDE, rec.asked[-1]["content"][-1]["text"])

    def test_the_offline_prompt_follows_the_guide(self):
        m = ModelRegistry().get(LTX25)
        out = OfflineDirector().video_prompts(FOX, [], None, {"description": "The fox walks"}, [m], None, 3.0)
        pr = out["prompts"][0]
        self.assertTrue(pr["prompt"].startswith("Use the provided start image as the first frame."))
        self.assertIn("One continuous shot", pr["prompt"])
        self.assertIn("stay the same", pr["prompt"])
        self.assertTrue(pr["prompt"].endswith("natural pace."))
        self.assertNotIn("camera shake", pr["negative_prompt"])

    def test_the_int8_convrot_files_on_bens_mac_are_found(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_data_dir(tmp.name)
        s = Studio(tmp.name, backend=HeavyBackend(files=BEN_FILES), start_worker=False)
        self.addCleanup(s.stop)
        m = next(x for x in s.models(refresh=True)["video"] if x["id"] == LTX25)
        self.assertTrue(m["installed"], m["missing_files"])
        self.assertEqual(m["substitutes"], [])
        self.assertIn("latent_upscale_models", local_comfy.KNOWN_FOLDERS)

    def test_other_ltx_2_5_files_are_not_mixed_up(self):
        reg = ModelRegistry()
        files = {f["name"]: f for f in reg.get(LTX25)["files"]}
        unet = files["ltx-2.5-22b-distilled-transformer-comfy-int8-convrot.safetensors"]
        vae = files["ltx-2.5-video-vae-bf16.safetensors"]
        inst = {"diffusion_models": {"ltx-2.5-22b-distilled-transformer-nvfp4.safetensors",
                                     "ltx-2.5-22b-dev-transformer-comfy-int8-convrot.safetensors"},
                "vae": {"ltx-2.5-video-vae-conv-bf16.safetensors"}}
        self.assertIsNone(local_comfy.match_file(unet, inst))
        self.assertIsNone(local_comfy.match_file(vae, inst))
        renamed = {"diffusion_models": {"LTX/ltx-2.5-22b-distilled-transformer-comfy-int8-convrot-v2.safetensors"}}
        self.assertEqual(local_comfy.match_file(unet, renamed),
                         "LTX/ltx-2.5-22b-distilled-transformer-comfy-int8-convrot-v2.safetensors")
        # And LTX-Video 2B never takes an LTX 2.5 file.
        two_b = next(f for f in reg.get("ltxv_2b_distilled")["files"] if f["folder"] == "checkpoints")
        self.assertIsNone(local_comfy.match_file(two_b, {"checkpoints": {"ltx-2.5-22b-distilled-transformer-comfy-int8-convrot.safetensors"}}))


if __name__ == "__main__":
    unittest.main()
