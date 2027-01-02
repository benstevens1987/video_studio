"""Findings from the review of pull request 13 (LTX 2.5 as the stronger video model).

1. "Try the stronger model" with image_ids never makes a second LTX 2.5 clip of an image that has one.
2. Busy images are worked out once, per model tier: LTX-Video 2B work doesn't block an LTX 2.5 round.
3. "Make it full quality" isn't offered (or accepted) again once a finished full-quality version exists;
   a full-quality version isn't "Looks like another take" of its own preview.
4. Progress phases: light nodes ComfyUI runs early don't move the bar on to a later stage.
5. ComfyUI restarting during a job: the job is found missing soon, not after the 3-hour limit.
6. The small ones (out of memory on the legacy_save retry, queue total past an estimate, build_video).
Nothing here renders or downloads anything.
"""
import time
import unittest
from unittest import mock

from studio import comfy as C
from studio import workflows
from studio.comfy import ComfyError, ComfyValidationError, _WsProgress
from studio.models import ModelRegistry
from tests.test_ltx25_06d import LTX25, FakeClock, HeavyBackend, LongJobTests, StudioBase, build

QUICK = "ltxv_2b_distilled"


def videos(s, pid):
    return s.projects.get(pid)["shots"][0]["videos"]


def image_id(s, pid):
    return s.projects.get(pid)["shots"][0]["images"][0]["id"]


# 1 -- an image with a finished LTX 2.5 clip doesn't get another -----------------------------------------
class StrongerModelAgainTests(StudioBase):
    def with_heavy_clip(self):
        s = self.studio()
        pid = self.approved(s)
        img = image_id(s, pid)
        s.start_clips(pid, {"models": [LTX25], "image_ids": [img]})
        self.settle(s, pid)
        (clip,) = [v for v in videos(s, pid) if v["model_id"] == LTX25]
        self.assertEqual(clip["status"], "done")
        return s, pid, img, clip

    def test_a_finished_clip_is_enough(self):
        s, pid, img, _ = self.with_heavy_clip()
        plan = s.clip_plan(pid, {"models": [LTX25], "image_ids": [img]})
        self.assertEqual((plan["image_ids"], plan["clip_count"]), ([], 0),
                         "the screen can say every approved image has a LTX 2.5 clip")
        self.assertEqual(plan["skipped_image_ids"], [])
        with self.assertRaisesRegex(Exception, "without clips"):
            s.start_clips(pid, {"models": [LTX25], "image_ids": [img]})
        self.settle(s, pid)
        self.assertEqual(len([v for v in videos(s, pid) if v["model_id"] == LTX25]), 1, "nothing new was made")

    def test_but_a_failed_cancelled_or_rejected_one_can_be_made_again(self):
        for how in ("failed", "cancelled", "rejected"):
            with self.subTest(how):
                s, pid, img, clip = self.with_heavy_clip()

                def spoil(p):
                    v = next(v for v in p["shots"][0]["videos"] if v["id"] == clip["id"])
                    if how == "rejected":
                        v["approval"] = "rejected"
                    else:
                        v["status"] = how
                s.projects.mutate(pid, spoil)
                self.assertEqual(s.clip_plan(pid, {"models": [LTX25], "image_ids": [img]})["image_ids"], [img])

    def test_quick_rounds_are_unchanged(self):
        s, pid, img, _ = self.with_heavy_clip()
        self.assertEqual(s.clip_plan(pid, {"models": [QUICK], "image_ids": [img]})["image_ids"], [img],
                         "asking by name for LTX-Video 2B clips still makes them")


# 2 -- busy images, worked out once with "heavy or None" -------------------------------------------------
class BusyImageTests(StudioBase):
    def busy_with(self, model_id):
        s = self.studio()
        pid = self.approved(s)
        img = image_id(s, pid)

        def add(p):
            p["shots"][0]["videos"].append({"id": "busy1", "kind": "video", "model_id": model_id, "status": "queued",
                                            "round_id": "r1", "source_image_id": img, "prompt": "", "seed": 1})
        s.projects.mutate(pid, add)
        return s, pid, img

    def test_an_image_busy_with_quick_clips_still_gets_its_heavy_clip(self):
        s, pid, img = self.busy_with(QUICK)
        plan = s.clip_plan(pid, {"models": [LTX25], "image_ids": [img]})
        self.assertEqual((plan["image_ids"], plan["skipped_image_ids"]), ([img], []))

    def test_an_image_busy_with_heavy_clips_is_skipped_and_said_so(self):
        s, pid, img = self.busy_with(LTX25)
        plan = s.clip_plan(pid, {"models": [LTX25], "image_ids": [img]})
        self.assertEqual((plan["image_ids"], plan["skipped_image_ids"]), ([], [img]))

    def test_a_quick_round_skips_any_busy_image(self):
        for model_id in (QUICK, LTX25):
            with self.subTest(model_id):
                s, pid, img = self.busy_with(model_id)
                plan = s.clip_plan(pid, {"models": [QUICK], "image_ids": [img]})
                self.assertEqual((plan["image_ids"], plan["skipped_image_ids"]), ([], [img]))


# 3 -- "Make it full quality" once; its own note; not alike its preview ----------------------------------
def moving_samples(_path):
    return [bytes([i * 30] * 64) for i in range(6)]


class FullQualityTests(StudioBase):
    def test_not_again_once_a_finished_version_exists_unless_rejected(self):
        s = self.studio()
        pid = self.approved(s)
        s.start_clips(pid, {"models": [LTX25], "image_ids": [image_id(s, pid)]})
        self.settle(s, pid)
        (preview,) = videos(s, pid)
        s.regenerate(pid, preview["id"], {"quality": "full", "seed": "same"})
        self.settle(s, pid)
        full = videos(s, pid)[-1]
        self.assertEqual((full["quality_of"], full["status"]), (preview["id"], "done"))
        with self.assertRaisesRegex(Exception, "already has a finished full-quality version"):
            s.regenerate(pid, preview["id"], {"quality": "full", "seed": "same"})
        s.reject(pid, full["id"])
        s.regenerate(pid, preview["id"], {"quality": "full", "seed": "same"})   # allowed again

    def test_a_full_quality_version_doesnt_look_like_another_take(self):
        s = self.studio()
        with mock.patch("studio.motion.samples_of", side_effect=moving_samples):
            pid = self.approved(s)
            s.start_clips(pid, {"models": [LTX25], "image_ids": [image_id(s, pid)]})
            self.settle(s, pid)
            (preview,) = videos(s, pid)
            s.regenerate(pid, preview["id"], {"quality": "full", "seed": "same"})
            self.settle(s, pid)
            full = videos(s, pid)[-1]
            self.assertEqual(full["motion_check"]["alike"], [])
            self.assertEqual(videos(s, pid)[0]["motion_check"]["alike"], [])
            # The check itself still works: another take of the same image does look alike.
            s.regenerate(pid, preview["id"], {})
            self.settle(s, pid)
            other = videos(s, pid)[-1]
            self.assertIn(preview["id"], other["motion_check"]["alike"])


# 4 -- light nodes run early don't move the bar on -------------------------------------------------------
class PhaseOrderTests(unittest.TestCase):
    def test_messages_in_another_order_than_the_graph(self):
        g = build("full")
        ws = _WsProgress("http://127.0.0.1:1", "cid", "job1", g)
        ids = lambda cls: [k for k, v in g.items() if v["class_type"] == cls]  # noqa: E731
        msg = lambda kind, **d: ws.handle(kind, {"prompt_id": "job1", **d})  # noqa: E731
        msg("execution_start")
        msg("executing", node=ids("UNETLoader")[0])
        # ComfyUI runs nodes without inputs from the stages whenever it likes, here before stage 1.
        for cls in ("RandomNoise", "KSamplerSelect", "ManualSigmas", "LatentUpscaleModelLoader",
                    "EmptyLTXVLatentVideo", "LTXVEmptyLatentAudio"):
            for nid in reversed(ids(cls)):       # the second stage's copy first
                msg("executing", node=nid)
                self.assertEqual(ws.stage, "Loading the models", cls)
        self.assertLess(ws.fraction, 0.1)
        s1, s2 = ids("SamplerCustomAdvanced")
        msg("progress", node=s1, value=4, max=8)
        self.assertEqual(ws.stage, "Stage 1 of 2 (half size)")
        msg("executing", node=ids("LTXVLatentUpsampler")[0])
        self.assertEqual(ws.stage, "Upscaling")
        msg("progress", node=s2, value=1, max=3)
        self.assertEqual(ws.stage, "Stage 2 of 2 (full size)")

    def test_the_preview_too(self):
        g = build("preview")
        ws = _WsProgress("http://127.0.0.1:1", "cid", "job1", g)
        for nid, n in g.items():
            if n["class_type"] in ("RandomNoise", "KSamplerSelect", "ManualSigmas"):
                ws.handle("executing", {"prompt_id": "job1", "node": nid})
        self.assertIn(ws.stage, ("queued", "Loading the models"))


# 5 -- ComfyUI restarting during a job -------------------------------------------------------------------
class RestartTests(LongJobTests):
    def test_a_restart_that_lost_the_job_fails_soon(self):
        clock = FakeClock()
        c, fake = self.client(clock, finish_at=None, down=(20 * 60, 23 * 60), restarted=True)
        with self.assertRaisesRegex(ComfyError, "restarted during this job.*start it again.*then try again"):
            c.run(build())
        self.assertLess(clock.now - fake.start, 25 * 60, "not the 3-hour limit")
        self.assertIn(("GET", "/queue"), fake.seen)

    def test_still_in_the_queue_after_the_gap_keeps_waiting(self):
        clock = FakeClock()
        c, fake = self.client(clock, finish_at=60 * 60, down=(20 * 60, 23 * 60))
        self.assertEqual(c.run(build()), [(b"mp4", "clip.mp4")])

    def test_the_moment_between_the_queue_and_the_history_is_allowed_for(self):
        clock = FakeClock(step=5)
        # Down until just before it finishes; then it leaves the queue 15 s before it shows in the history.
        c, fake = self.client(clock, finish_at=30 * 60, down=(25 * 60, 30 * 60), history_lag=15)
        self.assertEqual(c.run(build()), [(b"mp4", "clip.mp4")])

    def test_without_a_gap_the_queue_isnt_asked(self):
        clock = FakeClock()
        c, fake = self.client(clock, finish_at=10 * 60)
        c.run(build())
        self.assertNotIn(("GET", "/queue"), fake.seen)


# 6 -- the small ones ------------------------------------------------------------------------------------
class SmallOnesTests(StudioBase):
    def test_out_of_memory_on_the_legacy_save_retry_is_plain(self):
        class Backend(HeavyBackend):
            def run(self, graph, on_progress=None, cancelled=None):
                if not any(n["class_type"] == "SaveVideo" for n in graph.values()):
                    return super().run(graph, on_progress, cancelled)      # the image
                saves = [n for n in graph.values() if n["class_type"] == "SaveVideo"]
                if "codec" not in saves[0]["inputs"]:
                    raise ComfyValidationError("ComfyUI rejected the request: SaveVideo codec missing")
                raise ComfyError("ComfyUI error: MPS backend out of memory (MPS allocated: 60 GB)")
        s = self.studio(Backend())
        pid = self.approved(s)
        s.start_clips(pid, {"models": [LTX25], "image_ids": [image_id(s, pid)]})
        self.settle(s, pid)
        (v,) = videos(s, pid)
        self.assertEqual(v["status"], "failed")
        self.assertIn("The Mac ran out of memory", v["error"])

    def test_a_job_past_its_estimate_still_counts_towards_the_total(self):
        s = self.studio()
        pid = self.approved(s, images=2)
        a, b = [c["id"] for c in s.projects.get(pid)["shots"][0]["images"]]
        s.start_clips(pid, {"models": [LTX25], "quality": "full", "image_ids": [a]})
        s.start_clips(pid, {"models": [QUICK], "image_ids": [b]})
        from tests.test_clip_rounds import wait_until
        wait_until(lambda: not s.projects.get(pid)["busy"] and not s.projects.get(pid)["pending"])
        first, *rest = list(s._queue)
        s._queue.remove(first)
        s._running = first
        s._update(pid, first[1], status="running", stage="Decoding", progress=0.6, started_ts=time.time() - 70 * 60)
        q = s.queue()
        self.assertEqual(q["items"][0]["eta_seconds"], 0, "its own time left is unknown")
        self.assertGreaterEqual(q["total_eta_seconds"] - sum(s.eta_seconds(i["model_id"]) for i in q["items"][1:]),
                                2400 * 0.4 - 1, "what its bar shows left is still counted")
        s._running = None

    def test_build_video_for_ltx25_doesnt_need_the_other_families_work(self):
        m = ModelRegistry().get(LTX25)
        with mock.patch.object(workflows, "video_size", wraps=workflows.video_size) as vs:
            workflows.build_video(m, "a fox", "", 1, "16:9", "start.png", 3.0, quality="preview")
        self.assertEqual([c.args[0] for c in vs.call_args_list], ["ltx25"], "only build_ltx25's own call")

    def test_the_models_list_has_each_qualitys_time(self):
        s = self.studio()
        m = next(x for x in s.models()["video"] if x["id"] == LTX25)
        self.assertEqual(m["quality_seconds"], {"full": 2400, "preview": 720})


if __name__ == "__main__":
    unittest.main()
