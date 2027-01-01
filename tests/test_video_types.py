"""Any kind of video, not only adverts: briefs, shot planning, prompts, end card and copy."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

from studio.comfy import MockComfy
from studio.director import OfflineDirector, a_kind, brief_text, kind_label
from studio.pipeline import Studio, plan_shot_count
from studio.projects import ProjectError, clean_brief, infer_video_type, is_advert, upgrade_brief, video_type_of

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
        self.assertIn("Kind of video: short film.", film)
        self.assertIn("lighthouse keeper", film)
        self.assertNotIn("call to action", film)
        self.assertNotIn("Product", film)
        ad = brief_text(clean_brief({"product": "Trail shoe", "brand": {"name": "Peak", "cta": "Shop now"}}))
        self.assertIn("Kind of video: advert.", ad)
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


class ReviewFixTests(unittest.TestCase):
    """Findings from the review of the any-kind-of-video change."""

    def test_inference_matches_whole_words_and_advert_words_before_weak_words(self):
        self.assertEqual(infer_video_type({"description": "A lyrical ad for Aurora cold brew"}), "advert")
        self.assertEqual(infer_video_type({"description": "A commercial with a catchy song"}), "advert")
        # "ad" inside another word is not an advert word; "explain" inside "unexplained" is not a hint.
        self.assertEqual(infer_video_type({"description": "A road trip across the badlands"}), "other")
        self.assertEqual(infer_video_type({"description": "An unexplained glow over the bay"}), "other")
        self.assertEqual(infer_video_type({"description": "Her song for the harbour"}), "music_video")

    def test_words_that_name_a_kind_beat_advert_words(self):
        self.assertEqual(infer_video_type({"description": "A documentary about a commercial fishing crew"}),
                         "documentary")
        self.assertEqual(infer_video_type({"description": "A short film about an advertising executive"}),
                         "short_film")
        self.assertEqual(infer_video_type({"description": "Music video for my band, no ads"}), "music_video")
        self.assertEqual(infer_video_type({"description": "A lyrical ad for Aurora cold brew"}), "advert")

    def test_hyphens_match_like_spaces(self):
        self.assertEqual(infer_video_type({"description": "A short-film about a lighthouse keeper"}), "short_film")
        self.assertEqual(infer_video_type({"description": "A music-video for my band"}), "music_video")
        self.assertEqual(infer_video_type({"description": "A how-to for repotting cacti"}), "explainer")

    def test_product_or_brand_beats_weak_words(self):
        self.assertEqual(infer_video_type({"description": "The story of our brand", "product": "Cold brew"}),
                         "advert")
        self.assertEqual(infer_video_type({"description": "A song about mornings",
                                           "brand": {"name": "Aurora"}}), "advert")
        self.assertEqual(infer_video_type({"description": "The story of our brand"}), "short_film")
        # Strong words still name the kind outright.
        self.assertEqual(infer_video_type({"description": "A music video", "product": "Cold brew"}), "music_video")

    def test_same_or_null_type_keeps_the_users_choices(self):
        film = clean_brief({**LIGHTHOUSE, "video_type": "short_film"})
        film = clean_brief({"end_card": True, "ad_copy": True}, film)
        for patch in ({"video_type": "short_film"}, {"video_type": None}, {"video_type": ""},
                      {"description": "A short film about a lighthouse keeper's last night"}):
            b = clean_brief(patch, film)
            self.assertEqual((b["video_type"], b["end_card"], b["ad_copy"]), ("short_film", True, True), patch)
        ad = clean_brief({"product": "Lamp", "end_card": False})
        self.assertFalse(clean_brief({"video_type": "advert"}, ad)["end_card"])
        # A real change still resets them to the new type's defaults.
        b = clean_brief({"video_type": "advert"}, film)
        self.assertEqual((b["end_card"], b["ad_copy"]), (True, True))
        b = clean_brief({"video_type": "music_video"}, film)
        self.assertEqual((b["end_card"], b["ad_copy"]), (False, False))

    def test_empty_or_null_type_means_advert_everywhere(self):
        for vt in (None, "", "  "):
            brief = {"product": "Lamp", "video_type": vt}
            self.assertEqual(video_type_of(brief), "advert")
            self.assertTrue(is_advert(brief))
            self.assertEqual(kind_label(brief), "advert")
            self.assertEqual(upgrade_brief(dict(brief))["video_type"], "advert")
            # Updating an old project with an empty type keeps it an advert, even with film-ish words.
            b = clean_brief({"description": "The story of a lamp", "video_type": vt}, dict(brief))
            self.assertEqual((b["video_type"], b["end_card"]), ("advert", True))
        self.assertTrue(is_advert({}))
        # A new project with an empty type is guessed from the description.
        self.assertEqual(clean_brief({**LIGHTHOUSE, "video_type": ""})["video_type"], "short_film")
        self.assertEqual(clean_brief({**LIGHTHOUSE, "video_type": None})["video_type"], "short_film")

    def test_prompts_use_clean_nouns_not_preset_labels(self):
        self.assertEqual(a_kind({"video_type": "explainer"}), "an explainer")
        self.assertEqual(a_kind({"video_type": "short_film"}), "a short film")
        self.assertEqual(kind_label({"video_type": "other"}), "video")
        d = OfflineDirector()
        for vt in ("short_film", "other", "explainer", "music_video"):
            brief = clean_brief({**LIGHTHOUSE, "video_type": vt})
            concepts = d.concepts(brief, [], [], count=3, shots=4)["concepts"]
            c = concepts[0]
            shot = c["shots"][0]
            models = [{"id": "m1", "prompt_style": "natural"}, {"id": "m2", "prompt_style": "sdxl"}]
            texts = [brief_text(brief), json.dumps(concepts),
                     json.dumps(d.image_prompts(brief, [], c, shot, models, [])),
                     json.dumps(d.video_prompts(brief, [], c, shot, models, None)),
                     json.dumps(d.ad_copy(brief, [], c))]
            joined = " ".join(texts).lower()
            for bad in ("something else", "short film / story", "explainer / how-to", "a explainer",
                        "a advert", " / "):
                self.assertNotIn(bad, joined, (vt, bad))


if __name__ == "__main__":
    unittest.main()
