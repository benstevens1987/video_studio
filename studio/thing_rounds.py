"""The Studio's side of task 06f: read the idea into the things it needs, make a picture of each thing
(or take the person's own photo), approve one per thing, then combine them into scene pictures. The
rules and prompts are in things.py."""
from __future__ import annotations

from .errors import NotFound

from . import media
from .projects import ACTIVE, ProjectError, hero_shot, is_rejected, new_candidate, now
from . import things as T


class ThingsMixin:
    # -- page two: what the video needs ---------------------------------------------------------
    def _things(self, p: dict) -> dict:
        t = p.get("things")
        if not isinstance(t, dict):
            raise ProjectError("Read the idea first (POST /api/projects/{id}/things/plan).")
        return t

    def _thing(self, p: dict, tid: str) -> dict:
        t = next((x for x in self._things(p)["items"] if x["id"] == tid), None)
        if t is None:
            raise ProjectError("Unknown thing.")
        return t

    def _ensure_hero(self, pid: str) -> dict:
        """The one-shot concept and hero shot a new video gets from its description (as explore does)."""
        p = self.projects.get(pid)
        if p is None:
            raise NotFound(pid)
        if not p.get("concept_id"):
            if len(p["concepts"]) > 1:
                raise ProjectError("This video has more than one concept. Choose the one to explore first.")
            if not p["concepts"]:
                desc = p["brief"].get("description") or p["brief"].get("product") or p["name"]
                p = self.add_custom_concept(pid, {"title": p["name"], "logline": desc,
                                                  "shots": [{"description": desc, "camera": ""}]})
            p = self.select_concept(pid, p["concepts"][-1]["id"])
        if not p["shots"]:
            p = self.select_concept(pid, p["concept_id"])
        return p

    def plan_things(self, pid: str) -> dict:
        """One director call: the things, which shots each is in and the scene (offline: word rules)."""
        self._ensure_hero(pid)

        def work(d, p):
            refs = self._references(p["brief"])
            res = d.plan_things(p["brief"], refs, self._reference_images(refs))
            return {"plan": T.clean_plan(res, p["brief"]), "source": getattr(d, "name", "director")}

        def done(p, out):
            plan = out["plan"]
            old = p.get("things") if isinstance(p.get("things"), dict) else {}
            p["things"] = {"status": "single" if plan.get("single") else "planned", "items": plan["things"],
                           "scene": plan.get("scene") or "", "images": old.get("images", []), "videos": [],
                           "source": out["source"], "planned_at": now()}
            names = ", ".join(x["name"] for x in plan["things"])
            self.projects.log(p, f"Read the idea: it needs {len(plan['things'])} thing(s): {names}.")

        def start(p):
            old = p.get("things") if isinstance(p.get("things"), dict) else {}
            p["things"] = {**old, "status": "planning", "before": old.get("status") or "unread",
                           "items": old.get("items", []), "images": old.get("images", []), "videos": []}
        self.projects.mutate(pid, start, persist=False)

        def failed(p, message):
            if (p.get("things") or {}).get("status") == "planning":
                plan = T.offline_plan(p["brief"])   # the studio never stops here: simple rules instead
                p["things"].update(status="single" if plan["single"] else "planned", items=plan["things"],
                                   scene=plan["scene"], source="offline")

        def always(p):
            # Busy, cancelled, or any other way the call ended without an answer: never leave "planning".
            self.reset_planning(p)
        try:
            self._run_director(pid, "things_plan", "Reading your idea", work, done, on_error=failed, always=always)
        except Exception:
            self.projects.mutate(pid, always, persist=False)
            raise
        return self.projects.get(pid)

    @staticmethod
    def reset_planning(p: dict) -> bool:
        """``status`` "planning" only while the plan call runs: back to what it was (or "unread", with a
        button to read the idea again). Also run at startup."""
        t = p.get("things")
        if not isinstance(t, dict) or t.get("status") != "planning":
            return False
        before = t.pop("before", None)
        if before in (None, "planning"):
            before = ("single" if len(t["items"]) < 2 else "planned") if t.get("items") else "unread"
        t["status"] = before
        return True

    def update_things(self, pid: str, data: dict) -> dict:
        """Rename, edit, remove or add things, or change the scene. Pictures of a removed thing stay on disk."""
        def fn(p):
            t = self._things(p)
            if t.get("status") == "planning":
                raise ProjectError("Wait until the idea has been read.")
            if "things" in data:
                # Removed things are kept a while, so Undo brings one back with its pictures and approval.
                uploads = {c["id"] for c in t.get("images", []) if c.get("source") == "upload"}
                items = T.clean_items(data["things"], t["items"] + t.get("removed", []), uploads)
                if not items:
                    raise ProjectError("Keep at least one thing, or carry on with one picture of the whole scene.")
                kept = {x["id"] for x in items}
                gone = [x for x in t["items"] if x["id"] not in kept]
                t["removed"] = (gone + [x for x in t.get("removed", []) if x["id"] not in kept])[:T.MAX_THINGS]
                t["items"] = items
                if t.get("status") in ("planned", "single", "unread"):
                    t["status"] = "single" if len(items) < 2 else "planned"
            if "scene" in data:
                t["scene"] = T._clean(data["scene"], 600)
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def thing_photo(self, pid: str, tid: str, reference_id: str) -> dict:
        """The person's own photo of a thing (the real bottle): approved at once, replaces any earlier choice,
        and no pictures are made for that thing."""
        ref = self.refs.get(reference_id)
        if not ref or ref.kind != "image" or ref.source != "upload":
            raise ProjectError("Pick an uploaded photo (JPG, PNG, GIF, WebP, HEIC or AVIF, up to 25 MB).")
        src = self.refs.path_for(ref)

        def fn(p):
            thing = self._thing(p, tid)
            t = self._things(p)
            c = new_candidate("image", "upload", ref.notes or ref.title, source="upload", thing_id=tid)
            name = f"{c['id']}{src.suffix.lower()}"
            data = src.read_bytes()
            (self.projects.assets_dir(pid) / name).write_bytes(data)
            size = media.image_size(data[:65536]) or (None, None)
            c.update(status="done", progress=1.0, stage="done", file=name, media_type=ref.media_type, reference_id=ref.id,
                     width=size[0], height=size[1], finished_at=now(), title=ref.title, approval="approved")
            for x in t["images"]:
                if x.get("thing_id") == tid and x["status"] in ("queued",):
                    x.update(status="cancelled", stage="cancelled")   # no pictures for this thing now
            t["images"].append(c)
            self._set_thing_choice(t, thing, c)
            self.projects.log(p, f"Using your photo '{ref.title}' for {thing['name']}.")
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    @staticmethod
    def _set_thing_choice(t: dict, thing: dict, c: dict | None) -> None:
        for x in t["images"]:
            if x.get("thing_id") == thing["id"] and x is not c and x.get("approval") == "approved":
                x["approval"] = None
        thing["approved_id"] = c["id"] if c else None
        thing["approved_upload"] = bool(c and c.get("source") == "upload")
        thing.pop("stale", None)   # a new choice matches the words it was chosen for
        if c:
            c["approval"] = "approved"
            c.pop("unapproved_by_reject", None)

    def _thing_rejected(self, p: dict, c: dict, rejected: bool) -> None:
        """Rejecting the approved picture of a thing clears the approval (scenes and the build never use a
        rejected picture); Undo gives it back when nothing else was chosen meanwhile."""
        t = p.get("things") if isinstance(p.get("things"), dict) else None
        thing = next((x for x in (t or {}).get("items", []) if x["id"] == c.get("thing_id")), None)
        if thing is None:
            return
        if rejected and thing.get("approved_id") == c["id"]:
            thing["approved_id"], thing["approved_upload"] = None, False
            if thing.pop("stale", None):
                c["stale_before_reject"] = True   # Undo gives this back too
            c["unapproved_by_reject"] = True
        elif not rejected and c.pop("unapproved_by_reject", None) and not thing.get("approved_id"):
            stale = c.pop("stale_before_reject", None)
            self._set_thing_choice(t, thing, c)
            if stale:
                thing["stale"] = True   # it still may not match the words changed after it was approved

    def approve_thing(self, pid: str, tid: str, cid: str | None) -> dict:
        """Approve one picture per thing (replaces the earlier choice); ``cid`` None un-approves."""
        def fn(p):
            t = self._things(p)
            thing = self._thing(p, tid)
            c = next((x for x in t["images"] if x["id"] == cid), None) if cid else None
            if cid and (c is None or c.get("thing_id") != tid):
                raise ProjectError("That picture isn't of this thing.")
            if c and (c["status"] != "done" or is_rejected(c)):
                raise ProjectError("That picture hasn't finished, or was rejected.")
            self._set_thing_choice(t, thing, c)
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    # -- combining ---------------------------------------------------------------------------------
    def combine_status(self) -> dict:
        """Which combining model is installed. None: say so before any picture is made, with the download size
        and the command, and offer to carry on with one whole-scene prompt. Never downloads anything."""
        rows = []
        for info in T.COMBINERS:
            m = self.registry.get(info["id"]) if info.get("wired") else None
            installed = bool(m) and not self.missing_files(m)
            rows.append({**info, "installed": installed})
        use = next((r for r in rows if r["installed"]), None)
        return {"available": bool(use), "model": use, "models": rows,
                "message": None if use else (
                    f"No combining model is installed. {rows[0]['name']} ({rows[0]['size_gb']:.1f} GB, "
                    f"{rows[0]['license']}) puts the pictures together. To get it: {rows[0]['command']}. "
                    f"Or carry on with one picture of the whole scene: we'll use your words alone, and the "
                    f"picture may look different.")}

    THING_DEFAULT_MODELS = 2   # without a choice of the person's own: two quick models per thing

    def thing_plan(self, pid: str, models: list[str] | None = None, thing_id: str | None = None) -> dict:
        """How many pictures "Make pictures" (or "Make more" for ``thing_id``) makes and about how long,
        before anything starts: one per chosen model per thing without an approved picture (or own photo).

        ``models``: the ones ticked. Every ticked model is used, stronger ones too (Qwen-Image), with their
        time. Without a choice: the one remembered for this video, else two quick ones. ``choices`` lists
        every installed image model with its time per picture, for the chooser on the list and "Make more"."""
        p = self.projects.get(pid)
        if p is None:
            raise NotFound(pid)
        t = self._things(p)
        chosen, how = self._thing_models(p, models or None, check=False)
        if thing_id:
            todo = [self._thing(p, thing_id)]
        else:
            todo = [x for x in t["items"] if not x.get("approved_id")]
        n = len(todo) * len(chosen)
        secs = self.round_seconds(chosen, len(todo)) if chosen and todo else 0
        missing = [m["name"] for m in chosen if self._thing_model_missing(m)]
        return {"things": len(t["items"]), "to_make": len(todo), "picture_count": n,
                "model_ids": [m["id"] for m in chosen], "chosen_by": how,
                "models": [{"id": m["id"], "name": m["name"], "heavy": self.is_heavy_model(m),
                            "missing": m["name"] in missing,
                            "pictures": len(todo), **self.image_time(m)} for m in chosen],
                "missing": missing,
                "estimate_seconds": round(secs), "thing_id": thing_id,
                "choices": self._thing_choices(), "combine": self.combine_status()}

    def _thing_choices(self) -> list[dict]:
        """Every image model the chooser offers for pictures of things: installed ones (or, when that isn't
        known, the usual ones), quick first, each with its time per picture."""
        inst = self.installed()
        rows = []
        for m in self.registry.list("image"):
            st = self._model_status(m, inst)
            if st["installed"] is False or (inst is None and not m.get("default") and not self.is_heavy_model(m)):
                continue
            rows.append({"id": m["id"], "name": m["name"], "tagline": m.get("tagline") or "",
                         "heavy": self.is_heavy_model(m), **self.image_time(m)})
        return sorted(rows, key=lambda r: r["heavy"])

    def _thing_model_missing(self, m: dict) -> bool:
        """Known not to be installed (ComfyUI or the models folders said so)."""
        return self._model_status(m, self.installed())["installed"] is False

    def _thing_models(self, p: dict, named=None, check: bool = True) -> tuple[list[dict], str]:
        """``(models, how)``: the models pictures of things are made with, and whose choice that is:
        "you" (ticked now), "remembered" (ticked earlier for this video), "video" (the video's own image
        models) or "default" (two quick ones). ``check``: a chosen model that isn't installed is refused in
        plain words, never run."""
        t = p.get("things") if isinstance(p.get("things"), dict) else {}
        for how, ids in (("you", named), ("remembered", t.get("models")),
                         ("video", (p.get("options") or {}).get("image_models"))):
            if not ids:
                continue
            models = self._resolve_models("image", list(dict.fromkeys(ids)))
            if how == "you":
                gone = [m["name"] for m in models if self._thing_model_missing(m)]
                if check and gone:
                    raise ProjectError(f"{' and '.join(gone)} {'isn’t' if len(gone) == 1 else 'aren’t'} "
                                       f"installed in your ComfyUI, so no pictures were started. Untick "
                                       f"{'it' if len(gone) == 1 else 'them'}, or add "
                                       f"{'it' if len(gone) == 1 else 'them'} (see How to get this model).")
                return models, how
            # A remembered or video choice: the person can't see it to untick a model that has gone since,
            # so leave those out (the same for the plan and the start); none left → the usual quick ones.
            models = [m for m in models if not self._thing_model_missing(m)]
            if models:
                return models, how
            break
        models = self._resolve_models("image", None)
        quick = [m for m in models if not self.is_heavy_model(m)] or models
        return quick[:self.THING_DEFAULT_MODELS], "default"

    def start_thing_pictures(self, pid: str, payload: dict | None = None) -> dict:
        """Pictures of every thing without a choice, one per chosen model, one thing at a time. ``thing_id``:
        "Make more" for that thing only. ``models``: the ones ticked (every one is used); they are remembered
        for this video, so the next "Make more" starts with the same choice."""
        payload = payload or {}
        combine = self.combine_status()
        if not combine["available"]:
            raise ProjectError(combine["message"])   # never make separate pictures that can't be used
        only = payload.get("thing_id")
        named = payload.get("models")
        if named is not None and (not isinstance(named, list) or not all(isinstance(x, str) for x in named)):
            raise ProjectError("models must be a list of image model ids.")

        def fn(p):
            t = self._things(p)
            models, how = self._thing_models(p, named or None)
            todo = [x for x in t["items"] if (x["id"] == only if only else not x.get("approved_id"))]
            if only and not todo:
                raise ProjectError("Unknown thing.")
            if named:
                t["models"] = [m["id"] for m in models]   # remembered for this video
            new = []
            for thing in todo:
                if any(c.get("thing_id") == thing["id"] and c["status"] in ACTIVE for c in t["images"]):
                    continue
                for m in models:
                    c = T.new_thing_candidate(thing, m["id"], p["brief"])
                    t["images"].append(c)
                    new.append(c["id"])
            t["status"] = "pictures"
            names = ", ".join(m["name"] for m in models)
            self.projects.log(p, f"Queued {len(new)} pictures of {len(todo)} thing(s) with {names}.")
            self._enqueue(pid, new)
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def start_scenes(self, pid: str, payload: dict | None = None) -> dict:
        """When each thing has an approved picture: combine them into scene pictures in the hero shot, where
        they are approved as images are today and the clips start from them."""
        payload = payload or {}
        combine = self.combine_status()
        if not combine["available"]:
            raise ProjectError(combine["message"])
        model = self.registry.get(combine["model"]["id"])
        self._ensure_hero(pid)
        count = max(1, min(4, int(payload.get("count") or 2)))

        def fn(p):
            t = self._things(p)
            missing = [x["name"] for x in t["items"] if not x.get("approved_id")]
            if missing:
                raise ProjectError(f"Approve a picture of {', '.join(missing)} first.")
            s = hero_shot(p)
            if s is None:
                raise ProjectError("This video has no shots.")
            pictured, worded = T.combine_split(t["items"], combine["model"]["pictures"])
            prompt = T.scene_prompt(t, pictured, worded, p["brief"])
            r = self._new_round(s, "first", [model], [], "scenes")
            new = []
            for _ in range(count):
                c = new_candidate("image", model["id"], prompt, T.negative_for(p["brief"], scene=True),
                                  reference_image_ids=[x["approved_id"] for x in pictured], scene=True,
                                  thing_ids=[x["id"] for x in t["items"]], round_id=r["id"])
                s["images"].append(c)
                new.append(c["id"])
            r["candidate_ids"] = list(new)
            s["image_prompts"][model["id"]] = {"prompt": prompt, "negative_prompt": ""}
            t["status"] = "scenes"
            self.projects.log(p, f"Combining {len(pictured)} approved pictures into {count} scenes"
                              + (f" ({', '.join(x['name'] for x in worded)} from the words)" if worded else "") + ".")
            self._enqueue(pid, new)
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def whole_scene(self, pid: str) -> dict:
        """No combining model: carry on as before, one whole-scene prompt that describes every thing."""
        self._ensure_hero(pid)
        def fn(p):
            t = self._things(p)
            s = hero_shot(p)
            if s is not None:
                s["description"] = T.whole_scene_prompt(t, p["brief"])[:1000]
                s["description_by"] = "person"
            t["status"] = "whole_scene"
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def back_to_thing(self, pid: str, tid: str | None = None) -> dict:
        """From the scenes, go back to the things' groups (to change one picture). Approvals and scenes stay."""
        def fn(p):
            t = self._things(p)
            if tid:
                self._thing(p, tid)
            if t.get("status") == "scenes":
                t["status"] = "pictures"
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def skip_things(self, pid: str) -> dict:
        """One thing (the red fox): no list and no scene step; the images screen works as before."""
        def fn(p):
            self._things(p)["status"] = "single"
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    # -- the whole-video build ---------------------------------------------------------------------
    @staticmethod
    def approved_things(p: dict) -> list[dict]:
        t = p.get("things") if isinstance(p.get("things"), dict) else None
        if not t or t.get("status") in (None, "single", "whole_scene", "unread", "planning"):
            return []
        # Approved with pictures made here or only with own photos; never a rejected or unfinished one.
        ok = {c["id"] for c in t.get("images", []) if c.get("status") == "done" and not is_rejected(c)}
        return [x for x in t["items"] if x.get("approved_id") in ok]

    def shot_thing_refs(self, p: dict, s: dict, model: dict, has_base: bool = False) -> list[str]:
        """The approved pictures of the things a later shot shows (its ``things``), for a model that takes
        reference pictures; nothing for one that doesn't."""
        if not model.get("references"):
            return []
        items = {x["id"]: x for x in self.approved_things(p)}
        ids = s.get("things")
        if ids is None:
            ids = T.shot_things(s.get("description") or "", list(items.values()))
        # Every slot the model has; one is kept for the approved base image when the shot starts from one.
        limit = int(model.get("max_references") or 4) - (1 if has_base else 0)
        return [items[i]["approved_id"] for i in ids if i in items][:max(1, limit)]
