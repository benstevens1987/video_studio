"""Image rounds: choosing the models, quick ones first, and what to offer when no picture is good enough.

Mixed into ``Studio`` (task 06c), the way ``build.py`` is:

* ``model_tier``       quick or heavy. An image model is heavy when one picture takes longer than the
                       setting ``heavy_image_seconds`` (3 minutes) on this Mac: its measured average
                       with the model loaded (``tier_seconds``: cold first pictures never count) once
                       there is one, else its ``est_seconds``.
* ``image_choices``    before a video's first images: the installed image models to tick, each with its
                       style in a few words and its time per picture, quick ones and stronger ones apart,
                       the ones not installed apart with their download size and command. The last choice
                       is remembered (``default_image_models``); for an idea with people eating, drinking
                       or holding things (``ideas.py``) the models best at that come first and the older
                       SDXL models aren't ticked once a better model is installed.
* ``first_round``      which ticked models run now: the quick ones; heavy ones wait for "Try the stronger
                       model", unless only heavy ones are ticked or installed.
* ``image_plan``       after a round: the review's verdict (a best score under ``review_good_enough``
                       is "not good enough", with the main flaw in one line), "Try again with these fixes"
                       and "Try the stronger model" with their times, or what could be added instead.
* ``image_fixes`` / ``stronger_images``  start those rounds when the person presses the button. Neither
                       ever starts by itself. Both keep the earlier images and pass the director the
                       review's flaws and the person's words on the rejected pictures.
"""
from __future__ import annotations

from .errors import NotFound

from . import ideas, tiers
from .projects import ACTIVE, ProjectError, hero_shot, is_rejected, now

SDXL = "sdxl"
BETTER_AT_PEOPLE = 3   # people_skill from which a model is "better" than the older SDXL models at people
MAX_COMMENT = 500


def _one_line(text: str | None, limit: int = 140) -> str:
    """The first sentence of ``text``, cut to ``limit`` characters."""
    t = " ".join(str(text or "").split())
    if not t:
        return ""
    for stop in (". ", "; ", "! ", "? "):
        if stop in t[:limit + 2]:
            t = t.split(stop)[0]
            break
    t = t.rstrip(" .;")
    return (t[:limit - 1].rstrip() + "…") if len(t) > limit else t


class ImageRoundsMixin:
    # -- quick or heavy ---------------------------------------------------------------------------
    def heavy_image_limit(self) -> float:
        try:
            return float(self.settings.get("heavy_image_seconds") or tiers.DEFAULT_HEAVY_IMAGE_SECONDS)
        except (TypeError, ValueError):
            return tiers.DEFAULT_HEAVY_IMAGE_SECONDS

    def model_tier(self, m: dict | None) -> str:
        """Quick or heavy on this Mac. Image models: by their time per picture (measured once there is a
        time, else the estimate) against ``heavy_image_seconds``. Video models: their entry's ``tier``."""
        if m and (m.get("kind") == "image" or m.get("family") in ("sdxl", "flux", "zimage", "flux2", "qwen_image")):
            return tiers.image_tier(self.tier_seconds(m["id"]), self.heavy_image_limit())
        return tiers.tier(m)

    def is_heavy_model(self, m: dict | None) -> bool:
        return self.model_tier(m) == tiers.HEAVY

    def image_time(self, m: dict) -> dict:
        """One picture's expected time: ``{eta_seconds, timed, range_seconds, load_seconds, first_only}``.
        ``eta_seconds`` is with the model loaded; ``load_seconds`` how much longer the first picture took
        while it loaded from disk (when both were timed); ``first_only`` when only first pictures were timed,
        so ``eta_seconds`` includes the loading. A range only when not timed and the model has one."""
        st = self._stats_for(m["id"])
        timed = st is not None
        rng = m.get("est_range_seconds") if not timed else None
        return {"eta_seconds": round(self.eta_seconds(m["id"])), "timed": timed,
                "range_seconds": list(rng) if rng else None, "load_seconds": round(self.load_seconds(m["id"])),
                "first_only": bool(timed and not st.get("warm_runs") and st.get("cold_runs")),
                "loaded": self.is_loaded(m["id"])}

    def round_seconds(self, models: list[dict], n: int) -> float:
        """``n`` pictures on each model, one after another: each picture's time, plus once per model the
        time it took to load when it isn't loaded now (measured first pictures, ``load_seconds``)."""
        return sum(self.eta_seconds(m["id"]) * n + (0 if self.is_loaded(m["id"]) else self.load_seconds(m["id"]))
                   for m in models)

    # -- before the first round -------------------------------------------------------------------
    def _available(self, m: dict, inst) -> bool | None:
        """Installed (True), not (False), or unknown (None: demo mode or ComfyUI unknown)."""
        return self._model_status(m, inst)["installed"]

    def image_choices(self, pid: str | None = None, brief: dict | None = None) -> dict:
        """What the chooser shows before a video's first images. Changes nothing."""
        p = self.projects.get(pid) if pid else {"brief": brief or {}, "shots": []}
        if p is None:
            raise NotFound(pid)
        needs = ideas.needs(*ideas.idea_texts(p))
        inst = self.installed()
        rows, missing = [], []
        for m in self.registry.list("image"):
            st = self._model_status(m, inst)
            if st["installed"] is False:
                if not st["missing_files"] and st.get("custom_nodes_ok") is False:
                    why = "needs the ComfyUI-GGUF add-on (see the README)"
                else:
                    why = ""
                missing.append({**self._choice_row(m), "download_gb": st["download_gb"], "why": why,
                                "command": f"python3 scripts/download_models.py --models {m['id']}"})
                continue
            rows.append(self._choice_row(m))
        remembered = [i for i in (self.settings.get("default_image_models") or []) if any(r["id"] == i for r in rows)]
        ticked = list(remembered) if remembered else [r["id"] for r in rows if r["default"]]
        note = ""
        better = [r for r in rows if r["tier"] == tiers.QUICK and r["people_skill"] >= BETTER_AT_PEOPLE]
        if needs & {"touch", "people"} and better:
            older = [r for r in rows if r["family"] == SDXL and r["id"] in ticked and r["people_skill"] < BETTER_AT_PEOPLE]
            if older and "touch" in needs:
                ticked = [i for i in ticked if i not in {r["id"] for r in older}]
                note = ("We’ve left the older SDXL models unticked because another model on this Mac is better at "
                        "showing people eating, drinking or holding things.")
            if not any(r["id"] in ticked for r in better):
                ticked.insert(0, max(better, key=lambda r: r["people_skill"])["id"])
        if "anime" in needs:
            for r in rows:
                if r["style"] == "anime" and r["id"] not in ticked:
                    ticked.append(r["id"])
        elif not remembered:
            ticked = [i for i in ticked if next(r for r in rows if r["id"] == i)["style"] != "anime"]
        if not ticked and rows:
            quick = [r for r in rows if r["tier"] == tiers.QUICK] or rows
            ticked = [quick[0]["id"]]

        def order(r):
            if "anime" in needs:
                key = (r["style"] != "anime", r["style"] != "stylised")
            elif needs & {"touch", "people"}:
                key = (-r["people_skill"],)
            else:
                key = ()
            return (r["id"] not in ticked,) + key
        rows.sort(key=order)
        for r in rows:
            r["ticked"] = r["id"] in ticked
        quick = [r for r in rows if r["tier"] == tiers.QUICK]
        heavy = [r for r in rows if r["tier"] == tiers.HEAVY]
        return {"needs": sorted(needs), "needs_label": ideas.label(needs), "remembered": bool(remembered),
                "ticked": [r["id"] for r in rows if r["ticked"]], "quick": quick, "heavy": heavy,
                "not_installed": missing, "heavy_image_seconds": round(self.heavy_image_limit()),
                "variations": self._variations({}), "unticked_note": note,
                "installed_known": inst is not None,
                "plan": self.first_round([r["id"] for r in rows if r["ticked"]], {})}

    def _choice_row(self, m: dict) -> dict:
        return {"id": m["id"], "name": m["name"], "tagline": m.get("tagline") or "", "family": m["family"],
                "style": m.get("style") or "photo", "people_skill": int(m.get("people_skill") or 2),
                "default": bool(m.get("default")), "tier": self.model_tier(m), **self.image_time(m),
                "license": m.get("license"), "license_url": m.get("license_url"),
                "references": bool(m.get("references"))}

    def _variations(self, payload: dict) -> int:
        try:
            return max(1, min(6, int(payload.get("variations") or self.settings.get("variations_per_model", 1))))
        except (TypeError, ValueError):
            raise ProjectError("variations must be a number.")

    def first_round(self, ids: list[str], payload: dict) -> dict:
        """Which of the ticked models make the first round: the quick ones; heavy ones are kept for "Try the
        stronger model". Only heavy ones ticked: those, with their time said plainly."""
        models = [m for m in (self.registry.get(i) for i in ids) if m and m["kind"] == "image"]
        quick = [m for m in models if not self.is_heavy_model(m)]
        heavy = [m for m in models if self.is_heavy_model(m)]
        now_, later = (quick, heavy) if quick else (heavy, [])
        n = self._variations(payload)
        work = self.round_seconds(now_, n)
        ahead = self.queue()["total_eta_seconds"]
        return {"model_ids": [m["id"] for m in now_], "later_model_ids": [m["id"] for m in later],
                "image_count": len(now_) * n, "variations": n, "estimate_seconds": round(work),
                "finishes_in_seconds": round(work + ahead), "queue_ahead_seconds": round(ahead),
                "heavy_only": bool(now_) and not quick,
                "timed": all(self._stats_for(m["id"]) is not None for m in now_)}

    # -- after a round ------------------------------------------------------------------------------
    def _image_rounds(self, s: dict) -> list[dict]:
        return s.setdefault("image_rounds", [])

    def _last_round_models(self, s: dict) -> list[str]:
        """The models of the latest first round or fixes round (not a stronger round), else the models
        that made the shot's images."""
        for r in reversed(s.get("image_rounds") or []):
            if r.get("kind") in ("first", "fixes") and r.get("model_ids"):
                return list(r["model_ids"])
        seen = [c["model_id"] for c in s.get("images", []) if c.get("model_id") not in (None, "upload")
                and not c.get("upscale_of")]
        return list(dict.fromkeys(seen))

    def stronger_image_model(self, exclude: set | None = None) -> dict | None:
        """The installed heavy image model to offer (the best at people first), or None."""
        inst = self.installed()
        best = None
        for m in self.registry.list("image"):
            if not self.is_heavy_model(m) or m["id"] in (exclude or set()):
                continue
            if self._available(m, inst) is False:
                continue
            if inst is None and not m.get("default"):
                continue  # demo mode: only the default ones count as there
            if best is None or int(m.get("people_skill") or 0) > int(best.get("people_skill") or 0):
                best = m
        return best

    def _stronger_to_add(self, exclude: set | None = None) -> dict | None:
        """The heavy image model that could be added (not installed), with its download size."""
        inst = self.installed()
        if inst is None:
            return None
        best = None
        for m in self.registry.list("image"):
            if m["id"] in (exclude or set()) or not self.is_heavy_model(m) or "non-commercial" in (m.get("license") or "").lower():
                continue
            st = self._model_status(m, inst)
            if st["installed"] is not False:
                continue
            row = {"id": m["id"], "name": m["name"], "download_gb": st["download_gb"], "tagline": m.get("tagline"),
                   "command": f"python3 scripts/download_models.py --models {m['id']}",
                   "license": m.get("license"), "license_url": m.get("license_url")}
            if best is None or int(m.get("people_skill") or 0) > best[0]:
                best = (int(m.get("people_skill") or 0), row)
        return best[1] if best else None

    def image_verdict(self, s: dict) -> dict | None:
        """The review's verdict on the shot's images: None when there is no usable review (none yet, or the
        offline director's, which gives no scores). ``good_enough`` is False when the best score of the
        reviewed pictures is under ``review_good_enough``, with the main flaw in one line."""
        rv = s.get("image_review")
        if not rv:
            return None
        scored = [c for c in s.get("images", []) if (c.get("review") or {}).get("score")
                  and isinstance(c["review"]["score"], (int, float)) and c["review"]["score"] > 0]
        if not scored:
            return None
        try:
            limit = float(self.settings.get("review_good_enough") or 7)
        except (TypeError, ValueError):
            limit = 7.0
        best = max(scored, key=lambda c: c["review"]["score"])
        flaw = _one_line(rv.get("main_flaw")) or _one_line(best["review"].get("issues")) or _one_line(rv.get("summary"))
        return {"good_enough": best["review"]["score"] >= limit, "best_score": best["review"]["score"],
                "limit": limit, "best_id": best["id"], "flaw": flaw, "reviewed_at": rv.get("at")}

    def _comments(self, s: dict, comment: str | None = None) -> list[str]:
        """The person's words about the pictures that didn't work: the words of the round's button, the
        changes asked on the images that were then rejected, and the review's flaws."""
        out = []
        if comment:
            out.append(f"The person says: {comment}")
        for c in s.get("images", []):
            if is_rejected(c) and c.get("reject_reason"):
                out.append(f"The person rejected a {self._model_label(c)} picture because: {c['reject_reason']}")
            if is_rejected(c) and c.get("feedback"):
                out.append(f"The person had asked for: {c['feedback']}")
        for c in s.get("images", []):
            if (c.get("review") or {}).get("issues") and not (c.get("approval") == "approved"):
                out.append(f"The review of a {self._model_label(c)} picture found: {_one_line(c['review']['issues'], 300)}")
        rv = s.get("image_review") or {}
        if rv.get("main_flaw"):
            out.append(f"The main flaw: {rv['main_flaw']}")
        return list(dict.fromkeys(out))[:10]

    def image_plan(self, pid: str) -> dict:
        """What the images screen offers now, for the hero shot. Changes nothing.

        ``choices``: the chooser (before the first round only). ``verdict``: the review's. ``fixes``: "Try
        again with these fixes" (the same quick models). ``stronger``: "Try the stronger model", one of
        ``state`` offer | busy | add (not installed: ``add`` says which could be added and its size) | none.
        ``why``: why an offer isn't made."""
        p = self.projects.get(pid)
        if p is None:
            raise NotFound(pid)
        s = hero_shot(p)
        if not s or not s.get("images"):
            return {"stage": "choose", "choices": self.image_choices(pid), "verdict": None, "fixes": None,
                    "stronger": None}
        images = [c for c in s["images"] if c.get("status") != "cancelled"]
        active = [c for c in images if c["status"] in ACTIVE]
        approved = [c for c in images if c.get("approval") == "approved" and c["status"] == "done"]
        done = [c for c in images if c["status"] == "done"]
        verdict = self.image_verdict(s)
        last = [m for m in (self.registry.get(i) for i in self._last_round_models(s)) if m]
        n = self._variations({})
        ahead = self.queue()["total_eta_seconds"]
        out = {"stage": "making" if active else "done", "choices": None, "verdict": verdict,
               "approved": len(approved), "finished": len(done), "active": len(active)}
        quick_last = [m for m in last if not self.is_heavy_model(m)] or last
        fixes_work = self.round_seconds(quick_last, n)
        out["fixes"] = {"model_ids": [m["id"] for m in quick_last], "names": [m["name"] for m in quick_last],
                        "image_count": len(quick_last) * n, "estimate_seconds": round(fixes_work),
                        "finishes_in_seconds": round(fixes_work + ahead),
                        "timed": all(self._stats_for(m["id"]) is not None for m in quick_last)} if quick_last else None
        out["stronger"] = self._stronger_offer(p, s, {m["id"] for m in last}, n, ahead)
        out["why"] = ("images are still being made" if active else "an image is approved" if approved else
                      "no image has finished" if not done else "")
        return out

    def _stronger_offer(self, p: dict, s: dict, last_ids: set, n: int, ahead: float) -> dict:
        m = self.stronger_image_model(exclude=set())
        if m and m["id"] in last_ids and not any(r.get("kind") == "stronger" for r in s.get("image_rounds") or []):
            # The first round already used the heavy model (only heavy ones installed): nothing stronger.
            other = self.stronger_image_model(exclude={m["id"]})
            if not other:
                add = self._stronger_to_add(exclude={m["id"]})
                return {"state": "add" if add else "none", "add": add, "model": None}
            m = other
        if not m:
            add = self._stronger_to_add()
            return {"state": "add" if add else "none", "add": add, "model": None}
        mine = [c for c in s.get("images", []) if c.get("model_id") == m["id"]]
        busy = any(c["status"] in ACTIVE for c in mine) or (
            s.get("image_round_waiting") == "stronger" and bool(p.get("busy")))
        t = self.image_time(m)
        work = self.round_seconds([m], n)
        return {"state": "busy" if busy else "offer", "add": None,
                "model": {"id": m["id"], "name": m["name"], "tagline": m.get("tagline"), **t,
                          "license": m.get("license"), "license_url": m.get("license_url")},
                "image_count": n, "estimate_seconds": round(work), "finishes_in_seconds": round(work + ahead),
                "made": sum(c["status"] == "done" for c in mine),
                "left_seconds": round(sum(self.eta_seconds(m["id"]) for c in mine if c["status"] in ACTIVE))}

    def _check_offer(self, p: dict, s: dict | None) -> None:
        if not s or not s.get("images"):
            raise ProjectError("Make the first images first.")
        imgs = [c for c in s["images"] if c.get("status") != "cancelled"]
        if any(c["status"] in ACTIVE for c in imgs):
            raise ProjectError("Wait for the images being made to finish first.")
        if any(c.get("approval") == "approved" and c["status"] == "done" for c in imgs):
            raise ProjectError("You’ve approved an image already. Un-approve it first if you want new ones.")
        if not any(c["status"] in ("done", "failed") for c in imgs):
            raise ProjectError("No image has finished yet.")

    def _comment(self, payload: dict) -> str:
        return " ".join(str((payload or {}).get("comment") or "").split())[:MAX_COMMENT]

    def stronger_images(self, pid: str, payload: dict | None = None) -> dict:
        """"Try the stronger model": the heavy image model makes the same idea, with the review's flaws and
        the person's words on the rejected pictures. Earlier images are kept. Refused (ProjectError) when
        an image is approved, images are still being made, its images are already on their way, or no
        stronger model is installed (the message says which could be added, its size and the command)."""
        payload = payload or {}
        p = self.projects.get(pid)
        if p is None:
            raise NotFound(pid)
        s = hero_shot(p)
        self._check_offer(p, s)
        offer = self._stronger_offer(p, s, set(self._last_round_models(s)), self._variations(payload),
                                     self.queue()["total_eta_seconds"])
        if offer["state"] == "busy":
            raise ProjectError(f"{offer['model']['name']} is already making images of this idea.")
        if offer["state"] != "offer":
            add = offer.get("add")
            if add:
                raise ProjectError(f"No stronger image model is installed. {add['name']} could be added "
                                   f"(about {add['download_gb']:.0f} GB to download): {add['command']}. "
                                   f"Nothing is downloaded by the studio.")
            raise ProjectError("No stronger image model is installed, and there is none to add.")
        return self.start_images(pid, s["id"], {"models": [offer["model"]["id"]], "round_kind": "stronger",
                                                "notes": self._comments(s, self._comment(payload)),
                                                "comment": self._comment(payload), "variations": payload.get("variations")})

    def image_fixes(self, pid: str, payload: dict | None = None) -> dict:
        """"Try again with these fixes": the same quick models, new prompts written from the review's flaws
        and the person's words. Earlier images are kept."""
        payload = payload or {}
        p = self.projects.get(pid)
        if p is None:
            raise NotFound(pid)
        s = hero_shot(p)
        self._check_offer(p, s)
        last = [m for m in (self.registry.get(i) for i in self._last_round_models(s)) if m]
        quick = [m["id"] for m in last if not self.is_heavy_model(m)] or [m["id"] for m in last]
        if not quick:
            raise ProjectError("There is no earlier round to try again.")
        notes = self._comments(s, self._comment(payload))
        if not notes:
            raise ProjectError("Say what’s wrong first, or wait for the director’s review.")
        return self.start_images(pid, s["id"], {"models": quick, "round_kind": "fixes", "notes": notes,
                                                "comment": self._comment(payload), "variations": payload.get("variations")})

    def _new_round(self, s: dict, kind: str, models: list[dict], later: list[str], comment: str) -> dict:
        r = {"id": f"r{len(self._image_rounds(s)) + 1}", "kind": kind, "model_ids": [m["id"] for m in models],
             "later_model_ids": later, "comment": comment, "created_at": now(), "candidate_ids": []}
        self._image_rounds(s).append(r)
        return r
