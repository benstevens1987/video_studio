"""Task 06f: work out every image an idea needs (a person and a bottle of beer), a picture of each thing in
its own group, the person's own photo, a missing combining model, combining them into scenes, and the same
things in every later shot of the whole-video build."""
import tempfile
import unittest
from pathlib import Path

from studio import things as T
from studio.comfy import MockComfy
from studio.director import THINGS_SCHEMA, brief_text, PromptDirector
from studio.models import ModelRegistry
from studio.pipeline import Studio
from studio.projects import ProjectError, clean_brief, find_candidate
from studio import media
from tests.test_build import Base as BuildBase, VIDEO_MODELS
from tests.test_clip_rounds import offline_data_dir, wait_until

BEER = {"description": "I want an advert showing someone drinking a bottle of beer.", "video_type": "advert"}
FOX = {"description": "A red fox exploring a snowy town", "video_type": "short_film"}
REG = ModelRegistry()


def studio_with(tmp, models=None):
    files = None
    if models is not None:
        files = {f["folder"]: set() for f in REG.all_files()}
        for f in REG.all_files(set(models)):
            files[f["folder"]].add(f["name"])
        files["_nodes"] = {"UnetLoaderGGUF"}
    s = Studio(tmp, backend=MockComfy(delay=0.0, installed=files), start_worker=False)
    s.settings.update({"auto_review": False, "variations_per_model": 1})
    return s


class Base(unittest.TestCase):
    models = ["juggernaut_xl", "flux2_klein_4b"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        offline_data_dir(self.tmp.name)
        self.s = studio_with(self.tmp.name, self.models)
        self.addCleanup(self.s.stop)

    def planned(self, brief=BEER):
        pid = self.s.projects.create({"brief": brief})["id"]
        self.s.plan_things(pid)
        wait_until(lambda: not self.s.projects.get(pid)["busy"])
        return pid, self.s.projects.get(pid)

    def drain(self):
        while self.s.process_next():
            pass


class PlanTests(Base):
    def test_beer_advert_is_a_person_and_a_bottle(self):
        pid, p = self.planned()
        t = p["things"]
        self.assertEqual(t["status"], "planned")
        kinds = [x["kind"] for x in t["items"]]
        self.assertEqual(sorted(kinds), ["object", "person"])
        bottle = next(x for x in t["items"] if x["kind"] == "object")
        self.assertIn("bottle", bottle["name"].lower())
        self.assertIn("plain label", bottle["description"], "no real brand unless the person names it")
        self.assertIn("drinking", t["scene"])

    def test_fox_is_one_thing_with_no_extra_step(self):
        pid, p = self.planned(FOX)
        self.assertEqual(p["things"]["status"], "single")
        self.assertEqual(len(p["things"]["items"]), 1)

    def test_the_persons_words_win_and_setting_adds_the_place(self):
        brief = {**BEER, "must_show": ["Kestrel Lager bottle"], "setting": "a busy pub at night"}
        plan = T.offline_plan(clean_brief(brief))
        names = [x["name"] for x in plan["things"]]
        self.assertEqual(names[0], "Kestrel Lager bottle")
        self.assertIn("place", [x["kind"] for x in plan["things"]])
        self.assertEqual(len([x for x in plan["things"] if "bottle" in x["name"].lower()]), 1)
        # a director that forgets what the person named still gets it on the list
        merged = T.clean_plan({"things": [{"name": "A man", "description": "a man", "why": "", "kind": "person",
                                           "shots": [0]}], "scene": "x"}, clean_brief(brief))
        self.assertIn("Kestrel Lager bottle", [x["name"] for x in merged["things"]])

    def test_brief_fields_reach_every_director_call(self):
        b = clean_brief({**BEER, "must_show": "a person, a bottle", "setting": "a bar", "what_happens": "a sip",
                         "closing_message": "Cheers"})
        self.assertEqual(b["must_show"], ["a person", "a bottle"])
        text = brief_text(b)
        for w in ("a person; a bottle", "Setting: a bar", "What happens: a sip", "Closing message: Cheers"):
            self.assertIn(w, text)

    def test_director_schema_is_strict(self):
        item = THINGS_SCHEMA["properties"]["things"]["items"]
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(set(item["required"]), {"name", "description", "why", "kind", "shots"})
        sent = {}

        class D(PromptDirector):
            def _call(self, action, content, schema, effort=None, max_tokens=0):
                sent.update(action=action, schema=schema)
                return {"things": [], "scene": ""}
        D().plan_things(clean_brief(BEER), [], [])
        self.assertEqual(sent["action"], "things_plan")
        self.assertIs(sent["schema"], THINGS_SCHEMA)

    def test_estimate_counts_the_plan_call(self):
        pid = self.s.projects.create({"brief": BEER})["id"]
        est = self.s.director_estimate(pid, {"step": "images"})
        self.assertIn("things_plan", [c.get("action") for c in est.get("calls", [])] or str(est))


class ListTests(Base):
    def test_edit_the_list(self):
        pid, p = self.planned()
        items = p["things"]["items"]
        edit = [{"id": items[0]["id"], "name": "The drinker", "description": "a woman in her thirties, denim jacket"},
                {"name": "The bar", "description": "a wooden bar", "kind": "place"}]
        p = self.s.update_things(pid, {"things": edit})
        names = [x["name"] for x in p["things"]["items"]]
        self.assertEqual(names, ["The drinker", "The bar"])
        self.assertEqual(p["things"]["items"][0]["id"], items[0]["id"])
        self.assertEqual(p["things"]["items"][0]["by"], "person")
        p = self.s.update_things(pid, {"things": edit[:1]})
        self.assertEqual(p["things"]["status"], "single", "one thing left: no list and no scenes")
        with self.assertRaises(ProjectError):
            self.s.update_things(pid, {"things": []})

    def test_pictures_per_thing_in_their_own_groups(self):
        pid, p = self.planned()
        plan = self.s.thing_plan(pid)
        self.assertEqual(plan["picture_count"], 2 * len(plan["model_ids"]))
        p = self.s.start_thing_pictures(pid)
        self.drain()
        p = self.s.projects.get(pid)
        groups = {}
        for c in p["things"]["images"]:
            groups.setdefault(c["thing_id"], []).append(c)
        self.assertEqual(set(groups), {x["id"] for x in p["things"]["items"]})
        for c in p["things"]["images"]:
            self.assertEqual(c["status"], "done")
            self.assertIn("plain even light grey", c["prompt"])
        person = next(x for x in p["things"]["items"] if x["kind"] == "person")
        self.assertIn("clearly adult", groups[person["id"]][0]["prompt"], "alcohol: clearly adults")
        self.assertEqual(p["shots"][0]["images"], [], "thing pictures are not the shot's images")
        # try again for one thing only
        other = next(x for x in p["things"]["items"] if x["kind"] != "person")
        p = self.s.start_thing_pictures(pid, {"thing_id": other["id"]})
        queued = [c for c in p["things"]["images"] if c["status"] == "queued"]
        self.assertTrue(queued and all(c["thing_id"] == other["id"] for c in queued))

    def test_own_photo_is_approved_and_no_pictures_are_made_for_it(self):
        pid, p = self.planned()
        bottle = next(x for x in p["things"]["items"] if x["kind"] == "object")
        ref = self.s.refs.add_upload(media.placeholder_png(64, 96, 7), "bottle.png", "image/png")
        p = self.s.thing_photo(pid, bottle["id"], ref.id)
        bottle = next(x for x in p["things"]["items"] if x["id"] == bottle["id"])
        self.assertTrue(bottle["approved_id"])
        _, c = find_candidate(p, bottle["approved_id"])
        self.assertEqual((c["source"], c["approval"]), ("upload", "approved"))
        plan = self.s.thing_plan(pid)
        self.assertEqual(plan["to_make"], 1)
        p = self.s.start_thing_pictures(pid)
        self.assertFalse([c for c in p["things"]["images"] if c["thing_id"] == bottle["id"] and c["source"] != "upload"])
        # replace it with another photo: the new one is the choice
        ref2 = self.s.refs.add_upload(media.placeholder_png(64, 96, 8), "bottle2.png", "image/png")
        p = self.s.thing_photo(pid, bottle["id"], ref2.id)
        chosen = [c for c in p["things"]["images"] if c["thing_id"] == bottle["id"] and c["approval"] == "approved"]
        self.assertEqual(len(chosen), 1)


class MissingCombinerTests(Base):
    models = ["juggernaut_xl", "realvisxl_v5"]

    def test_says_so_before_any_picture_and_offers_the_whole_scene(self):
        pid, p = self.planned()
        st = self.s.combine_status()
        self.assertFalse(st["available"])
        self.assertIn("GB", st["message"])
        self.assertIn("--download", st["message"])
        with self.assertRaises(ProjectError):
            self.s.start_thing_pictures(pid)
        self.assertEqual(self.s.projects.get(pid)["things"]["images"], [], "no separate pictures that can't be used")
        p = self.s.whole_scene(pid)
        self.assertEqual(p["things"]["status"], "whole_scene")
        desc = p["shots"][0]["description"].lower()
        self.assertIn("bottle", desc)
        self.assertIn("drinker", desc)


class CombineTests(Base):
    def approve_all(self, pid):
        self.s.start_thing_pictures(pid)
        self.drain()
        p = self.s.projects.get(pid)
        for t in p["things"]["items"]:
            c = next(c for c in p["things"]["images"] if c["thing_id"] == t["id"])
            self.s.approve_thing(pid, t["id"], c["id"])
        return self.s.projects.get(pid)

    def test_scenes_need_every_thing_approved_then_use_their_pictures(self):
        pid, p = self.planned()
        self.s.start_thing_pictures(pid)
        self.drain()
        p = self.s.projects.get(pid)
        first = p["things"]["items"][0]
        c = next(c for c in p["things"]["images"] if c["thing_id"] == first["id"])
        self.s.approve_thing(pid, first["id"], c["id"])
        with self.assertRaises(ProjectError):
            self.s.start_scenes(pid)      # the other thing isn't approved yet; it doesn't hold this one up
        p = self.approve_all(pid)
        p = self.s.start_scenes(pid)
        scenes = [c for c in p["shots"][0]["images"] if c.get("scene")]
        self.assertEqual(len(scenes), 2)
        ids = {t["approved_id"] for t in p["things"]["items"]}
        self.assertEqual(set(scenes[0]["reference_image_ids"]), ids)
        self.assertEqual(scenes[0]["model_id"], "flux2_klein_4b")
        self.assertIn("Use the reference pictures exactly", scenes[0]["prompt"])
        self.drain()
        sc = self.s.projects.get(pid)["shots"][0]["images"][0]
        self.assertEqual(sc["status"], "done")
        self.s.approve(pid, sc["id"])     # scenes are approved as images are today

    def test_combine_graph_gets_both_pictures(self):
        seen = []
        orig = self.s.backend.run

        def run(graph, *a, **k):
            seen.append([n["class_type"] for n in graph.values()])
            return orig(graph, *a, **k)
        self.s.backend.run = run
        pid, _ = self.planned()
        self.approve_all(pid)
        seen.clear()
        self.s.start_scenes(pid, {"count": 1})
        self.drain()
        self.assertEqual(seen[0].count("LoadImage"), 2)
        self.assertEqual(seen[0].count("ReferenceLatent"), 4)

    def test_more_things_than_pictures_leaves_the_place_to_the_words(self):
        items = [{"name": "The drinker", "kind": "person"}, {"name": "The bar", "kind": "place"},
                 {"name": "Bottle", "kind": "object"}]
        pictured, worded = T.combine_split(items, 2)
        self.assertEqual([x["name"] for x in worded], ["The bar"])


class BuildThingsTests(BuildBase):
    def test_the_same_things_in_every_later_shot(self):
        s = self.studio
        s.settings.update({"auto_review": False})
        pid = s.projects.create({"brief": {**BEER, "duration_seconds": 12}})["id"]
        s.plan_things(pid)
        self.idle(pid)
        s.start_thing_pictures(pid, {"models": ["flux2_klein_4b"]})
        self.drain()
        p = s.projects.get(pid)
        for t in p["things"]["items"]:
            c = next(c for c in p["things"]["images"] if c["thing_id"] == t["id"])
            s.approve_thing(pid, t["id"], c["id"])
        s.start_scenes(pid, {"count": 1})
        self.drain()
        s.approve(pid, s.projects.get(pid)["shots"][0]["images"][0]["id"])
        s.start_clips(pid, {"models": VIDEO_MODELS, "clips_per_image": 1})
        self.idle(pid)
        self.drain()
        s.approve(pid, s.projects.get(pid)["shots"][0]["videos"][0]["id"])
        s.propose_theme(pid)
        self.idle(pid)
        s.update_theme(pid, {"image_model": "flux2_klein_4b"})
        p = s.approve_theme(pid)
        later = p["shots"][1:]
        self.assertTrue(later)
        ids = {t["id"] for t in p["things"]["items"]}
        for sh in later:
            self.assertTrue(set(sh["things"]) <= ids and sh["things"], "each shot says which things are in it")
        # the person can change it
        s.update_shot(pid, later[0]["id"], {"things": [p["things"]["items"][0]["id"]]})
        s.start_build(pid, {})
        p = self.run_build(pid)
        approved = {t["id"]: t["approved_id"] for t in p["things"]["items"]}
        for sh in p["shots"][1:]:
            img = next(c for c in sh["images"] if c.get("build_id"))
            want = [approved[i] for i in sh["things"]]
            self.assertEqual(img.get("reference_image_ids"), want, sh["index"])


if __name__ == "__main__":
    unittest.main()
