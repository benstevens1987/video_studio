"""Review findings of pull request 15 (task 06f): the plan's "planning" status on every path, rejecting an
approved thing picture, offline names, editing a thing after approval, own photos in the build, every
reference slot, retried scenes, the logo in the negative prompt and the full list."""
import threading
import unittest

from studio import things as T
from studio import media
from studio.director import DirectorError
from studio.pipeline import Studio
from studio.comfy import MockComfy
from studio.projects import ProjectError, find_candidate
from tests.test_things_06f import Base, BEER, studio_with
from tests.test_clip_rounds import wait_until


class PlanningStatusTests(Base):
    def test_busy_director_resets_planning(self):
        pid = self.s.projects.create({"brief": BEER})["id"]
        self.s.plan_things(pid)          # builds the hero shot first
        wait_until(lambda: not self.s.projects.get(pid)["busy"])
        self.s.projects.mutate(pid, lambda p: p.update(busy={"action": "x", "message": "other work"}), persist=False)
        with self.assertRaises(ProjectError):
            self.s.plan_things(pid)
        p = self.s.projects.get(pid)
        self.assertEqual(p["things"]["status"], "planned")
        self.s.projects.mutate(pid, lambda p: p.update(busy=None), persist=False)
        self.s.update_things(pid, {"things": [{"name": "A glass"}, {"name": "The drinker"}]})   # can edit again

    def test_busy_before_any_plan_gives_unread(self):
        pid = self.s.projects.create({"brief": BEER})["id"]
        self.s._ensure_hero(pid)
        self.s.projects.mutate(pid, lambda p: p.update(busy={"action": "x", "message": "other work"}), persist=False)
        with self.assertRaises(ProjectError):
            self.s.plan_things(pid)
        self.assertEqual(self.s.projects.get(pid)["things"]["status"], "unread")

    def test_cancelled_call_resets_planning(self):
        gate = threading.Event()

        class Slow:
            name = "claude_cli"
            cancel_event = None

            def plan_things(self, *a, **k):
                gate.wait(5)
                e = DirectorError("stopped")
                e.reason = "cancelled"
                raise e
        pid = self.s.projects.create({"brief": BEER})["id"]
        self.s.director = lambda *a, **k: Slow()
        self.s.plan_things(pid)
        self.assertEqual(self.s.projects.get(pid)["things"]["status"], "planning")
        gate.set()
        wait_until(lambda: self.s.projects.get(pid)["things"]["status"] != "planning")
        self.assertEqual(self.s.projects.get(pid)["things"]["status"], "unread")

    def test_restart_resets_planning(self):
        pid = self.s.projects.create({"brief": BEER})["id"]
        self.s.plan_things(pid)
        wait_until(lambda: not self.s.projects.get(pid)["busy"])

        def stuck(p):
            p["things"]["status"] = "planning"
            p["busy"] = {"action": "things_plan", "message": "Reading your idea"}
        self.s.projects.mutate(pid, stuck)
        self.s.stop()
        s2 = Studio(self.tmp.name, backend=MockComfy(delay=0.0), start_worker=False)
        self.addCleanup(s2.stop)
        self.assertEqual(s2.projects.get(pid)["things"]["status"], "planned")


class RejectTests(Base):
    def test_rejecting_the_approved_picture_clears_it_and_undo_gives_it_back(self):
        pid, p = self.planned()
        self.s.start_thing_pictures(pid)
        self.drain()
        p = self.s.projects.get(pid)
        for t in p["things"]["items"]:
            c = next(c for c in p["things"]["images"] if c["thing_id"] == t["id"])
            self.s.approve_thing(pid, t["id"], c["id"])
        p = self.s.projects.get(pid)
        t0 = p["things"]["items"][0]
        p = self.s.reject(pid, t0["approved_id"])
        self.assertIsNone(p["things"]["items"][0]["approved_id"])
        with self.assertRaises(ProjectError):
            self.s.start_scenes(pid)               # scenes never use a rejected picture
        self.assertNotIn(t0["id"], [x["id"] for x in self.s.approved_things(p)])
        p = self.s.reject(pid, t0["approved_id"], rejected=False)
        self.assertEqual(p["things"]["items"][0]["approved_id"], t0["approved_id"])

    def test_build_skips_a_rejected_picture(self):
        pid, p = self.planned()
        ref = self.s.refs.add_upload(media.placeholder_png(64, 96, 7), "bottle.png", "image/png")
        for t in p["things"]["items"]:
            self.s.thing_photo(pid, t["id"], ref.id)
        p = self.s.projects.get(pid)
        self.assertEqual(len(self.s.approved_things(p)), 2, "own photos alone count for the build")
        self.s.projects.mutate(pid, lambda p: p["things"]["images"][0].update(approval="rejected"))
        self.assertEqual(len(self.s.approved_things(self.s.projects.get(pid))), 1)


class NameTests(unittest.TestCase):
    def names(self, d):
        return [(x["name"], x["kind"]) for x in T.offline_plan({"description": d})["things"]]

    def test_names_stop_before_the_place(self):
        self.assertIn(("Bottle of beer", "object"), self.names("someone drinking a bottle of beer at the bar"))
        self.assertEqual(self.names("a slice of pizza in a cafe")[0][0], "Slice of pizza")

    def test_bartender_is_a_person_and_a_chocolate_bar_is_not_a_place(self):
        self.assertEqual(T.guess_kind("The bartender"), "person")
        self.assertEqual(T.guess_kind("barman"), "person")
        self.assertEqual(T.guess_kind("A chocolate bar"), "object")
        self.assertEqual(T.guess_kind("the bar"), "place")
        self.assertIn(("Chocolate bar", "object"), self.names("someone eating a chocolate bar in a park"))
        person = [k for n, k in self.names("a bartender pours a pint of lager") if k == "person"]
        self.assertTrue(person)
        self.assertIn("adult", T.thing_prompt({"name": "The bartender", "description": "a bartender", "kind": "person"},
                                              {"description": "a bartender pours a pint of lager"}))


class EditAfterApprovalTests(Base):
    def test_rename_keeps_the_picture_but_marks_it_stale_own_photo_stays(self):
        pid, p = self.planned()
        self.s.start_thing_pictures(pid)
        self.drain()
        p = self.s.projects.get(pid)
        person, bottle = (next(x for x in p["things"]["items"] if x["kind"] == k) for k in ("person", "object"))
        c = next(c for c in p["things"]["images"] if c["thing_id"] == person["id"])
        self.s.approve_thing(pid, person["id"], c["id"])
        ref = self.s.refs.add_upload(media.placeholder_png(64, 96, 7), "bottle.png", "image/png")
        p = self.s.thing_photo(pid, bottle["id"], ref.id)
        items = [{"id": x["id"], "name": x["name"] + " (new)", "description": "other look"} for x in p["things"]["items"]]
        p = self.s.update_things(pid, {"things": items})
        got = {x["id"]: x for x in p["things"]["items"]}
        self.assertEqual(got[person["id"]]["approved_id"], c["id"])
        self.assertTrue(got[person["id"]].get("stale"))
        self.assertTrue(got[bottle["id"]]["approved_id"])
        self.assertFalse(got[bottle["id"]].get("stale"), "an own photo stays approved as it is")
        # a new choice clears it
        self.s.start_thing_pictures(pid, {"thing_id": person["id"]})
        self.drain()
        p = self.s.projects.get(pid)
        new = [c2 for c2 in p["things"]["images"] if c2["thing_id"] == person["id"] and c2["id"] != c["id"]][0]
        p = self.s.approve_thing(pid, person["id"], new["id"])
        self.assertFalse(next(x for x in p["things"]["items"] if x["id"] == person["id"]).get("stale"))

    def test_the_list_is_full_at_six(self):
        pid, p = self.planned()
        with self.assertRaises(ProjectError) as e:
            self.s.update_things(pid, {"things": [{"name": f"Thing {i}"} for i in range(7)]})
        self.assertIn("full", str(e.exception))


class SlotsAndPromptsTests(Base):
    def test_shot_thing_refs_uses_every_slot(self):
        pid, p = self.planned()
        items = [{"id": f"t{i}", "approved_id": f"c{i}", "kind": "object", "name": f"thing {i}"} for i in range(5)]
        fake = {"things": {"status": "pictures", "items": items,
                           "images": [{"id": f"c{i}", "status": "done"} for i in range(5)]}}
        shot = {"things": [x["id"] for x in items]}
        model = {"references": True, "max_references": 4}
        self.assertEqual(len(self.s.shot_thing_refs(fake, shot, model)), 4)
        self.assertEqual(len(self.s.shot_thing_refs(fake, shot, model, has_base=True)), 3)

    def test_retried_scene_keeps_its_things(self):
        pid, p = self.planned()
        self.s.start_thing_pictures(pid)
        self.drain()
        p = self.s.projects.get(pid)
        for t in p["things"]["items"]:
            c = next(c for c in p["things"]["images"] if c["thing_id"] == t["id"])
            self.s.approve_thing(pid, t["id"], c["id"])
        p = self.s.start_scenes(pid, {"count": 1})
        self.drain()
        scene = self.s.projects.get(pid)["shots"][0]["images"][0]
        self.s.regenerate(pid, scene["id"], {"prompt": scene["prompt"]})
        wait_until(lambda: len(self.s.projects.get(pid)["shots"][0]["images"]) > 1)
        again = self.s.projects.get(pid)["shots"][0]["images"][-1]
        self.assertEqual(again.get("thing_ids"), scene["thing_ids"])
        self.assertEqual(again.get("reference_image_ids"), scene["reference_image_ids"])

    def test_negative_keeps_a_named_or_uploaded_logo(self):
        t = {"name": "Bottle", "description": "a bottle", "kind": "object"}
        self.assertIn("logo", T.negative_for({"description": "beer"}, t))
        self.assertNotIn("logo", T.negative_for({"description": "beer", "brand": {"name": "Kestrel"}}, t))
        self.assertNotIn("logo", T.negative_for({"description": "beer", "brand": {"logo_reference_id": "r1"}}, t))
        self.assertNotIn("logo", T.negative_for({"description": "beer", "must_show": ["the Kestrel logo"]}, t))


if __name__ == "__main__":
    unittest.main()


class SceneReviewTests(Base):
    def test_review_sees_each_approved_picture_and_says_what_doesnt_match(self):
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
        items = p["things"]["items"]
        seen = {}

        class Reviewer:
            name = "claude_cli"

            def review(self, brief, refs, concept, s, cands, kind="image", things=None):
                seen["things"] = [(t[0], t[1]) for t in things or []]
                ids = [c[0] for c in cands]
                return {"reviews": [{"candidate_id": i, "score": 7, "strengths": "ok", "issues": ""} for i in ids],
                        "pick_id": ids[0], "summary": "fine",
                        "thing_checks": [{"candidate_id": ids[0], "thing_id": items[0]["id"], "matches": True, "problem": ""},
                                         {"candidate_id": ids[0], "thing_id": items[1]["id"], "matches": False,
                                          "problem": "The label is green, not cream."}]}
        self.s.director = lambda *a, **k: Reviewer()
        self.s.review(pid, shot["id"], "image")
        wait_until(lambda: not self.s.projects.get(pid)["busy"])
        self.assertEqual(sorted(x[0] for x in seen["things"]), sorted(x["id"] for x in items))
        c = next(c for c in self.s.projects.get(pid)["shots"][0]["images"] if c.get("review", {}).get("things"))
        bad = [x for x in c["review"]["things"] if not x["matches"]]
        self.assertEqual(len(bad), 1)
        self.assertEqual(bad[0]["problem"], "The label is green, not cream.")

    def test_schema_asks_for_thing_checks_only_for_scenes(self):
        from studio.director import _review_schema
        self.assertNotIn("thing_checks", _review_schema(["a"], "image")["properties"])
        self.assertIn("thing_checks", _review_schema(["a"], "image", ["t1"])["properties"])


class CombinerListTests(unittest.TestCase):
    def test_qwen_edit_is_not_offered_until_its_workflow_runs_on_the_mac(self):
        self.assertEqual([c["id"] for c in T.COMBINERS], ["flux2_klein_4b"])
        for c in T.COMBINERS:
            self.assertTrue(c["wired"])


class BackAndUndoRemoveTests(Base):
    def test_undo_remove_brings_back_the_thing_with_its_approval(self):
        pid, p = self.planned()
        ref = self.s.refs.add_upload(media.placeholder_png(64, 96, 7), "bottle.png", "image/png")
        bottle = next(x for x in p["things"]["items"] if x["kind"] == "object")
        p = self.s.thing_photo(pid, bottle["id"], ref.id)
        before = [{"id": x["id"], "name": x["name"], "description": x["description"]} for x in p["things"]["items"]]
        self.s.update_things(pid, {"things": [x for x in before if x["id"] != bottle["id"]]})
        p = self.s.update_things(pid, {"things": before})
        back = next(x for x in p["things"]["items"] if x["id"] == bottle["id"])
        self.assertTrue(back["approved_id"])

    def test_back_from_scenes_to_the_groups(self):
        pid, p = self.planned()
        self.s.projects.mutate(pid, lambda p: p["things"].update(status="scenes"))
        p = self.s.back_to_thing(pid, p["things"]["items"][0]["id"])
        self.assertEqual(p["things"]["status"], "pictures")
