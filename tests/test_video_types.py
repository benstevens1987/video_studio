"""Any kind of video, not only adverts: briefs, shot planning, prompts, end card and copy."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

from studio.comfy import MockComfy
from studio.director import OfflineDirector, brief_text
from studio.pipeline import Studio, plan_shot_count
from studio.projects import ProjectError, clean_brief, infer_video_type

LIGHTHOUSE = {"description": "A short film about a lighthouse keeper", "duration_seconds": 30}


def wait_until(fn, timeout=10.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("timed out")


class BriefTests(unittest.TestCase):
    def test_plain_description_is_enough(self):
        b = clean_brief({"idea": "A music video for a slow synth song about the sea"})
        self.assertEqual(b["description"], "A music video for a slow synth song about the sea")
        self.assertEqual(b["video_type"], "music_video")
        self.assertFalse(b["end_card"])
        self.assertFalse(b["ad_copy"])

    def test_type_inference_and_validation(self):
        self.assertEqual(infer_video_type({"description": "A short film about a lighthouse keeper"}), "short_film")
        self.assertEqual(infer_video_type({"description": "How to repot a cactus"}), "explainer")
        self.assertEqual(infer_video_type({"product": "Aurora cold brew"}), "advert")
        self.assertEqual(infer_video_type({"description": "Waves at dawn"}), "other")
        self.assertEqual(clean_brief({"description": "x", "video_type": "Short film"})["video_type"], "short_film")
        with self.assertRaises(ProjectError):
            clean_brief({"description": "x", "video_type": "hologram"})

    def test_end_card_and_copy_follow_type_unless_set(self):
        ad = clean_brief({"product": "Trail shoe"})
        self.assertEqual((ad["video_type"], ad["end_card"], ad["ad_copy"]), ("advert", True, True))
        film = clean_brief({**LIGHTHOUSE, "end_card": True})
        self.assertEqual((film["end_card"], film["ad_copy"]), (True, False))
        # Switching an advert to a film resets the defaults; an explicit value wins.
        self.assertFalse(clean_brief({"video_type": "short_film"}, ad)["end_card"])
        self.assertTrue(clean_brief({"video_type": "short_film", "end_card": "true"}, ad)["end_card"])

    def test_shot_count_fills_the_duration(self):
        film = clean_brief(LIGHTHOUSE)
        self.assertEqual(plan_shot_count(film, 3), 10)
        self.assertEqual(plan_shot_count(film, 5), 6)
        self.assertEqual(plan_shot_count(clean_brief({**LIGHTHOUSE, "duration_seconds": 3}), 3), 1)
        # Adverts leave room for the 2.5 s end card.
        self.assertEqual(plan_shot_count(clean_brief({"product": "x", "duration_seconds": 30}), 3), 9)

    def test_brief_text_only_mentions_advert_fields_for_adverts(self):
        film = brief_text(clean_brief(LIGHTHOUSE))
        self.assertIn("Short film", film)
        self.assertIn("lighthouse keeper", film)
        self.assertNotIn("call to action", film)
        self.assertNotIn("Product", film)
        ad = brief_text(clean_brief({"product": "Trail shoe", "brand": {"name": "Peak", "cta": "Shop now"}}))
        self.assertIn("Advert", ad)
        self.assertIn("call to action: Shop now", ad)


class NonAdvertFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.studio = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)

    def tearDown(self):
        self.studio.stop()
        self.tmp.cleanup()

    def idle(self, pid):
        return wait_until(lambda: (lambda p: p if not p["busy"] else None)(self.studio.projects.get(pid)))

    def drain(self):
        while self.studio.process_next():
            pass

    def test_thirty_second_short_film(self):
        s = self.studio
        p = s.projects.create({"brief": LIGHTHOUSE})
        pid = p["id"]
        self.assertEqual(p["name"], "A short film about a lighthouse keeper")
        self.assertEqual((p["brief"]["video_type"], p["brief"]["end_card"]), ("short_film", False))
        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertEqual(len(p["concepts"]), 3)
        for c in p["concepts"]:
            self.assertEqual(len(c["shots"]), 10)
            text = json.dumps(c).lower()
            self.assertIn("lighthouse keeper", text)
            for word in ("product", "pedestal", "brand", "advertising"):
                self.assertNotIn(word, text)
        p = s.select_concept(pid, p["concepts"][0]["id"])
        self.assertEqual(len(p["shots"]), 10)

        sid = p["shots"][0]["id"]
        s.start_images(pid, sid, {"models": ["juggernaut_xl", "flux_schnell"]})
        p = self.idle(pid)
        for img in p["shots"][0]["images"]:
            self.assertIn("lighthouse keeper", img["prompt"])
            self.assertNotIn("advertising", img["prompt"])
        self.drain()
        p = s.select(pid, s.projects.get(pid)["shots"][0]["images"][0]["id"])
        s.start_videos(pid, sid, {"models": ["ltxv_2b_distilled"]})
        p = self.idle(pid)
        self.assertIn("lighthouse keeper", p["shots"][0]["videos"][0]["prompt"])
        self.drain()
        p = s.projects.get(pid)
        self.assertEqual(p["shots"][0]["videos"][0]["duration"], 3.04)  # 3 s clips
        s.select(pid, p["shots"][0]["videos"][0]["id"])

        s.export(pid)  # no end card by default for a film
        p = s.projects.get(pid)
        self.assertFalse(p["exports"][0]["end_card"])
        s.export(pid, {"end_card": True})
        self.assertTrue(s.projects.get(pid)["exports"][1]["end_card"])
        wait_until(lambda: all(e["status"] != "rendering" for e in s.projects.get(pid)["exports"]))

        s.ad_copy(pid)  # still available on request, worded as titles, not sales
        p = self.idle(pid)
        self.assertEqual(p["copy"]["cta"], "")
        self.assertNotIn("Shop", json.dumps(p["copy"]))

    def test_clip_seconds_setting_changes_the_shot_count(self):
        s = self.studio
        s.settings.update({"clip_seconds": 5})
        pid = s.projects.create({"brief": {**LIGHTHOUSE, "video_type": "music_video"}})["id"]
        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertEqual(len(p["concepts"][0]["shots"]), 6)

    def test_advert_still_works(self):
        s = self.studio
        pid = s.projects.create({"brief": {"product": "Aurora cold brew", "duration_seconds": 30,
                                           "brand": {"name": "Aurora", "colors": "#0B3D2E", "cta": "Order now"}}})["id"]
        p = s.projects.get(pid)
        self.assertEqual((p["name"], p["brief"]["video_type"], p["brief"]["end_card"]),
                         ("Aurora cold brew", "advert", True))
        s.generate_concepts(pid)
        p = self.idle(pid)
        self.assertEqual(p["concepts"][0]["title"], "Hero on a pedestal")
        self.assertEqual(len(p["concepts"][0]["shots"]), 9)
        self.assertIn("Aurora cold brew", p["concepts"][0]["shots"][0]["description"])
        s.ad_copy(pid)
        p = self.idle(pid)
        self.assertEqual((p["copy"]["cta"], p["copy"]["end_card_color"]), ("Order now", "#0B3D2E"))

    def test_old_saved_projects_still_load_as_adverts(self):
        d = Path(self.tmp.name) / "old"
        (d / "projects" / "abc123").mkdir(parents=True)
        old = {"id": "abc123", "name": "Old ad", "created_at": "2026-01-01T00:00:00+00:00",
               "updated_at": "2026-01-01T00:00:00+00:00", "version": 3,
               "brief": {"product": "Lamp", "aspect_ratio": "1:1", "brand": {"name": "", "colors": []},
                         "reference_ids": []},
               "concepts": [], "concept_id": None, "shots": [], "copy": None, "exports": [], "busy": None,
               "last_error": None, "activity": [],
               "director_usage": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "calls": 0}}
        (d / "projects" / "abc123" / "project.json").write_text(json.dumps(old))
        s2 = Studio(str(d), backend=MockComfy(delay=0.0), start_worker=False)
        try:
            p = s2.projects.get("abc123")
            self.assertEqual((p["brief"]["video_type"], p["brief"]["end_card"], p["brief"]["ad_copy"]),
                             ("advert", True, True))
            self.assertEqual(p["brief"]["duration_seconds"], 15)
            self.assertEqual(s2.projects.list()[0]["video_type"], "advert")
            s2.generate_concepts("abc123")
            p = wait_until(lambda: (lambda q: q if q["concepts"] and not q["busy"] else None)(s2.projects.get("abc123")))
            self.assertEqual(len(p["concepts"][0]["shots"]), 4)
        finally:
            s2.stop()


class ClaudePromptWordingTests(unittest.TestCase):
    """The Claude director's prompts follow the kind of video and the planned shot count."""

    def setUp(self):
        self.calls = []
        test = self
        fake = types.ModuleType("anthropic")
        for name in ("AuthenticationError", "RateLimitError", "APIConnectionError", "APIStatusError"):
            setattr(fake, name, type(name, (Exception,), {}))

        class Messages:
            def create(self, **kw):
                test.calls.append(kw)
                return types.SimpleNamespace(
                    stop_reason="end_turn", content=[types.SimpleNamespace(type="text", text=test.reply)],
                    usage=types.SimpleNamespace(input_tokens=10, output_tokens=10))

        fake.Anthropic = lambda api_key=None: types.SimpleNamespace(beta=types.SimpleNamespace(messages=Messages()))
        self._saved = sys.modules.get("anthropic")
        sys.modules["anthropic"] = fake
        from studio.director import ClaudeDirector
        self.d = ClaudeDirector(api_key="sk-test")

    def tearDown(self):
        if self._saved is None:
            sys.modules.pop("anthropic", None)
        else:
            sys.modules["anthropic"] = self._saved

    def text(self):
        return " ".join(b["text"] for b in self.calls[-1]["messages"][0]["content"] if b["type"] == "text")

    def test_concepts_for_a_film(self):
        self.reply = json.dumps({"concepts": []})
        self.d.concepts(clean_brief(LIGHTHOUSE), [], [], count=3, shots=10, clip_seconds=3.0)
        t = self.text()
        self.assertIn("exactly 10 shots of about 3 seconds", t)
        self.assertIn("short film", t)
        self.assertNotIn("this ad", t)
        self.assertNotIn("advertising studio", self.calls[-1]["system"])

    def test_concepts_for_an_advert(self):
        self.reply = json.dumps({"concepts": []})
        self.d.concepts(clean_brief({"product": "Trail shoe"}), [], [], count=3, shots=4)
        t = self.text()
        self.assertIn("this ad", t)
        self.assertIn("hero shot", t)

    def test_copy_for_a_film_is_not_sales(self):
        self.reply = json.dumps({k: "" for k in ("headline", "tagline", "cta", "caption", "voiceover",
                                                 "end_card_color")} | {"hashtags": []})
        self.d.ad_copy(clean_brief(LIGHTHOUSE), [], None)
        self.assertIn("not an advert", self.text())
        self.assertIn("about 30 seconds", self.text())


if __name__ == "__main__":
    unittest.main()
