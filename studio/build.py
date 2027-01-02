"""Make the rest of the video from the approved theme with one action (the whole-video build).

Once the theme is approved, ``start_build`` makes every shot that has no picked clip yet: an image,
then a clip from it, then one MP4 of all the shots in order. It uses the image and video model of
the approved theme and the approved version of the theme's wording (``Studio._shot_concept``).

Consistency. Each new image is made image-to-image from the hero shot's approved image (the one
whose clip was approved, else the first approved one): the approved image is the starting point
and ``denoise`` (setting ``shot_denoise``, 0.7 by default) says how much of it is redrawn. The
director also sees up to four approved images when it writes each shot's prompt. This needs only
core ComfyUI nodes (LoadImage + VAEEncode), so it works with the installed SDXL checkpoints and no
add-ons. Its limits are in the README ("Making the rest of the video").

No second queue. Director work waits its turn in the project's ``pending`` list (items with
``t: "build"``, run by ``Studio._advance``) and GPU work goes through the one GPU queue. The build
itself is a small record on the project (``p["build"]``) that says, per shot, which step it is on;
``_build_tick`` looks at that record and the candidates and takes the next step. It runs after every
finished GPU job or director call, on start, resume, retry and redo, and after a restart, so the
build carries on after the server was stopped. All director prompts are written first (each image is
queued as soon as its prompt is ready) and each clip follows its image: on a Mac this keeps the
image model loaded for the images and the video model for the clips, instead of swapping the two
models for every shot.

Shot states: waiting -> image_prompts -> image -> clip_prompts -> clip -> done, or failed (with
``failed_step`` and ``error``). A failed shot doesn't stop the others; ``retry_build_shot`` tries
that one again and ``redo_build_shot`` makes any one shot again without touching the rest.

Build statuses: running | paused (by you, by the monthly director limit, by the plan's usage limit
or another CLI director problem such as being signed out, busy servers or a call that took too long,
or because the theme is no longer approved) | joining (the MP4 is being made) | done | needs_retry (some shots failed) | failed
(the join failed) | cancelled.
"""
from __future__ import annotations

from .errors import NotFound

from .director import OfflineDirector, first_takes, needs_look, normalise_prompts
from .projects import (ACTIVE, END_CARD_SECONDS, ProjectError, end_card_choice, find_candidate, hero_shot, is_rejected,
                       new_candidate, new_id, now, theme_status, wants_end_card)

BUILD_OPEN = ("running", "paused", "joining")        # a build that is still on its way
IN_PROGRESS = ("image_prompts", "image", "clip_prompts", "clip")
DIRECTOR_CALL_SECONDS = 25      # one director call (Claude or ChatGPT); the offline director takes about no time
JOIN_SECONDS = 20               # ffmpeg joining the shots
# Director failures that pause the build instead of failing the shot (the build carries on after Resume).
PAUSE_ON = ("not_signed_in", "not_installed", "checking", "offline", "too_old", "busy", "timeout", "model_unsupported")
TIMEOUTS_TO_FAIL = 2            # a shot whose director call timed out this many times in a row fails
BASE_PICTURES = 4               # approved images the director sees when it writes a shot's prompt
DEFAULT_DENOISE = 0.7


def _usable(c: dict | None) -> bool:
    return bool(c) and c.get("status") == "done" and not is_rejected(c) and bool(c.get("file"))


def _chosen(s: dict, kind: str) -> dict | None:
    cid = s.get(f"chosen_{kind}_id")
    c = next((c for c in s.get(f"{kind}s", []) if c["id"] == cid), None) if cid else None
    return c if _usable(c) else None


def build_state(p: dict) -> dict | None:
    """Progress of the whole-video build (computed, never stored): per shot, counts and a fraction."""
    b = p.get("build")
    if not b:
        return None
    shots, total, done = [], 0.0, 0.0
    count = {"kept": 0, "made": 0, "failed": 0, "in_progress": 0, "waiting": 0}
    for s in p.get("shots", []):
        st = (b.get("shots") or {}).get(s["id"])
        if not st:
            continue
        state = st["state"]
        steps = (1 if st.get("makes_image") else 0) + 1
        progress = None
        cid = st.get("image_id") if state == "image" else st.get("video_id") if state == "clip" else None
        if cid:
            _, c = find_candidate(p, cid)
            progress = (c or {}).get("progress") or 0.0
        if st.get("kept"):
            count["kept"] += 1
        else:
            total += steps
            if state in ("done", "failed"):
                done += steps
            elif state == "image":
                done += progress or 0.0
            elif state == "clip_prompts":
                done += steps - 1
            elif state == "clip":
                done += steps - 1 + (progress or 0.0)
            if state == "done":
                count["made"] += 1
            elif state == "failed":
                count["failed"] += 1
            elif state == "waiting":
                count["waiting"] += 1
            else:
                count["in_progress"] += 1
        shots.append({"shot_id": s["id"], "index": s["index"], "description": s.get("description", ""),
                      "state": state, "kept": bool(st.get("kept")), "makes_image": bool(st.get("makes_image")),
                      "image_id": st.get("image_id"), "video_id": st.get("video_id"), "progress": progress,
                      "error": st.get("error"), "failed_step": st.get("failed_step"),
                      "attempts": st.get("attempts", 0), "can_retry": state == "failed",
                      "can_redo": state not in IN_PROGRESS and b.get("status") != "joining"})
    total += 1          # joining the shots into the MP4
    if b.get("status") == "done":
        done += 1
    return {"shots": shots, "counts": count, "shot_count": len(shots),
            "fraction": round(done / total, 3) if total else 1.0}


class BuildMixin:
    """The whole-video build, mixed into ``Studio`` (uses its projects, queue and director)."""

    # -- what to make ----------------------------------------------------------------------------
    def _build_base_images(self, p: dict) -> list[dict]:
        """The hero shot's approved images, the one whose clip was approved (the picked one) first."""
        hero = hero_shot(p) or {}
        imgs = [c for c in hero.get("images", []) if c.get("approval") == "approved" and _usable(c)]
        chosen = hero.get("chosen_image_id")
        return sorted(imgs, key=lambda c: c["id"] != chosen)

    def _build_todo(self, p: dict) -> dict:
        """Which shots still need an image and/or a clip. A shot with a picked, finished clip is kept."""
        out, images, clips = [], 0, 0
        for s in p.get("shots", []):
            kept = _chosen(s, "video") is not None
            make_image = not kept and _chosen(s, "image") is None
            out.append({"shot_id": s["id"], "index": s["index"], "kept": kept, "make_image": make_image,
                        "make_clip": not kept})
            images += make_image
            clips += not kept
        return {"shots": out, "images": images, "clips": clips}

    def _build_gate(self, p: dict) -> None:
        status = theme_status(p)
        if status == "approved":
            return
        why = {"needs_approval": "The theme was changed after you approved it. Approve it again first",
               "needs_proposal": "The concept changed; ask the director for a new theme and approve it first",
               "proposed": "Approve the theme first",
               "writing": "The director is still writing the theme; approve it when it's done"}
        raise ProjectError(f"{why.get(status, 'Agree the theme first')}: the rest of the video is made from the "
                           f"approved theme, with its image and video model.")

    def _build_models(self, p: dict) -> tuple[dict, dict]:
        """The image and video model of the approved theme, checked to be known and installed."""
        snap = ((p.get("theme") or {}).get("approved") or {}).get("theme") or {}
        out = []
        for kind in ("image", "video"):
            mid = snap.get(f"{kind}_model")
            m = self.registry.get(mid) if mid else None
            if not m or m["kind"] != kind:
                raise ProjectError(f"The approved theme has no {kind} model. Choose one in the theme and approve "
                                   f"it again.")
            missing = self.missing_files(m)
            if missing:
                from .pipeline import missing_message   # pipeline imports this module
                raise ProjectError(f"The theme's {kind} model can't run: " + missing_message(m, missing))
            out.append(m)
        return out[0], out[1]

    def _build_denoise(self, payload: dict) -> float:
        raw = payload.get("denoise", self.settings.get("shot_denoise", DEFAULT_DENOISE))
        try:
            return max(0.3, min(1.0, float(raw if raw is not None else DEFAULT_DENOISE)))
        except (TypeError, ValueError):
            raise ProjectError("denoise must be a number from 0.3 to 1.0.")

    def _build_music(self, payload: dict) -> str | None:
        rid = payload.get("music_reference_id") or None
        if rid:
            r = self.refs.get(rid)
            if not r or r.source != "upload" or r.kind not in ("audio", "video"):
                raise ProjectError("Pick an uploaded music file (MP3, M4A, WAV...) for the music.")
        return rid

    def _slow_director(self) -> bool:
        """True when director calls take real time (Claude or ChatGPT, through an API or a CLI)."""
        try:
            d = self.director()
        except Exception:  # noqa: BLE001 - no director set up: the estimate uses the offline one
            return False
        return not isinstance(d, OfflineDirector) and getattr(d, "name", "") != "offline"

    def _eta(self, model_id: str) -> tuple[float, str]:
        return self.eta_seconds(model_id), "measured" if self.settings.model_stats.get(model_id) else "default"

    # -- plan and start ---------------------------------------------------------------------------
    def build_plan(self, pid: str, payload: dict | None = None) -> dict:
        """Before starting: how many shots, what will be made, how long it should take. Changes nothing."""
        payload = payload or {}
        p = self.projects.get(pid)
        if p is None:
            raise NotFound(pid)
        self._build_gate(p)
        img_m, vid_m = self._build_models(p)
        denoise = self._build_denoise(payload)
        music = self._build_music(payload)
        base = self._build_base_images(p)
        base_id = payload.get("base_image_id") or (base[0]["id"] if base else None)
        if payload.get("base_image_id") and not any(c["id"] == base_id for c in base):
            raise ProjectError("base_image_id must be one of the first shot's approved images.")
        todo = self._build_todo(p)
        img_eta, img_basis = self._eta(img_m["id"])
        vid_eta, vid_basis = self._eta(vid_m["id"])
        calls = todo["images"] + todo["clips"]
        director_s = DIRECTOR_CALL_SECONDS if self._slow_director() else 1
        # Director calls overlap the GPU work, except the first one (nothing to run until it's written).
        work = todo["images"] * img_eta + todo["clips"] * vid_eta + (director_s if calls else 0) + JOIN_SECONDS
        ahead = self.queue()["total_eta_seconds"]
        clip = self.clip_seconds()
        chosen = end_card_choice(payload)
        end_card = wants_end_card(p["brief"]) if chosen is None else chosen
        n = len(p["shots"])
        try:
            cost = self.director_estimate(pid, {"step": "rest"})
        except ProjectError as e:
            cost = {"message": str(e), "cost_usd": None, "budget": {"fits": True}}
        method = "image_to_image" if base_id and denoise < 1.0 else "text"
        # The theme's image model is used whichever it is; when it is heavy (over heavy_image_seconds a
        # picture on this Mac), the estimate says so plainly (task 06c).
        img_tier = self.model_tier(img_m)
        heavy_note = ""
        if img_tier == "heavy" and todo["images"]:
            heavy_note = (f"{img_m['name']} is the theme's image model, and it is a stronger, slow one: about "
                          f"{max(1, round(img_eta / 60))} min a picture on this Mac"
                          + ("" if img_basis == "measured" else " (not timed on this Mac yet)")
                          + f", so the {todo['images']} pictures alone take about "
                          f"{max(1, round(todo['images'] * img_eta / 60))} min. To go faster, choose a quick image "
                          f"model in the theme and approve it again.")
        return {
            "shot_count": n, "shots_to_make": sum(not x["kept"] for x in todo["shots"]),
            "shots_kept": sum(x["kept"] for x in todo["shots"]), "images_to_make": todo["images"],
            "clips_to_make": todo["clips"], "shots": todo["shots"],
            "image_model": {"id": img_m["id"], "name": img_m["name"], "eta_seconds": round(img_eta), "basis": img_basis,
                            "tier": img_tier, "heavy_note": heavy_note},
            "video_model": {"id": vid_m["id"], "name": vid_m["name"], "eta_seconds": round(vid_eta), "basis": vid_basis},
            "director_calls": calls, "estimate_seconds": round(work), "queue_ahead_seconds": round(ahead),
            "finishes_in_seconds": round(work + ahead), "one_at_a_time": True,
            "clip_seconds": clip, "end_card": end_card,
            "video_seconds": round(n * clip + (END_CARD_SECONDS if end_card else 0), 1),
            "requested_seconds": p["brief"].get("duration_seconds"),
            "consistency": {"method": method, "base_image_id": base_id if method == "image_to_image" else None,
                            "denoise": denoise, "approved_images_shown": min(BASE_PICTURES, len(base))},
            "music_reference_id": music,
            "director": {"provider": cost.get("provider"), "cost_usd": cost.get("cost_usd"),
                         "calls": cost.get("total_calls", calls), "plan": bool(cost.get("plan")),
                         "input_tokens": cost.get("input_tokens"), "output_tokens": cost.get("output_tokens"),
                         "message": cost.get("message"), "fits_budget": (cost.get("budget") or {}).get("fits", True)},
            "message": (f"{todo['images']} images and {todo['clips']} clips to make for {n} shots, one job at a "
                        f"time: about {max(1, round((work + ahead) / 60))} min."
                        + (f" {heavy_note}" if heavy_note else "")),
        }

    def start_build(self, pid: str, payload: dict | None = None) -> dict:
        """Make every shot still without a clip (image, then clip), then join all shots into one MP4."""
        payload = payload or {}
        plan = self.build_plan(pid, payload)

        def fn(p):
            old = p.get("build") or {}
            if old.get("status") in BUILD_OPEN:
                raise ProjectError("The rest of the video is already being made. Pause, resume or cancel it, "
                                   "or redo a single shot.")
            self._build_gate(p)
            shots = {}
            for x in plan["shots"]:
                shots[x["shot_id"]] = {"state": "done" if x["kept"] else "waiting", "kept": x["kept"],
                                       "makes_image": x["make_image"], "attempts": 0}
            b = {"id": new_id(), "status": "running", "created_at": now(), "finished_at": None,
                 "pause_reason": None, "message": None,
                 "theme_version": p["theme"]["approved"]["version"],
                 "image_model": plan["image_model"]["id"], "video_model": plan["video_model"]["id"],
                 "base_image_id": plan["consistency"]["base_image_id"], "denoise": plan["consistency"]["denoise"],
                 "music_reference_id": plan["music_reference_id"], "end_card": end_card_choice(payload),
                 "shot_seconds": plan["clip_seconds"], "expected_seconds": plan["video_seconds"],
                 "estimate": {k: plan[k] for k in ("shot_count", "shots_to_make", "images_to_make", "clips_to_make",
                                                   "estimate_seconds", "finishes_in_seconds")},
                 "shots": shots, "export_id": None, "exports": []}
            if old.get("exports"):
                b["exports"] = list(old["exports"])
            p["build"] = b
            self.projects.log(p, f"Making the rest of the video: {plan['shots_to_make']} of {plan['shot_count']} "
                                 f"shots with {plan['image_model']['name']} and {plan['video_model']['name']} "
                                 f"(about {max(1, round(plan['finishes_in_seconds'] / 60))} min).")
        self.projects.mutate(pid, fn)
        self._build_tick(pid)
        self._advance(pid)
        return self.projects.get(pid)

    # -- pause, resume, cancel -------------------------------------------------------------------
    def _build(self, p: dict) -> dict:
        b = p.get("build")
        if not b:
            raise ProjectError("The rest of the video hasn't been started yet.")
        return b

    def _build_hold(self, p: dict, b: dict) -> None:
        """Stop starting new work: drop its waiting director turns, take its jobs out of the GPU queue
        (they stay queued on the project and go back in on Resume). A running job finishes."""
        p["pending"] = [x for x in p.get("pending", []) if x.get("running") or x.get("build_id") != b["id"]]
        with self._qcond:
            self._queue[:] = [(q_pid, cid) for q_pid, cid in self._queue
                              if q_pid != p["id"] or not (find_candidate(p, cid)[1] or {}).get("build_id") == b["id"]]

    def _build_pause(self, p: dict, b: dict, reason: str, message: str) -> None:
        b.update(status="paused", pause_reason=reason, message=message, paused_at=now())
        self._build_hold(p, b)
        self.projects.log(p, message)

    def pause_build(self, pid: str) -> dict:
        def fn(p):
            b = self._build(p)
            if b["status"] == "paused":
                return
            if b["status"] != "running":
                raise ProjectError("Only a build that is running can be paused.")
            self._build_pause(p, b, "you", "Paused by you. The job running now finishes; nothing new starts until "
                                           "you press Resume. Finished shots are kept.")
        self.projects.mutate(pid, fn)
        return self.projects.get(pid)

    def resume_build(self, pid: str) -> dict:
        p0 = self.projects.get(pid)
        if p0 is None:
            raise NotFound(pid)

        def fn(p):
            b = self._build(p)
            if b["status"] == "running":
                return
            if b["status"] not in ("paused", "failed"):
                raise ProjectError("There is nothing to resume: start the rest of the video again, or redo a shot.")
            self._build_gate(p)
            self._build_sync_theme(p, b)
            b.update(status="running", pause_reason=None, message=None, resumed_at=now())
            self.projects.log(p, "Carrying on with the rest of the video.")
        self.projects.mutate(pid, fn)
        self._build_tick(pid)
        self._advance(pid)
        return self.projects.get(pid)

    def _build_sync_theme(self, p: dict, b: dict) -> None:
        """On Resume: carry on with the theme approved now. When it was changed and approved again,
        the build takes its image and video model and version, and its shot list: shots it added
        are made too, shots it dropped go (``_build_tick``). Finished shots are kept; a shot still on
        its way starts again with the new models (its queued or running jobs are cancelled)."""
        img_m, vid_m = self._build_models(p)
        version = p["theme"]["approved"]["version"]
        changed = (b.get("theme_version"), b.get("image_model"), b.get("video_model")) != \
            (version, img_m["id"], vid_m["id"])
        if changed:
            for s in p["shots"]:
                st = b["shots"].get(s["id"])
                if not st or st.get("kept") or st["state"] in ("done", "failed"):
                    continue
                for c in s["images"] + s["videos"]:
                    if c.get("build_id") == b["id"] and c["id"] in (st.get("image_id"), st.get("video_id")) \
                            and c["status"] in ACTIVE:
                        if c["status"] == "queued":
                            c.update(status="cancelled", stage="cancelled", finished_at=now())
                        else:
                            self._cancel_candidate(p, c)
                # A new image too when the build was making one: the old one has the old model and look.
                remake = bool(st.get("makes_image"))
                st.update(state="waiting", video_id=None, gen=st.get("gen", 0) + 1,
                          new_image=remake or st.get("new_image", False))
                if remake:
                    st["image_id"] = None
        added = 0
        for x in self._build_todo(p)["shots"]:
            if x["shot_id"] not in b["shots"]:
                b["shots"][x["shot_id"]] = {"state": "done" if x["kept"] else "waiting", "kept": x["kept"],
                                           "makes_image": x["make_image"], "attempts": 0}
                added += not x["kept"]
        if changed or added:
            n = len(p["shots"])
            b.update(theme_version=version, image_model=img_m["id"], video_model=vid_m["id"],
                     expected_seconds=round(n * (b.get("shot_seconds") or self.clip_seconds())
                                            + (END_CARD_SECONDS if (wants_end_card(p["brief"]) if b.get("end_card") is None
                                                                    else b["end_card"]) else 0), 1))
            self.projects.log(p, f"The build follows the theme approved now (version {version}): {img_m['name']} "
                                 f"and {vid_m['name']}, {n} shots" + (f", {added} added" if added else "")
                                 + ". Finished shots are kept.")

    def cancel_build(self, pid: str) -> dict:
        """Stop the build: nothing new starts, queued and running jobs are cancelled. Finished shots
        (their images and clips) are kept; starting again makes only what is still missing."""
        bid: list = []

        def fn(p):
            b = self._build(p)
            if b["status"] not in BUILD_OPEN + ("needs_retry", "failed"):
                return
            self._build_hold(p, b)
            p["pending"] = [x for x in p.get("pending", []) if x.get("build_id") != b["id"] or x.get("running")]
            for s in p["shots"]:
                for c in s["images"] + s["videos"]:
                    if c.get("build_id") == b["id"] and c["status"] in ACTIVE:
                        if c["status"] == "queued":   # not in the GPU queue any more (held above)
                            c.update(status="cancelled", stage="cancelled", finished_at=now())
                        else:
                            self._cancel_candidate(p, c)
            made = sum(st["state"] == "done" and not st.get("kept") for st in b["shots"].values())
            b.update(status="cancelled", pause_reason=None, finished_at=now(),
                     message=f"Cancelled. {made} finished shot{'s' if made != 1 else ''} kept.")
            self.projects.log(p, b["message"])
            bid.append(b["id"])
        self.projects.mutate(pid, fn)
        # The director call for one of its shots is stopped too (the Claude CLI process ends).
        if bid:
            self.stop_director(pid, lambda live: live.get("build_id") == bid[0])
        return self.projects.get(pid)

    # -- one shot again ----------------------------------------------------------------------------
    def _reopen(self, p: dict, b: dict) -> None:
        if b["status"] in ("done", "needs_retry", "failed"):
            b.update(status="running", pause_reason=None, message=None, finished_at=None)

    def retry_build_shot(self, pid: str, sid: str) -> dict:
        """Try a failed shot again, from the step that failed (its image is kept when only the clip failed)."""
        def fn(p):
            b = self._build(p)
            st = b["shots"].get(sid)
            self._shot(p, sid)
            if not st or st["state"] != "failed":
                raise ProjectError("Only a failed shot can be retried. To make a finished shot again, redo it.")
            if b["status"] == "cancelled":
                raise ProjectError("The build was cancelled. Start the rest of the video again: finished shots are kept.")
            self._build_gate(p)
            again = st.get("failed_step") == "image"
            st.update(state="waiting", error=None, failed_step=None, attempts=st.get("attempts", 0) + 1,
                      new_image=again or st.get("new_image", False), video_id=None)
            if again:
                st["image_id"] = None
            self._reopen(p, b)
            self.projects.log(p, f"Trying shot {self._shot(p, sid)['index'] + 1} again.")
        self.projects.mutate(pid, fn)
        self._build_tick(pid)
        self._advance(pid)
        return self.projects.get(pid)

    def redo_build_shot(self, pid: str, sid: str, start: str = "image") -> dict:
        """Make one shot again (a new image and clip, or only a new clip from its image) without
        redoing the rest. The shot's current image and clip stay picked until the new ones are done."""
        if start not in ("image", "clip"):
            raise ProjectError('from must be "image" or "clip".')

        def fn(p):
            b = self._build(p)
            s = self._shot(p, sid)
            if b["status"] == "cancelled":
                raise ProjectError("The build was cancelled. Start the rest of the video again: finished shots are kept.")
            if b["status"] == "joining":
                raise ProjectError("The shots are being joined into the video right now. Redo the shot when that's done.")
            self._build_gate(p)
            st = b["shots"].setdefault(sid, {"state": "done", "attempts": 0})
            if st["state"] in IN_PROGRESS:
                raise ProjectError("That shot is being made right now.")
            img = None
            if start == "clip":
                _, img = find_candidate(p, st.get("image_id") or "")
                img = img if _usable(img) else _chosen(s, "image")
                if not img:
                    raise ProjectError("That shot has no finished image to make a new clip from. Redo it from the image.")
            st.update(state="waiting", kept=False, error=None, failed_step=None, attempts=st.get("attempts", 0) + 1,
                      new_image=start == "image", makes_image=start == "image",
                      image_id=img["id"] if img else None, video_id=None)
            self._reopen(p, b)
            self.projects.log(p, f"Making shot {s['index'] + 1} again ({'a new image and clip' if start == 'image' else 'a new clip'}).")
        self.projects.mutate(pid, fn)
        self._build_tick(pid)
        self._advance(pid)
        return self.projects.get(pid)

    # -- progress ----------------------------------------------------------------------------------
    def build_view(self, pid: str) -> dict:
        """The build with its progress and the time left (GPU work, one job at a time)."""
        p = self.projects.get(pid)
        if p is None:
            raise NotFound(pid)
        b = p.get("build")
        if not b:
            return {"status": "none", "message": "The rest of the video hasn't been started yet."}
        img_eta = self.eta_seconds(b["image_model"])
        vid_eta = self.eta_seconds(b["video_model"])
        left = 0.0
        for x in b["shots"]:
            if x["kept"] or x["state"] in ("done", "failed"):
                continue
            prog = x.get("progress") or 0.0
            if x["state"] in ("waiting", "image_prompts"):
                left += (img_eta if x["makes_image"] else 0) + vid_eta
            elif x["state"] == "image":
                left += img_eta * (1 - prog) + vid_eta
            elif x["state"] == "clip_prompts":
                left += vid_eta
            else:
                left += vid_eta * (1 - prog)
        if b["status"] in ("running", "paused", "joining"):
            left += JOIN_SECONDS
        return {**b, "remaining_seconds": round(left)}

    # -- the engine --------------------------------------------------------------------------------
    def _build_fail(self, p: dict, st: dict, step: str, message: str) -> None:
        st.update(state="failed", failed_step=step, error=message or "It failed.", failed_at=now())
        sid = next((sid for sid, x in p["build"]["shots"].items() if x is st), None)
        n = next((s["index"] + 1 for s in p["shots"] if s["id"] == sid), "?")
        self.projects.log(p, f"Shot {n} failed ({'image' if step == 'image' else 'clip'}): {st['error']} "
                             f"The other shots carry on; retry this one when you like.")

    def _build_tick(self, pid: str) -> None:
        """Take the build's next steps (see the module docstring). Safe to call at any time."""
        enqueue, join = [], None
        with self.projects.lock:
            try:
                p = self.projects.raw(pid)
            except KeyError:
                return
            b = p.get("build")
            if not b or b["status"] != "running":
                return
            if theme_status(p) != "approved":
                self._build_pause(p, b, "theme", "Paused: the theme is no longer approved (it was changed, or the "
                                                 "concept was). Approve the theme again, then press Resume. "
                                                 "Finished shots are kept.")
                self.projects._save(p)
                return
            shot_ids = {s["id"] for s in p["shots"]}
            for sid in [sid for sid in b["shots"] if sid not in shot_ids]:
                del b["shots"][sid]              # the shot was deleted
            waiting = {(x.get("shot_id"), x.get("step")) for x in p.get("pending", [])
                       if x.get("t") == "build" and x.get("build_id") == b["id"]}
            for s in p["shots"]:
                st = b["shots"].get(s["id"])
                if st:
                    self._build_step(p, b, s, st, enqueue, waiting)
            states = [st["state"] for st in b["shots"].values()]
            if all(x == "done" for x in states):
                b.update(status="joining", message="Joining the shots into one video.")
                join = b["id"]
            elif all(x in ("done", "failed") for x in states):
                failed = [s["index"] + 1 for s in p["shots"] if (b["shots"].get(s["id"]) or {}).get("state") == "failed"]
                b.update(status="needs_retry", finished_at=now(),
                         message=f"Shot{'s' if len(failed) > 1 else ''} {', '.join(map(str, failed))} failed; the "
                                 f"others are done. Retry {'them' if len(failed) > 1 else 'it'} to finish the video.")
                self.projects.log(p, b["message"])
            self.projects._save(p)
        if enqueue:
            self._enqueue(pid, enqueue)
        if join:
            self._build_join(pid, join)

    def _build_step(self, p: dict, b: dict, s: dict, st: dict, enqueue: list, waiting: set) -> None:
        pid = p["id"]
        if st["state"] == "waiting":
            _, img = find_candidate(p, st.get("image_id") or "")
            if not _usable(img):
                img = None if st.get("new_image") else _chosen(s, "image")
            if img:
                st.update(state="clip_prompts", image_id=img["id"])
            else:
                st.update(state="image_prompts", makes_image=True, image_id=None)
        if st["state"] in ("image_prompts", "clip_prompts"):
            step = st["state"].split("_")[0]
            if (s["id"], step) not in waiting:
                p.setdefault("pending", []).append({"id": new_id(), "t": "build", "build_id": b["id"], "shot_id": s["id"],
                                                    "step": step, "created_at": now(), "running": False})
                waiting.add((s["id"], step))
            return
        if st["state"] not in ("image", "clip"):
            return
        step = st["state"]
        cid = st.get("image_id" if step == "image" else "video_id")
        c = next((c for c in s["images" if step == "image" else "videos"] if c["id"] == cid), None)
        if not c:
            self._build_fail(p, st, step, f"The {'image' if step == 'image' else 'clip'} was deleted.")
        elif c["status"] == "done":
            if step == "image":
                if not s.get("chosen_video_id"):
                    # Picked now, so it is kept if the build is cancelled. A shot being redone keeps
                    # its old image and clip picked until the new clip is done.
                    s["chosen_image_id"] = c["id"]
                st["state"] = "clip_prompts"
                self._build_step(p, b, s, st, enqueue, waiting)
            else:
                s["chosen_image_id"], s["chosen_video_id"] = st["image_id"], c["id"]
                st.update(state="done", finished_at=now(), new_image=False)
        elif c["status"] == "failed":
            self._build_fail(p, st, step, c.get("error") or "")
        elif c["status"] == "cancelled":
            self._build_fail(p, st, step, "It was cancelled.")
        elif c["status"] == "queued":
            with self._qcond:
                queued = (pid, cid) in self._queue or self._running == (pid, cid)
            if not queued and cid not in enqueue:
                enqueue.append(cid)       # held while paused, or after a restart

    def _build_live(self, p: dict, bid: str, sid: str, state: str, gen: int | None = None):
        """(build, shot state, shot) when the director's answer still belongs to this step, else Nones.
        ``gen``: the shot's restart count when the call started (a shot restarted since, e.g. for a
        newly approved theme, is in the same state again but the answer is for the old one)."""
        b = p.get("build") or {}
        st = (b.get("shots") or {}).get(sid)
        s = next((x for x in p["shots"] if x["id"] == sid), None)
        if b.get("id") != bid or b.get("status") not in ("running", "paused") or not st or st["state"] != state or not s:
            return None, None, None
        if gen is not None and st.get("gen", 0) != gen:
            return None, None, None
        return b, st, s

    def _base_pictures(self, pid: str, p: dict) -> list[tuple[str, bytes, str]]:
        out = []
        for c in self._build_base_images(p)[:BASE_PICTURES]:
            v = self._asset_for_vision(pid, c)
            if v:
                out.append((f"Approved image from the first shot (model: {self._model_label(c)}). Every shot is made "
                            f"to match it: the same look, light, colours and recurring people or objects.", v[0], v[1]))
        return out

    def _start_build_step(self, p: dict, item: dict) -> bool:
        """Run one director turn of the build: the image prompt of a shot, or its motion prompt."""
        pid, sid, step, bid = p["id"], item.get("shot_id"), item.get("step"), item.get("build_id")
        want = "image_prompts" if step == "image" else "clip_prompts"
        b = p.get("build") or {}
        if b.get("id") != bid or b.get("status") != "running":
            return False
        b, st, s = self._build_live(p, bid, sid, want)
        if st is None:
            return False
        gen = st.get("gen", 0)
        model = self.registry.get(b["image_model"] if step == "image" else b["video_model"])
        if not model:
            self._build_fail(p, st, step, f"The theme's {step if step == 'image' else 'video'} model is no longer "
                                          f"known. Choose another one in the theme and approve it again.")
            # Nothing else will tick the build for this shot: move on now (needs_retry when the rest is done).
            if item in p.get("pending", []):
                p["pending"].remove(item)
            self._build_tick(pid)
            return False
        total = len(p["shots"])
        n = s["index"] + 1

        if step == "image":
            def work(d, snap):
                concept = self._shot_concept(snap, sid)
                refs = self._references(snap["brief"])
                pics = self._reference_images(refs) + self._base_pictures(pid, snap)
                shot = self._shot(snap, sid)
                if needs_look(concept):
                    res = d.plan_and_image_prompts(snap["brief"], refs, concept, shot, [model], pics)
                else:
                    res = d.image_prompts(snap["brief"], refs, concept, shot, [model], pics)
                return normalise_prompts(res, [model])

            def done(p2, prompts):
                b2, st2, s2 = self._build_live(p2, bid, sid, want, gen)
                if st2 is None:
                    return            # cancelled, redone or deleted while the director wrote
                st2["timeouts"] = 0
                pr = prompts.get(model["id"]) or {}
                s2["image_prompts"].update(prompts)
                base = b2.get("base_image_id")
                _, base_c = find_candidate(p2, base or "")
                extra = {"init_image_id": base, "denoise": b2["denoise"]} if base and _usable(base_c) else {}
                # The same person and the same bottle in every shot that shows them (task 06f).
                thing_refs = self.shot_thing_refs(p2, s2, model, has_base=bool(extra.get("init_image_id")))
                if thing_refs:
                    extra["reference_image_ids"] = thing_refs
                c = new_candidate("image", model["id"], pr.get("prompt", ""), pr.get("negative_prompt", ""),
                                  build_id=bid, **extra)
                s2["images"].append(c)
                st2.update(state="image", image_id=c["id"])
                if b2["status"] == "running":
                    self._enqueue(pid, [c["id"]])
        else:
            image_id = st["image_id"]

            def work(d, snap):
                shot = self._shot(snap, sid)
                _, still_c = find_candidate(snap, image_id)
                still = self._asset_for_vision(pid, still_c) if still_c else None
                # The same motion rules as the example clips: the main action under way from the start.
                return first_takes(self._motion_prompts(d, snap, sid, [model], still, {model["id"]: 1}))

            def done(p2, prompts):
                b2, st2, s2 = self._build_live(p2, bid, sid, want, gen)
                if st2 is None:
                    return
                st2["timeouts"] = 0
                pr = prompts.get(model["id"]) or {}
                s2["video_prompts"].update(prompts)
                c = new_candidate("video", model["id"], pr.get("prompt", ""), pr.get("negative_prompt", ""),
                                  source_image_id=image_id, motion_intensity=pr.get("motion_intensity") or "medium",
                                  motion_summary=pr.get("summary") or "", build_id=bid)
                s2["videos"].append(c)
                st2.update(state="clip", video_id=c["id"])
                if b2["status"] == "running":
                    self._enqueue(pid, [c["id"]])

        def failed(p2, message):
            b2, st2, _ = self._build_live(p2, bid, sid, want, gen)
            if st2 is None:
                return
            err = p2.get("last_error") or {}
            reason = err.get("reason")
            if reason == "budget":
                # The monthly limit stopped the call before it was sent: pause, keep every finished shot.
                if b2["status"] == "running":
                    self._build_pause(p2, b2, "budget",
                                      f"Paused at shot {n} of {total}: the director's monthly limit is reached, so it "
                                      f"wasn't asked for this shot (nothing was charged). Finished shots are kept. "
                                      f"Raise the monthly limit in Settings, or wait for next month, then press "
                                      f"Resume. ({message})")
                return
            if reason == "plan_limit":
                # The plan's usage limit (a CLI director): pause, keep every finished shot.
                product = "ChatGPT" if err.get("provider") == "codex_cli" else "Claude"
                if b2["status"] == "running":
                    self._build_pause(p2, b2, "plan_limit",
                                      f"Paused at shot {n} of {total}: your {product} plan's usage limit is reached, so "
                                      f"the director couldn't write this shot. Finished shots are kept. Press Resume "
                                      f"once the limit resets. ({message})")
                return
            if reason == "timeout":
                st2["timeouts"] = st2.get("timeouts", 0) + 1
                if st2["timeouts"] >= TIMEOUTS_TO_FAIL:
                    # The same shot timed out twice in a row: it is likely this shot, so fail only it.
                    st2["timeouts"] = 0
                    self._build_fail(p2, st2, step, f"{message} (the second time in a row for this shot)")
                    return
            else:
                st2["timeouts"] = 0
            if reason in PAUSE_ON:
                # Not this shot's fault (signed out, not installed, no connection, busy servers, a slow
                # answer): every shot would likely fail the same way, so pause instead and let the person
                # sort it out (or just wait a minute) and press Resume.
                if b2["status"] == "running":
                    hint = "Press Resume in a minute." if reason in ("busy", "timeout", "checking") else \
                        "Press Resume when that's sorted."
                    self._build_pause(p2, b2, reason, f"Paused at shot {n} of {total}: {message} Finished shots are "
                                                      f"kept. {hint}")
                return
            self._build_fail(p2, st2, step, message)

        def done_then_tick(p2, prompts):
            done(p2, prompts)
            self._build_tick(pid)

        def failed_then_tick(p2, message):
            failed(p2, message)
            self._build_tick(pid)

        self._mark_running(p, item)
        what = "image prompt" if step == "image" else "motion prompt"
        try:
            self._run_director(pid, "image_prompts" if step == "image" else "video_prompts",
                               f"Writing the {what} for shot {n} of {total}", work, done_then_tick,
                               pending_id=item["id"], error_extra={"shot_id": sid, "build_id": bid},
                               on_error=failed_then_tick)
        except ProjectError:
            item["running"] = False
            raise
        return True

    def _build_join(self, pid: str, bid: str) -> None:
        p = self.projects.get(pid)
        b = (p or {}).get("build") or {}
        if b.get("id") != bid:
            return
        body = {"shot_ids": [s["id"] for s in p["shots"] if s.get("chosen_video_id")],
                "shot_seconds": b.get("shot_seconds") or self.clip_seconds()}
        if b.get("music_reference_id"):
            body["music_reference_id"] = b["music_reference_id"]
        if b.get("end_card") is not None:
            body["end_card"] = bool(b["end_card"])
        try:
            self.export(pid, body, build_id=bid)
        except (ProjectError, KeyError) as e:
            def fn(p2):
                b2 = p2.get("build") or {}
                if b2.get("id") == bid and b2.get("status") == "joining":
                    b2.update(status="failed", finished_at=now(), message=f"The shots couldn't be joined: {e}")
                    self.projects.log(p2, b2["message"])
            try:
                self.projects.mutate(pid, fn)
            except KeyError:
                pass

    def _build_joined(self, p: dict, bid: str, export_id: str, result: dict) -> None:
        """Called (under the lock) when the build's export finishes."""
        b = p.get("build") or {}
        if b.get("id") != bid or b.get("status") != "joining":
            return   # cancelled, or a shot is being redone: a newer join follows
        b.setdefault("exports", []).append(export_id)
        if result.get("status") == "done":
            secs = result.get("duration")
            b.update(status="done", export_id=export_id, finished_at=now(), duration=secs,
                     message="The video is ready" + (f": {secs:.1f} s" if secs else "") + f" from {len(b['shots'])} shots."
                     + (f" {result['note']}" if result.get("note") else ""))
        else:
            b.update(status="failed", finished_at=now(),
                     message=f"The shots are made but joining them failed: {result.get('error')} Press Resume to try the join again.")
        self.projects.log(p, b["message"])

