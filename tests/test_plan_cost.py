"""Task 03b: the look is planned before the first images, and the director's cost is shown and limited.

* Plan: a new video's one-shot concept gets a short look (style, palette, mood, setting, idea) before
  its first images, in the same paid call as the prompts; every prompt uses it; no prompt has gaps.
* Pricing: current Claude models are priced; an unknown model is never priced as another one.
* Estimate: ``Studio.director_estimate`` and its routes, before a round or a whole video.
* Limit: ``monthly_budget_usd`` stops a paid call before it is sent, in plain words.
"""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from studio import director as D
from studio.comfy import MockComfy
from studio.director import BudgetError, OfflineDirector, call_cost, model_price, needs_look
from studio.models import ModelRegistry
from studio.pipeline import Studio
from studio.server import create_server
from studio.settings import Settings, SettingsError

IMAGE_MODELS = ["juggernaut_xl", "realvis_xl"]
SHORT_FILM = {"description": "A short film about a lighthouse keeper who finds a message in a bottle",
              "video_type": "short_film", "duration_seconds": 15}


def wait_until(fn, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("timed out")


def one_shot_concept(brief):
    """The concept a new video gets today: the description and nothing else."""
    d = brief["description"]
    return {"id": "k1", "title": "Lighthouse", "logline": d, "visual_style": "", "palette": [], "mood": "",
            "setting": "", "why_it_works": "Written by you.", "shots": [{"description": d, "camera": ""}]}


def assert_no_gaps(test, prompt):
    test.assertTrue(prompt.strip())
    for bad in (", ,", ",,", " , ", ". .", "  ", ": .", " .", "a  palette"):
        test.assertNotIn(bad, prompt, f"gap {bad!r} in: {prompt}")
    test.assertNotRegex(prompt, r"(^|, )colour palette")   # nothing before "colour palette"
    test.assertNotRegex(prompt, r"(^|, )mood(,|$)")        # nothing before "mood"
    test.assertNotIn("None", prompt)


class FakeAnthropic:
    """A stand-in ``anthropic`` module; replies come from ``reply(kwargs)``."""

    def __init__(self, reply, usage=(1000, 200), served=None):
        self.calls = []
        outer = self

        class APIStatusError(Exception):
            status_code, message = 500, "x"

        mod = types.ModuleType("anthropic")
        for name in ("AuthenticationError", "RateLimitError", "APIConnectionError"):
            setattr(mod, name, type(name, (Exception,), {}))
        mod.APIStatusError = APIStatusError

        class Messages:
            def create(self, **kw):
                outer.calls.append(kw)
                return types.SimpleNamespace(
                    model=served or kw["model"], stop_reason="end_turn", content=[types.SimpleNamespace(type="text", text=json.dumps(reply(kw)))],
                    usage=types.SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1],
                                                cache_read_input_tokens=0, cache_creation_input_tokens=0))

        class Client:
            def __init__(self, api_key=None):
                self.beta = types.SimpleNamespace(messages=Messages())
        mod.Anthropic = Client
        self.module = mod


def schema_of(kw):
    return kw["output_config"]["format"]["schema"]


def text_of(kw):
    return "\n".join(b["text"] for b in kw["messages"][0]["content"] if b.get("type") == "text")


def claude_reply(kw):
    props = schema_of(kw)["properties"]
    if "prompts" in props:
        ids = props["prompts"]["items"]["properties"]["model_id"]["enum"]
        out = {"prompts": [{"model_id": i, "prompt": f"prompt for {i}", "negative_prompt": "blurry"} for i in ids]}
        if "motion_intensity" in props["prompts"]["items"]["properties"]:
            for x in out["prompts"]:
                x["motion_intensity"] = "low"
        if "look" in props:
            out["look"] = {"visual_style": "moody 35mm film still, storm light", "palette": ["slate", "lamp amber", "sea green"],
                           "mood": "lonely but hopeful", "setting": "a lighthouse on a rocky island",
                           "idea": "the keeper's small world, then the bottle that opens it"}
        return out
    if "reviews" in props:
        ids = props["reviews"]["items"]["properties"]["candidate_id"]["enum"]
        return {"reviews": [{"candidate_id": i, "score": 7, "strengths": "", "issues": ""} for i in ids],
                "pick_id": ids[0], "summary": "ok"}
    return {}


class ClaudeCase(unittest.TestCase):
    """A Studio whose director is ClaudeDirector with a fake Anthropic client."""
    model = "claude-opus-5"
    usage = (1000, 200)
    served = None   # the model that answers (a refusal fallback); None = the one asked for

    def setUp(self):
        self._env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("ANTHROPIC_")}
        self.fake = FakeAnthropic(claude_reply, self.usage, self.served)
        self._saved = sys.modules.get("anthropic")
        sys.modules["anthropic"] = self.fake.module
        self.tmp = tempfile.TemporaryDirectory()
        Path(self.tmp.name, "settings.json").write_text(json.dumps({"auto_review": False, "director_model": self.model}))
        self.studio = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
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


# -- 1. the plan ---------------------------------------------------------------------------------
class OfflinePlanTests(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("ANTHROPIC_")}
        self.tmp = tempfile.TemporaryDirectory()
        Path(self.tmp.name, "settings.json").write_text(json.dumps({"director_provider": "offline"}))
        self.studio = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        self.models = [ModelRegistry().get(m) for m in ("juggernaut_xl", "flux_dev")]

    def tearDown(self):
        self.studio.stop()
        self.tmp.cleanup()
        os.environ.update(self._env)

    def test_offline_prompts_for_a_one_shot_concept_have_no_empty_pieces(self):
        c = one_shot_concept(SHORT_FILM)
        self.assertTrue(needs_look(c))
        for brief in (SHORT_FILM, {"description": "cold brew coffee", "video_type": "advert"},
                      {"description": "", "video_type": "other"}):
            for res in (OfflineDirector().image_prompts(brief, [], c, c["shots"][0], self.models, []),
                        OfflineDirector().image_prompts(brief, [], None, None, self.models, []),
                        OfflineDirector().plan_and_image_prompts(brief, [], c, c["shots"][0], self.models, [])):
                for pr in res["prompts"]:
                    assert_no_gaps(self, pr["prompt"])
                    self.assertNotIn(", , , colour palette, mood", pr["prompt"])

    def test_offline_plan_follows_the_brief_and_keeps_what_the_person_chose(self):
        brief = {**SHORT_FILM, "tone": "bittersweet", "style_notes": "black and white",
                 "brand": {"colors": ["#112233"]}}
        look = D.offline_look(brief, {"setting": "a fishing harbour"})
        self.assertEqual(set(look), set(D.LOOK_FIELDS))
        self.assertEqual(look["mood"], "bittersweet")
        self.assertIn("black and white", look["visual_style"])
        self.assertEqual(look["palette"], ["#112233"])
        self.assertEqual(look["setting"], "a fishing harbour")
        self.assertIn("lighthouse keeper", look["idea"])
        self.assertTrue(all(look[k] for k in D.LOOK_FIELDS))

    def test_a_new_video_gets_its_look_before_the_first_images_and_every_prompt_uses_it(self):
        s = self.studio
        pid = s.projects.create({"brief": SHORT_FILM})["id"]
        s.explore(pid, {"models": IMAGE_MODELS})
        p = wait_until(lambda: (lambda p: p if not p["busy"] else None)(s.projects.get(pid)))
        c = next(c for c in p["concepts"] if c["id"] == p["concept_id"])
        self.assertEqual(c["look"]["stage"], "start")
        self.assertEqual(c["look"]["source"], "offline")
        self.assertEqual(c["look"]["version"], 1)
        for k in D.LOOK_FIELDS:
            self.assertTrue(c[k], k)
            self.assertEqual(c[k], c["look"][k])
        imgs = p["shots"][0]["images"]
        self.assertEqual(len(imgs), 2)
        for img in imgs:
            assert_no_gaps(self, img["prompt"])
            self.assertIn(c["mood"], img["prompt"])
            self.assertIn(c["palette"][0], img["prompt"])
        self.assertFalse(needs_look(c))

    def test_the_screens_flow_custom_concept_then_images_gets_the_plan(self):
        # What studio/static/app.js does for a new video: concepts/custom, select, images.
        s = self.studio
        pid = s.projects.create({"brief": SHORT_FILM})["id"]
        p = s.add_custom_concept(pid, {"title": "Lighthouse", "logline": SHORT_FILM["description"],
                                       "shots": [{"description": SHORT_FILM["description"], "camera": ""}]})
        p = s.select_concept(pid, p["concepts"][-1]["id"])
        s.start_images(pid, p["shots"][0]["id"], {"models": IMAGE_MODELS})
        p = wait_until(lambda: (lambda p: p if not p["busy"] else None)(s.projects.get(pid)))
        self.assertEqual(p["concepts"][0]["look"]["stage"], "start")
        self.assertIn("Director planned the look", " ".join(a["text"] for a in p["activity"]))

    def test_a_concept_from_the_director_is_not_planned_again(self):
        self.assertFalse(needs_look({"visual_style": "x", "palette": ["a"], "mood": "m", "setting": "s"}))
        self.assertFalse(needs_look(None))

    def test_apply_look_keeps_the_earlier_look_for_a_later_theme(self):
        from studio.projects import ProjectError, apply_look
        c = one_shot_concept(SHORT_FILM)
        apply_look(c, D.offline_look(SHORT_FILM), stage="start", source="offline")
        apply_look(c, {**c["look"], "mood": "joyful"}, stage="theme", source="clips", note="agreed after the clips")
        self.assertEqual(c["mood"], "joyful")
        self.assertEqual(c["look"]["stage"], "theme")
        self.assertEqual(c["look"]["version"], 2)
        self.assertEqual([x["stage"] for x in c["look_history"]], ["start"])
        with self.assertRaises(ProjectError):
            apply_look(c, c["look"], stage="later")


class ClaudePlanTests(ClaudeCase):
    def test_plan_and_prompts_are_one_paid_call_and_later_prompts_use_the_plan(self):
        s = self.studio
        pid = s.projects.create({"brief": SHORT_FILM})["id"]
        s.explore(pid, {"models": IMAGE_MODELS})
        p = self.idle(pid)
        self.assertEqual(len(self.fake.calls), 1, "the plan costs no extra call")
        kw = self.fake.calls[0]
        self.assertIn("look", schema_of(kw)["properties"])
        self.assertEqual(schema_of(kw)["properties"]["look"]["required"], list(D.LOOK_FIELDS))
        ask = text_of(kw)
        self.assertIn("First plan the look", ask)
        self.assertNotIn("Visual style: \n", ask)
        self.assertNotIn("Palette: \n", ask)
        self.assertNotIn("Mood: \n", ask)
        c = p["concepts"][0]
        self.assertEqual(c["look"]["source"], "claude")
        self.assertEqual(c["look"]["model"], "claude-opus-5")
        self.assertEqual(c["mood"], "lonely but hopeful")
        self.assertEqual(c["palette"], ["slate", "lamp amber", "sea green"])
        self.assertEqual({i["prompt"] for i in p["shots"][0]["images"]}, {"prompt for juggernaut_xl", "prompt for realvis_xl"})
        self.assertEqual(p["director_usage"]["calls"], 1)

        # The next round writes prompts only, and its brief carries the plan.
        s.start_images(pid, p["shots"][0]["id"], {"models": IMAGE_MODELS})
        self.idle(pid)
        kw = self.fake.calls[1]
        self.assertNotIn("look", schema_of(kw)["properties"])
        ask = text_of(kw)
        for line in ("Idea for the images: the keeper's small world", "Visual style: moody 35mm film still",
                     "Palette: slate, lamp amber, sea green", "Mood: lonely but hopeful",
                     "Setting: a lighthouse on a rocky island"):
            self.assertIn(line, ask)

    def test_a_gap_in_the_directors_plan_is_filled(self):
        self.fake = FakeAnthropic(lambda kw: {**claude_reply(kw), "look": {"visual_style": "", "palette": [], "mood": "",
                                                                          "setting": "", "idea": ""}}
                                  if "look" in schema_of(kw)["properties"] else claude_reply(kw))
        sys.modules["anthropic"] = self.fake.module
        self.studio._director_override = D.ClaudeDirector(self.model, "high", api_key="sk-test")
        pid = self.studio.projects.create({"brief": SHORT_FILM})["id"]
        self.studio.explore(pid, {"models": IMAGE_MODELS})
        c = self.idle(pid)["concepts"][0]
        self.assertTrue(all(c[k] for k in D.LOOK_FIELDS))

    def test_concept_text_leaves_out_what_is_not_filled_in(self):
        text = D._concept_text(one_shot_concept(SHORT_FILM), {"description": "", "camera": ""})
        self.assertNotIn("Visual style", text)
        self.assertNotIn("Palette", text)
        self.assertNotIn("Mood", text)
        self.assertNotIn("This shot", text)
        self.assertNotIn("None", text)
        self.assertIn("Chosen concept: Lighthouse:", text)


# -- 2. pricing ----------------------------------------------------------------------------------
class PricingTests(unittest.TestCase):
    def test_current_models_are_priced(self):
        for model, inp, out in (("claude-opus-5-6", 4, 20), ("claude-opus-5-5", 4, 20), ("claude-opus-5", 5, 25),
                                ("claude-sonnet-5-6", 2, 10), ("claude-sonnet-5", 2, 10), ("claude-fable-5-2", 8, 40),
                                ("claude-fable-5-1", 10, 50), ("claude-haiku-5-5", 0.1, 0.5),
                                ("claude-haiku-4-5", 1, 5), ("claude-sonnet-4-6", 3, 15)):
            price = model_price(model)
            self.assertEqual((price["input"], price["output"]), (inp, out), model)
        self.assertAlmostEqual(call_cost("claude-opus-5", 1_000_000, 1_000_000), 30.0)
        self.assertAlmostEqual(model_price("claude-opus-5-6")["cache_read"], 0.2)
        self.assertAlmostEqual(model_price("claude-fable-5-1")["cache_read"], 0.25)

    def test_unknown_models_are_not_priced_as_another_one(self):
        for model in ("claude-opus-9", "claude-opus-5-6-fast", "gpt-5", "", None, "claude-opus"):
            self.assertIsNone(model_price(model), model)
            self.assertIsNone(call_cost(model, 100, 100), model)
        self.assertEqual(model_price("claude-haiku-4-5-20251001")["model"], "claude-haiku-4-5")  # dated snapshot

    def test_long_prompts_cost_more_on_haiku_5_5(self):
        self.assertAlmostEqual(call_cost("claude-haiku-5-5", 100_000, 0), 0.01)
        self.assertAlmostEqual(call_cost("claude-haiku-5-5", 100_001, 0), 100_001 * 0.5 / 1e6, places=6)


class UnpricedModelTests(ClaudeCase):
    model = "claude-opus-9"

    def test_an_unknown_model_is_counted_but_never_priced(self):
        self.studio.settings.update({"monthly_budget_usd": 0})
        pid = self.studio.projects.create({"brief": SHORT_FILM})["id"]
        self.studio.explore(pid, {"models": IMAGE_MODELS})
        p = self.idle(pid)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(p["director_usage"]["cost_usd"], 0.0)
        self.assertEqual(p["director_usage"]["unpriced_calls"], 1)
        b = self.studio.settings.budget_state()
        self.assertEqual((b["spent_usd"], b["unpriced_calls"], b["calls"]), (0.0, 1, 1))
        self.assertFalse(self.studio.settings.public()["director_model_priced"])

    def test_with_a_budget_an_unknown_model_is_stopped_before_sending(self):
        pid = self.studio.projects.create({"brief": SHORT_FILM})["id"]
        self.studio.explore(pid, {"models": IMAGE_MODELS})
        p = self.idle(pid)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(p["last_error"]["reason"], "budget")
        self.assertIn("doesn't know what the director model claude-opus-9 costs", p["last_error"]["message"])
        est = self.studio.director_estimate(pid, {"step": "images"})
        self.assertFalse(est["priced"])
        self.assertIsNone(est["cost_usd"])
        self.assertFalse(est["budget"]["fits"])


# -- 3. the estimate -----------------------------------------------------------------------------
class EstimateTests(ClaudeCase):
    def test_first_image_round_includes_the_plan_and_the_review(self):
        self.studio.settings.update({"auto_review": True, "variations_per_model": 1})
        pid = self.studio.projects.create({"brief": SHORT_FILM})["id"]
        est = self.studio.director_estimate(pid, {"step": "images", "models": IMAGE_MODELS})
        self.assertEqual(self.fake.calls, [], "an estimate sends nothing")
        self.assertEqual([c["action"] for c in est["calls"]], ["plan_image_prompts", "review"])
        self.assertTrue(est["plan_look"])
        self.assertEqual(est["calls"][1]["images_per_call"], 2)
        self.assertEqual(est["provider"], "claude")
        self.assertEqual(est["model"], "claude-opus-5")
        total = sum(c["cost_usd"] for c in est["calls"])
        self.assertAlmostEqual(est["cost_usd"], round(total, 4), places=4)
        self.assertGreater(est["cost_usd"], 0.0)
        self.assertLess(est["cost_usd"], 1.0)
        self.assertTrue(est["budget"]["fits"])
        self.assertIn("monthly budget is left", est["message"])

    def test_whole_video_counts_every_shot(self):
        self.studio.settings.update({"auto_review": False})
        pid = self.studio.projects.create({"brief": {**SHORT_FILM, "duration_seconds": 30}})["id"]
        est = self.studio.director_estimate(pid, {"step": "video"})
        by = {c["action"]: c["count"] for c in est["calls"]}
        self.assertEqual(by, {"theme": 1, "plan_image_prompts": 1, "image_prompts": 9, "video_prompts": 10})  # 30 s / 3 s clips; the theme first
        self.assertEqual(est["total_calls"], 21)

    def test_estimate_for_a_video_not_made_yet_and_advert_copy(self):
        est = self.studio.director_estimate(None, {"step": "video", "brief": {
            "description": "a 9 second ad for cold brew", "video_type": "advert", "duration_seconds": 9}})
        actions = [c["action"] for c in est["calls"]]
        self.assertIn("ad_copy", actions)
        self.assertEqual(self.studio.projects.list(), [])

    def test_measured_averages_replace_the_typical_numbers(self):
        pid = self.studio.projects.create({"brief": SHORT_FILM})["id"]
        self.studio.explore(pid, {"models": IMAGE_MODELS})
        self.idle(pid)
        self.studio.start_images(pid, self.studio.projects.get(pid)["shots"][0]["id"], {"models": IMAGE_MODELS})
        self.idle(pid)
        est = self.studio.director_estimate(pid, {"step": "images", "models": IMAGE_MODELS})
        line = est["calls"][0]
        self.assertEqual((line["action"], line["basis"], line["output_tokens"]), ("image_prompts", "measured", 200))

    def test_clips_estimate_one_motion_call_per_image(self):
        s = self.studio
        pid = s.projects.create({"brief": SHORT_FILM})["id"]
        s.explore(pid, {"models": IMAGE_MODELS})
        self.idle(pid)
        while s.process_next():
            pass
        p = s.projects.get(pid)
        for c in p["shots"][0]["images"]:
            s.approve(pid, c["id"])
        est = s.director_estimate(pid, {"step": "clips", "models": ["ltxv_2b_distilled"]})
        self.assertEqual([(c["action"], c["count"], c["images_per_call"]) for c in est["calls"]], [("video_prompts", 2, 1)])

    def test_offline_director_is_free_and_bad_steps_are_refused(self):
        from studio.projects import ProjectError
        self.studio._director_override = None
        self.studio.settings.update({"director_provider": "offline"})
        est = self.studio.director_estimate(None, {"step": "video", "brief": SHORT_FILM})
        self.assertEqual((est["provider"], est["cost_usd"]), ("offline", 0.0))
        self.assertIn("free", est["message"])
        with self.assertRaises(ProjectError):
            self.studio.director_estimate(None, {"step": "everything"})

    def test_routes(self):
        srv = create_server("127.0.0.1", 0, self.tmp.name, studio=self.studio)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            pid = self.studio.projects.create({"brief": SHORT_FILM})["id"]
            with urllib.request.urlopen(f"{base}/api/projects/{pid}/director/estimate?step=images&models=juggernaut_xl") as r:
                est = json.load(r)
            self.assertEqual(est["calls"][0]["action"], "plan_image_prompts")
            req = urllib.request.Request(f"{base}/api/director/estimate", method="POST",
                                         data=json.dumps({"step": "video", "brief": SHORT_FILM}).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(json.load(r)["step"], "video")
            with urllib.request.urlopen(f"{base}/api/director/budget") as r:
                self.assertEqual(json.load(r)["monthly_budget_usd"], 20.0)
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(f"{base}/api/projects/{pid}/director/estimate?step=nope")
            self.assertEqual(e.exception.code, 400)
        finally:
            srv.shutdown()
            srv.server_close()


# -- 4. the monthly limit ------------------------------------------------------------------------
class BudgetTests(ClaudeCase):
    usage = (100_000, 20_000)   # $1.00 per call on claude-opus-5

    def test_a_call_that_would_pass_the_budget_is_stopped_before_sending(self):
        s = self.studio
        s.settings.update({"monthly_budget_usd": 1.05})
        pid = s.projects.create({"brief": SHORT_FILM})["id"]
        s.explore(pid, {"models": IMAGE_MODELS})
        p = self.idle(pid)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertIsNone(p["last_error"])
        self.assertAlmostEqual(s.settings.budget_state()["spent_usd"], 1.0)
        # $0.05 left; the next call (image prompts) is estimated at about $0.09: stopped, nothing sent.
        s.start_images(pid, p["shots"][0]["id"], {"models": IMAGE_MODELS})
        p = self.idle(pid)
        self.assertEqual(len(self.fake.calls), 1, "nothing was sent")
        err = p["last_error"]
        self.assertEqual(err["reason"], "budget")
        self.assertIn("Stopped before asking the director", err["message"])
        self.assertIn("$1.05 monthly budget", err["message"])
        self.assertIn("$0.05 of your", err["message"])
        self.assertIn("Nothing was sent or charged", err["message"])
        self.assertAlmostEqual(s.settings.budget_state()["spent_usd"], 1.0)
        self.assertEqual(len(p["shots"][0]["images"]), 2, "no new images were queued")
        est = s.director_estimate(pid, {"step": "images", "models": IMAGE_MODELS})
        self.assertFalse(est["budget"]["fits"])
        self.assertIn("monthly budget is left", est["message"])
        # Raising the budget lets it through.
        s.settings.update({"monthly_budget_usd": 5})
        s.start_images(pid, p["shots"][0]["id"], {"models": IMAGE_MODELS})
        self.idle(pid)
        self.assertEqual(len(self.fake.calls), 2)

    def test_no_limit_when_the_budget_is_zero(self):
        self.studio.settings.update({"monthly_budget_usd": 0})
        self.studio.settings.usage["month_cost_usd"] = 999.0
        self.studio.settings.usage["month"] = datetime.now().strftime("%Y-%m")
        pid = self.studio.projects.create({"brief": SHORT_FILM})["id"]
        self.studio.explore(pid, {"models": IMAGE_MODELS})
        p = self.idle(pid)
        self.assertIsNone(p["last_error"])
        self.assertEqual(len(self.fake.calls), 1)


class BudgetWorstCaseTests(ClaudeCase):
    usage = (100_000, 20_000)   # the real call: $1.00 on claude-opus-5, far above the typical ~$0.13

    def test_the_most_a_call_can_cost_is_held_not_the_typical_cost(self):
        s = self.studio
        s.settings.update({"monthly_budget_usd": 1.0})
        s.settings.usage.update({"month": datetime.now().strftime("%Y-%m"), "month_cost_usd": 0.8})
        pid = s.projects.create({"brief": SHORT_FILM})["id"]
        est = s.director_estimate(pid, {"step": "images", "models": IMAGE_MODELS})
        typical = est["cost_usd"]
        self.assertLess(typical, 0.2, "the typical estimate alone would fit the $0.20 left")
        self.assertGreater(est["max_call_cost_usd"], 0.2)
        self.assertFalse(est["budget"]["fits"])
        s.explore(pid, {"models": IMAGE_MODELS})
        p = self.idle(pid)
        self.assertEqual(self.fake.calls, [], "stopped before sending: the $1.00 answer would pass the limit")
        msg = p["last_error"]["message"]
        self.assertEqual(p["last_error"]["reason"], "budget")
        self.assertIn(f"usually costs about ${typical:.2f}", msg)
        self.assertRegex(msg, r"could cost up to \$0\.[4-9]\d")
        self.assertIn("$0.20 of your $1.00 monthly budget is left", msg)
        self.assertAlmostEqual(s.settings.budget_state()["spent_usd"], 0.8)
        self.assertEqual(s.settings.budget_state()["in_progress_usd"], 0.0)

    def test_reserve_holds_the_most_and_explains_it(self):
        st = self.studio.settings
        st.update({"monthly_budget_usd": 1.0})
        with self.assertRaises(BudgetError) as e:
            st.reserve(0.1, "claude-opus-5", "image_prompts", max_usd=1.2)
        self.assertIn("usually costs about $0.10, but a long answer could cost up to $1.20", str(e.exception))
        hold = st.reserve(0.1, "claude-opus-5", "image_prompts", max_usd=0.7)
        self.assertEqual(hold, 0.7)
        with self.assertRaises(BudgetError):   # 0.7 held + 0.4 > 1.0
            st.reserve(0.1, "claude-opus-5", "review", max_usd=0.4)
        st.settle(hold, 0.15, {"action": "image_prompts", "model": "claude-opus-5", "effort": "high",
                               "input_tokens": 1000, "output_tokens": 300, "priced": True})
        self.assertEqual(st.budget_state()["spent_usd"], 0.15)


class UnpricedFallbackTests(ClaudeCase):
    served = "claude-fallback-unpriced-1"

    def test_an_unpriced_fallback_counts_the_amount_held(self):
        s = self.studio
        s.settings.update({"monthly_budget_usd": 20})
        self.assertIsNone(model_price(self.served))
        pid = s.projects.create({"brief": SHORT_FILM})["id"]
        s.explore(pid, {"models": IMAGE_MODELS})
        p = self.idle(pid)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertIsNone(p["last_error"])
        kw = self.fake.calls[0]
        inp = D.estimate_tokens("plan_image_prompts", "high", 0, text_chars=len(text_of(kw)))[0]
        held = call_cost(self.model, inp, D.DIRECTOR_MAX_TOKENS)
        b = s.settings.budget_state()
        self.assertGreater(b["spent_usd"], 0.3, "the reserved amount is counted, not nothing")
        self.assertAlmostEqual(b["spent_usd"], held, places=4)
        self.assertEqual(b["unpriced_calls"], 1)
        self.assertEqual(b["in_progress_usd"], 0.0)
        self.assertAlmostEqual(p["director_usage"]["cost_usd"], held, places=4)
        self.assertEqual(p["director_usage"]["unpriced_calls"], 1)
        # Measured averages are saved under the model that was asked for, so the estimate finds them.
        self.assertIsNotNone(s.settings.director_stat(self.model, "plan_image_prompts", "high"))
        self.assertIsNone(s.settings.director_stat(self.served, "plan_image_prompts", "high"))


class MeasuredUnderAskedModelTests(ClaudeCase):
    served = "claude-sonnet-5"   # a priced fallback answered

    def test_the_estimate_finds_averages_when_a_fallback_answered(self):
        s = self.studio
        pid = s.projects.create({"brief": SHORT_FILM})["id"]
        s.explore(pid, {"models": IMAGE_MODELS})
        self.idle(pid)
        s.start_images(pid, s.projects.get(pid)["shots"][0]["id"], {"models": IMAGE_MODELS})
        self.idle(pid)
        line = s.director_estimate(pid, {"step": "images", "models": IMAGE_MODELS})["calls"][0]
        self.assertEqual((line["basis"], line["output_tokens"]), ("measured", 200))


class PersonsChoicesWinTests(ClaudeCase):
    def test_a_partly_filled_concept_keeps_the_persons_palette(self):
        s = self.studio
        pid = s.projects.create({"brief": SHORT_FILM})["id"]
        p = s.add_custom_concept(pid, {"title": "Lighthouse", "logline": SHORT_FILM["description"],
                                       "palette": ["coral", "teal"],
                                       "shots": [{"description": SHORT_FILM["description"], "camera": ""}]})
        p = s.select_concept(pid, p["concepts"][-1]["id"])
        s.start_images(pid, p["shots"][0]["id"], {"models": IMAGE_MODELS})
        p = self.idle(pid)
        c = next(c for c in p["concepts"] if c["id"] == p["concept_id"])
        self.assertEqual(c["palette"], ["coral", "teal"], "the person's palette wins over the director's")
        self.assertEqual(c["look"]["palette"], ["coral", "teal"])
        self.assertEqual(c["mood"], "lonely but hopeful", "the director fills the gaps")
        self.assertEqual(c["setting"], "a lighthouse on a rocky island")
        self.assertIn("coral, teal", text_of(self.fake.calls[0]))

    def test_fill_look_lays_the_concept_over_the_directors_look(self):
        look = {"visual_style": "film", "palette": ["slate"], "mood": "lonely", "setting": "", "idea": "x"}
        out = D.fill_look(look, SHORT_FILM, {"palette": ["coral"], "mood": "", "setting": "a harbour"})
        self.assertEqual(out["palette"], ["coral"])
        self.assertEqual(out["mood"], "lonely")
        self.assertEqual(out["setting"], "a harbour")
        self.assertEqual(out["visual_style"], "film")


class EstimateReferenceTests(ClaudeCase):
    def test_only_reference_images_that_are_sent_are_counted(self):
        s = self.studio
        from studio import media
        png = media.placeholder_png(32, 18, 1)
        up = s.refs.add_upload(png, "a.png", "image/png", role="subject")
        gone = s.refs.add_upload(png, "b.png", "image/png", role="style")
        s.refs.path_for(gone).unlink()
        link = s.refs.add_link("https://vimeo.com/123", role="motion")
        brief = {**SHORT_FILM, "reference_ids": [up.id, gone.id, link.id]}
        pid = s.projects.create({"brief": brief})["id"]
        est = s.director_estimate(pid, {"step": "images", "models": IMAGE_MODELS})
        self.assertEqual(est["calls"][0]["images_per_call"], 1)
        s.explore(pid, {"models": IMAGE_MODELS})
        self.idle(pid)
        sent = sum(b.get("type") == "image" for b in self.fake.calls[0]["messages"][0]["content"])
        self.assertEqual(sent, 1)


class BudgetSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Settings(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reserve_and_settle(self):
        self.s.update({"monthly_budget_usd": 1.0})
        hold = self.s.reserve(0.6, "claude-opus-5", "image_prompts")
        with self.assertRaises(BudgetError):  # 0.6 held + 0.6 > 1.0: calls running at once count too
            self.s.reserve(0.6, "claude-opus-5", "review")
        self.s.settle(hold, 0.5, {"action": "image_prompts", "model": "claude-opus-5", "effort": "high",
                                  "input_tokens": 1000, "output_tokens": 300})
        state = self.s.budget_state()
        self.assertEqual((state["spent_usd"], state["in_progress_usd"], state["remaining_usd"]), (0.5, 0.0, 0.5))
        self.s.settle(self.s.reserve(0.2), None, None)  # a failed call: hold dropped, nothing counted
        self.assertEqual(self.s.budget_state()["spent_usd"], 0.5)
        self.assertEqual(self.s.director_stat("claude-opus-5", "image_prompts", "high")["avg_output"], 300)
        # Saved, and read back by a new Settings.
        again = Settings(self.tmp.name)
        self.assertEqual(again.budget_state()["spent_usd"], 0.5)
        self.assertEqual(again.director_stat("claude-opus-5", "image_prompts", "high")["calls"], 1)

    def test_a_new_month_starts_from_zero(self):
        self.s.update({"monthly_budget_usd": 1.0})
        self.s.clock = lambda: datetime(2027, 1, 31, 23, 0)
        self.s.settle(self.s.reserve(0.9), 0.9, {})
        with self.assertRaises(BudgetError):
            self.s.reserve(0.2)
        self.s.clock = lambda: datetime(2027, 2, 1, 8, 0)
        self.assertEqual(self.s.budget_state()["spent_usd"], 0.0)
        self.assertEqual(self.s.budget_state()["month"], "2027-02")
        self.s.reserve(0.2)
        self.assertAlmostEqual(self.s.usage["cost_usd"], 0.9, "the all-time total is kept")

    def test_budget_is_validated(self):
        for bad in (-1, "lots", True, 10 ** 9):
            with self.assertRaises(SettingsError):
                self.s.update({"monthly_budget_usd": bad})
        self.assertEqual(self.s.update({"monthly_budget_usd": "12.5"})["monthly_budget_usd"], 12.5)
        pub = self.s.public()
        self.assertEqual(pub["director_budget"]["monthly_budget_usd"], 12.5)
        self.assertTrue(pub["director_model_priced"])


if __name__ == "__main__":
    unittest.main()
