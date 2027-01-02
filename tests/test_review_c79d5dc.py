"""Review of c79d5dc (task 06f): people words, the scene review, stale marks, Undo of a reject, "Ask for a
change" on a thing's picture, the estimate's two models, duplicate thing checks, and the bar as the place."""
import unittest

from studio import media
from studio import things as T
from studio.projects import clean_brief
from tests.test_clip_rounds import wait_until
from tests.test_things_06f import Base, BEER


class PeopleWordsTests(unittest.TestCase):
    def test_machines_and_clubs_are_not_people(self):
        for name in ("Record player", "DVD player", "The CD player", "Golf driver", "Printer driver", "Web host"):
            self.assertNotEqual(T.guess_kind(name), "person", name)
        for name in ("The taxi driver", "A rider", "Football player", "The host", "Piano player", "The bus driver"):
            self.assertEqual(T.guess_kind(name), "person", name)

    def test_a_record_player_idea_has_no_person(self):
        plan = T.offline_plan(clean_brief({"description": "A record player spinning a vinyl on a table"}))
        self.assertNotIn("person", [x["kind"] for x in plan["things"]])


class PlaceFromTheIdeaTests(unittest.TestCase):
    def test_the_bar_is_the_place_when_the_idea_names_it(self):
        plan = T.offline_plan(clean_brief({**BEER, "description": "An advert of someone drinking a bottle of beer at the bar"}))
        kinds = {x["kind"]: x["name"] for x in plan["things"]}
        self.assertEqual(kinds.get("place"), "The bar")
        self.assertEqual(kinds.get("object"), "Bottle of beer")
        self.assertEqual(plan["scene"], "An advert of someone drinking a bottle of beer at the bar", "said once, not twice")

    def test_no_place_is_made_up_and_the_fox_stays_one_thing(self):
        plan = T.offline_plan(clean_brief(BEER))
        self.assertNotIn("place", [x["kind"] for x in plan["things"]])
        fox = T.offline_plan(clean_brief({"description": "A red fox exploring a snowy town"}))
        self.assertTrue(fox["single"])
        choc = T.offline_plan(clean_brief({"description": "Someone eating a chocolate bar on the sofa"}))
        self.assertNotIn("place", [x["kind"] for x in choc["things"]], "a chocolate bar is not a place")

    def test_the_persons_setting_still_wins(self):
        plan = T.offline_plan(clean_brief({**BEER, "description": "someone drinking a bottle of beer at the bar",
                                           "setting": "a quiet beach at sunset"}))
        self.assertEqual([x["name"] for x in plan["things"] if x["kind"] == "place"], ["A quiet beach at sunset"])


class StaleTests(Base):
    def approved(self):
        pid, p = self.planned()
        self.s.start_thing_pictures(pid)
        self.drain()
        p = self.s.projects.get(pid)
        for t in p["things"]["items"]:
            c = next(c for c in p["things"]["images"] if c["thing_id"] == t["id"])
            self.s.approve_thing(pid, t["id"], c["id"])
        return pid, self.s.projects.get(pid)

    def test_own_photo_from_an_older_project_is_not_marked_stale(self):
        pid, p = self.planned()
        bottle = next(x for x in p["things"]["items"] if x["kind"] == "object")
        ref = self.s.refs.add_upload(media.placeholder_png(64, 96, 7), "bottle.png", "image/png")
        self.s.thing_photo(pid, bottle["id"], ref.id)
        # Made before approved_upload was kept:
        self.s.projects.mutate(pid, lambda p: next(x for x in p["things"]["items"] if x["id"] == bottle["id"]).pop("approved_upload"))
        items = [{"id": x["id"], "name": x["name"] + " (new)"} for x in self.s.projects.get(pid)["things"]["items"]]
        p = self.s.update_things(pid, {"things": items})
        self.assertFalse(next(x for x in p["things"]["items"] if x["id"] == bottle["id"]).get("stale"))

    def test_undo_of_a_reject_restores_stale(self):
        pid, p = self.approved()
        t0 = p["things"]["items"][0]
        items = [{"id": x["id"], "name": x["name"] + (" (new)" if x["id"] == t0["id"] else "")} for x in p["things"]["items"]]
        p = self.s.update_things(pid, {"things": items})
        self.assertTrue(p["things"]["items"][0].get("stale"))
        p = self.s.reject(pid, t0["approved_id"])
        self.assertFalse(p["things"]["items"][0].get("stale"))
        p = self.s.reject(pid, t0["approved_id"], rejected=False)
        self.assertEqual(p["things"]["items"][0]["approved_id"], t0["approved_id"])
        self.assertTrue(p["things"]["items"][0].get("stale"), "Undo gives back the approval and the warning")


class AskForAChangeTests(Base):
    def test_feedback_on_a_thing_picture_makes_one_new_picture_of_that_thing(self):
        pid, p = self.planned()
        self.s.start_thing_pictures(pid)
        self.drain()
        p = self.s.projects.get(pid)
        c = p["things"]["images"][0]
        self.s.regenerate(pid, c["id"], {"feedback": "make the label green"})
        wait_until(lambda: not self.s.projects.get(pid)["busy"])
        p = self.s.projects.get(pid)
        new = [x for x in p["things"]["images"] if x.get("parent_id") == c["id"]]
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["thing_id"], c["thing_id"])
        self.assertEqual(new[0]["feedback"], "make the label green")
        self.assertIn("make the label green", new[0]["prompt"])
        self.assertEqual(new[0]["prompt"].count("make the label green"), 1)


class EstimateModelsTests(Base):
    models = ["juggernaut_xl", "flux2_klein_4b", "dreamshaper_xl_lightning", "realvis_xl"]

    def test_the_estimate_uses_the_models_the_server_picks(self):
        pid, p = self.planned()
        ticked = ["realvis_xl", "juggernaut_xl", "flux2_klein_4b", "dreamshaper_xl_lightning"]
        plan = self.s.thing_plan(pid, ticked)
        # Task 06g: every ticked model is used (it used to keep only two).
        self.assertEqual(sorted(plan["model_ids"]), sorted(ticked))
        self.assertEqual(plan["picture_count"], len(plan["model_ids"]) * plan["to_make"])
        p = self.s.start_thing_pictures(pid, {"models": ticked})
        made = sorted({c["model_id"] for c in p["things"]["images"]})
        self.assertEqual(made, sorted(plan["model_ids"]))
        self.assertEqual(len(p["things"]["images"]), plan["picture_count"])


class SceneReviewScopeTests(Base):
    def test_only_scene_pictures_are_checked_once_per_thing(self):
        pid, p = self.planned()
        self.s.start_thing_pictures(pid)
        self.drain()
        p = self.s.projects.get(pid)
        for t in p["things"]["items"]:
            c = next(c for c in p["things"]["images"] if c["thing_id"] == t["id"])
            self.s.approve_thing(pid, t["id"], c["id"])
        self.s.start_scenes(pid, {"count": 2})
        self.drain()
        p = self.s.projects.get(pid)
        shot = p["shots"][0]
        # an older whole-idea picture in the same shot
        ref = self.s.refs.add_upload(media.placeholder_png(64, 96, 9), "old.png", "image/png")
        p = self.s.add_own_image(pid, shot["id"], ref.id)
        old = next(c for c in p["shots"][0]["images"] if not c.get("scene"))
        items = p["things"]["items"]
        seen = {}

        class Reviewer:
            name = "claude_cli"

            def review(self, brief, refs, concept, s, cands, kind="image", things=None):
                ids = [c[0] for c in cands]
                seen["ids"] = ids
                checks = [{"candidate_id": i, "thing_id": items[1]["id"], "matches": False, "problem": "Green label."}
                          for i in ids] * 2   # each check twice
                checks.append({"candidate_id": old["id"], "thing_id": items[0]["id"], "matches": False, "problem": "x"})
                return {"reviews": [{"candidate_id": i, "score": 7, "strengths": "", "issues": ""} for i in ids + [old["id"]]],
                        "pick_id": ids[0], "summary": "ok", "thing_checks": checks}
        self.s.director = lambda *a, **k: Reviewer()
        self.s.review(pid, shot["id"], "image")
        wait_until(lambda: not self.s.projects.get(pid)["busy"])
        self.assertNotIn(old["id"], seen["ids"], "the older picture isn't a scene")
        imgs = self.s.projects.get(pid)["shots"][0]["images"]
        for c in imgs:
            lines = (c.get("review") or {}).get("things") or []
            if c["id"] == old["id"]:
                self.assertEqual(lines, [])
            elif c.get("scene") and c["id"] in seen["ids"]:
                self.assertEqual(len(lines), 1, "one line per thing, not two")


if __name__ == "__main__":
    unittest.main()
