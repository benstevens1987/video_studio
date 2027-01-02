/* Video Studio · browser app (no build step, no outside scripts).
 *
 * Screens: Home (describe a video + saved videos), My videos, Images (step 1), Example clips (step 2).
 * Only routes documented in docs/API.md are used. Live updates arrive over /api/events (SSE).
 *
 * The URL is the source of truth for where you are (/v/<project>/images, /v/<project>/clips), and all
 * decisions are stored on the server (candidate.approval, picked clip = chosen_video_id), so reloading
 * returns to the same place. Work that must wait for the director (clips for several approved images,
 * "ask for a change") is queued on the server (project.pending, project.clip_rounds) and carries on with
 * the page closed. Step lists an older version of this page left in localStorage are sent to the server.
 */
(() => {
  "use strict";

  // ---------------------------------------------------------------------------------------------
  // step logic: small pure functions (no DOM, no network), tested by tests/js/app_logic.test.js
  // ---------------------------------------------------------------------------------------------
  const Logic = (() => {
    const ACTIVE_ST = new Set(["queued", "running"]);
    // The hero shot: where images and example clips are explored, remembered by id (hero_shot_id) so
    // moving shots around can't put another shot on screen. The first shot only for older projects, as
    // on the server (projects.hero_shot).
    const heroShot = (p) => {
      const shots = (p && p.shots) || [];
      return shots.find((s) => p.hero_shot_id && s.id === p.hero_shot_id) || shots[0] || null;
    };
    const firstShot = heroShot;
    const SETUP_ACTIONS = ["image_prompts", "concepts"];
    const CLIP_ACTIONS = ["video_prompts", "refine"];

    // Example clips made from the given image: finished or on the way (not cancelled, not failed).
    function clipsMadeFrom(shot, imageId) {
      return ((shot && shot.videos) || []).filter((v) => v.source_image_id === imageId && v.status !== "cancelled" && v.status !== "failed");
    }

    // Warning to confirm before rejecting an image that already has example clips (null: no warning).
    function rejectImageWarning(shot, image) {
      const n = clipsMadeFrom(shot, image.id).length;
      if (!n) return null;
      return `This image already has ${n === 1 ? "1 example clip" : `${n} example clips`}. ` +
        "The clips are kept, but you can't make more from this image. Reject it anyway?";
    }

    // Which image must be selected before picking this clip: its source image, only if it still exists.
    function sourceImageToSelect(shot, clip) {
      const src = clip && clip.source_image_id;
      if (!src || !shot || shot.chosen_image_id === src) return null;
      const img = (shot.images || []).find((c) => c.id === src);
      return img && img.status === "done" ? src : null;
    }

    // A failed attempt to pick a clip: a permanent error (the server refused it) blocks that clip;
    // a temporary one (can't reach the studio, director busy, server error) only pauses it briefly.
    const PICK_RETRY_MS = 20000;
    function pickFailure(err, now) {
      const status = err && err.status;
      const busy = status === 400 && /busy/i.test((err && err.message) || "");
      const permanent = status === 404 || (status === 400 && !busy);
      return { until: permanent ? null : now + PICK_RETRY_MS };
    }
    function pickBlocked(failed, id, now) {
      const f = failed && failed.get(id);
      return !!f && (f.until == null || f.until > now);
    }

    // The approved clip to make the shot's picked clip, if none is picked yet. Clips whose pick was
    // refused are skipped so a broken one isn't retried on every update; after a temporary error the
    // clip is tried again once the short pause is over.
    function clipToReconcile(shot, hidden = new Set(), failed = new Map(), now = 0) {
      if (!shot || shot.chosen_video_id) return null;
      const ok = (shot.videos || []).filter((v) => v.favorite && v.status === "done" && !hidden.has(v.id) && !pickBlocked(failed, v.id, now));
      return ok.length ? ok[ok.length - 1] : null;
    }

    const needsSetup = (p) => {
      const shot = firstShot(p);
      return !shot || (!shot.images.length && !Object.keys(shot.image_prompts || {}).length);
    };
    // The director's last failure was while starting the image round.
    const setupError = (p) => !!(p && p.last_error && SETUP_ACTIONS.includes(p.last_error.action));

    // What to do about a project that has no image round yet:
    //   none    it already has one          choose  several concepts, none chosen: ask, never guess
    //   wait    the director is busy        blocked a start failed: show it, retry only when asked
    //   start   start the image round now (a single concept is picked by itself)
    // The scene review (task 06f): one plain line per thing that doesn't match its approved picture.
    function sceneCheckLines(review) {
      return ((review && review.things) || []).filter((x) => !x.matches)
        .map((x) => `${x.name}: ${x.problem || "doesn’t match the approved picture."}`);
    }
    function setupAction(p, { failure = null, force = false } = {}) {
      if (!p || !needsSetup(p)) return "none";
      if (!p.concept_id && (p.concepts || []).length > 1) return "choose";
      if (p.busy) return "wait";
      if (!force && (failure || setupError(p))) return "blocked";
      // Concept and shot ready: the person ticks the image models first (never started by itself).
      if (!force && p.concept_id && firstShot(p) && (p.concepts || []).some((c) => c.id === p.concept_id)) return "models";
      return "start";
    }

    // The chooser's footer: of the ticked models, the quick ones run now and the stronger ones wait for
    // "Try the stronger model"; only stronger ones ticked: they run now (the server's first_round).
    function chooserPlan(choices, ticked) {
      const on = new Set(ticked || []);
      const quick = ((choices && choices.quick) || []).filter((r) => on.has(r.id));
      const heavy = ((choices && choices.heavy) || []).filter((r) => on.has(r.id));
      const now = quick.length ? quick : heavy;
      const n = (choices && choices.variations) || 1;
      // Each picture, plus once per model the time a first picture took to load it (when it isn't loaded now).
      const seconds = now.reduce((t, r) => t + (r.eta_seconds || 0) * n + (r.loaded ? 0 : r.load_seconds || 0), 0);
      return { model_ids: now.map((r) => r.id), later: quick.length ? heavy.length : 0, image_count: now.length * n,
        estimate_seconds: seconds, heavy_only: !quick.length && heavy.length > 0, timed: now.every((r) => r.timed) };
    }
    // "About 2 min per image · Not timed on this Mac yet". A first image also loads the model from disk:
    // when that was timed it is said ("the first one about 3 min more"), and a time measured only on first
    // images says it includes loading.
    function loadNote(r) {
      if (r && r.first_only) return " (timed only on first images, with loading the model)";
      return r && r.load_seconds >= 30 ? ` (the first one about ${mins(r.load_seconds)} more, to load the model)` : "";
    }
    function perImageText(r) {
      if (!r) return "";
      return `About ${mins(r.eta_seconds)} per image${loadNote(r)}` + (r.timed ? " · Measured on this Mac" : " · Not timed on this Mac yet");
    }
    // Which notice goes above the images after a round (GET /images/plan): fixes (B: the review found no
    // picture good enough), stronger (C: nothing approved), busy (stronger images on their way), add (no
    // stronger model installed: what to add) or null. Never B and C together, never started by itself.
    function imageOffer(plan) {
      if (!plan || plan.stage === "choose") return null;
      const st = plan.stronger || {};
      if (st.state === "busy") return { kind: "busy", stronger: st };
      if (plan.stage !== "done" || plan.approved > 0 || !plan.finished) return null;
      const v = plan.verdict;
      if (v && !v.good_enough && plan.fixes) return { kind: "fixes", flaw: v.flaw || "", fixes: plan.fixes, stronger: st };
      if (st.state === "offer") return { kind: "stronger", stronger: st };
      if (st.state === "add") return { kind: "add", stronger: st };
      return null;
    }
    // "About 5 min per image, 20 min in total" (+ "not timed on this Mac yet").
    function strongerLine(st) {
      const m = st && st.model;
      if (!m) return "";
      const total = st.image_count > 1 ? `, ${mins(st.estimate_seconds)} in total` : "";
      return `About ${mins(m.eta_seconds)} per image${total}` + (m.timed ? loadNote(m) : " (not timed on this Mac yet)");
    }

    // Which concept to use when starting: the one asked for, the only one there is, a new one made from
    // the description (no concepts yet), or ask (several). Never a missing id.
    function conceptPlan(p, requested = null) {
      if (requested) return { select: requested };
      const cs = (p && p.concepts) || [];
      if (cs.length === 1 && cs[0].id) return { select: cs[0].id };
      if (!cs.length) return { custom: true };
      return { ask: true };
    }

    // What "Try again" on a director error on the images screen does: restart setup, make a new image
    // round, or nothing (no button) — e.g. while a concept still has to be chosen.
    function errorRetry(p, setup) {
      if (!setupError(p) || setup === "choose") return null;
      return setup !== "none" ? "setup" : "images";
    }

    // The concept a "custom concept" call just added.
    function newConceptId(beforeIds, concepts) {
      const before = new Set(beforeIds);
      const added = (concepts || []).filter((c) => !before.has(c.id));
      return added.length ? added[added.length - 1].id : null;
    }

    // Retrying a failed clip round: the step for the image that round was for (null if it's gone).
    function clipRoundRetry(p, roundImageId) {
      const shot = firstShot(p);
      if (!shot || !roundImageId) return null;
      const img = shot.images.find((c) => c.id === roundImageId && c.status === "done");
      return img ? { t: "clips", image: img.id } : null;
    }

    // The director's last error belongs to a clip round's image: its notice is the round's own (shown,
    // dismissed or retried there), so it must never come back as the general notice. Compared with
    // every failure on every round, not only the ones still shown, and with images waiting for the
    // director again (a retry while the director was busy clears the round's failure first).
    function errorOnClipRound(p, waitingImageIds = []) {
      const err = p && p.last_error;
      if (!err || !err.image_id || err.action !== "video_prompts") return false;
      const rounds = [...((p.exploration && p.exploration.clip_rounds) || []), ...(p.clip_rounds || [])];
      if (rounds.some((r) => (r.failed_images || []).some((f) => f.image_id === err.image_id)
        || (r.failures && r.failures[err.image_id]))) return true;
      const waiting = new Set([...waitingImageIds,
        ...((p.pending || []).filter((x) => x.t === "clips").map((x) => x.image_id))]);
      return waiting.has(err.image_id);
    }

    // The look the director planned for the chosen concept, in one short line (null when there is none).
    function lookSummary(p) {
      const c = p && (p.concepts || []).find((x) => x.id === p.concept_id);
      if (!c || !c.look) return null;
      const clean = (v) => String(v || "").replace(/\s+/g, " ").trim().replace(/[.;]+$/, "");
      const palette = (Array.isArray(c.palette) ? c.palette : []).map(clean).filter(Boolean).join(", ");
      const parts = [clean(c.visual_style), clean(c.mood), palette && `palette: ${palette}`, clean(c.setting)].filter(Boolean);
      return parts.length ? parts.join(" · ") : null;
    }

    // "Cancel clips": drop waiting clip work, cancel the active clips, and keep watching so clips a
    // planning request already in progress adds afterwards are cancelled too.
    function planCancelClips(p, steps) {
      const shot = firstShot(p);
      const videoIds = new Set(((shot && shot.videos) || []).map((v) => v.id));
      return {
        steps: (steps || []).filter((s) => s.t !== "clips" && !(s.t === "feedback" && videoIds.has(s.cid))),
        cancel: ((shot && shot.videos) || []).filter((v) => ACTIVE_ST.has(v.status)).map((v) => v.id),
        watch: { known: [...videoIds] },
      };
    }

    // While a cancel watch is on: which newly added clips to cancel, and whether the watch is over
    // (no clip planning running or about to run). A sealed watch ends as soon as the planning it was
    // for stops, whatever the person has asked for since.
    function lateClipsToCancel(p, watch, { runnerBusy = false } = {}) {
      const shot = firstShot(p);
      const known = new Set((watch && watch.known) || []);
      const cancel = ((shot && shot.videos) || []).filter((v) => !known.has(v.id) && ACTIVE_ST.has(v.status)).map((v) => v.id);
      const planning = !!(p && p.busy && CLIP_ACTIONS.includes(p.busy.action));
      return { cancel, finished: !planning && (!!(watch && watch.sealed) || !runnerBusy) };
    }

    // The person asks for new clips after "Cancel clips": the old watch must never cancel them. If the
    // planning it was for is still running, keep it only for that (sealed); otherwise drop it (null).
    function watchOnNewClipRequest(p, watch) {
      if (!watch) return null;
      const planning = !!(p && p.busy && CLIP_ACTIONS.includes(p.busy.action));
      return planning ? { ...watch, sealed: true } : null;
    }

    // Of these clips, the ones really cancelled (or being cancelled) in this copy of the project.
    function reallyCancelled(p, ids) {
      const shot = firstShot(p);
      const byId = new Map(((shot && shot.videos) || []).map((v) => [v.id, v]));
      return (ids || []).filter((id) => { const v = byId.get(id); return !!v && (v.status === "cancelled" || v.stage === "cancelling"); });
    }

    // Clips are still on their way for this project.
    function clipsActive(p, pendingClipSteps = 0) {
      const shot = firstShot(p);
      if (!shot) return false;
      return shot.videos.some((v) => ACTIVE_ST.has(v.status)) || !!(p.busy && p.busy.action === "video_prompts") || pendingClipSteps > 0;
    }

    // Notifications: keep watching a project while its clips are on the way, whichever page is open;
    // notify once when they stop and at least one finished.
    function notifyStep({ active, watched, enabled, hasDone }) {
      if (active) return { watch: !!enabled, notify: false };
      return { watch: false, notify: !!(watched && enabled && hasDone) };
    }

    // Whether a change event for a project needs fetching it.
    function shouldFetch(pid, { openId = null, hasSteps = false, cancelWatch = false, notifyWatch = false } = {}) {
      return pid === openId || hasSteps || cancelWatch || notifyWatch;
    }

    // After late clips were cancelled: what to store for the watch that was read before cancelling.
    // The stored watch is read again first: if it is gone (the person asked for new clips) or a
    // different one has replaced it, nothing is written, so an old watch never comes back.
    //   { write: false }  or  { write: true, value: watch | null (clear it) }
    function watchAfterCancel(stored, original, cancelledIds, finished) {
      if (!stored || !original || (stored.id || null) !== (original.id || null)) return { write: false };
      if (finished) return { write: true, value: null };
      if (!cancelledIds || !cancelledIds.length) return { write: false };
      const known = [...new Set([...(stored.known || []), ...cancelledIds])];
      return { write: true, value: { ...stored, known } };
    }

    // The approved images "Make example clips" still has to ask clips for: not already waiting, and
    // without a clip made from them (finished or on the way). An image whose clips all failed or were
    // cancelled gets new ones — the same rule as clipsMadeFrom.
    function imagesNeedingClips(shot, approved, steps) {
      const queued = new Set((steps || []).filter((s) => s.t === "clips").map((s) => s.image));
      return (approved || []).filter((c) => !queued.has(c.id) && !clipsMadeFrom(shot, c.id).length);
    }

    // The next request that gets a new project to its first image round:
    //   {custom} make a concept from the description · {select: id} choose that concept (and create
    //   its shots) · {images: shotId} start the image round · {done} nothing left to do ·
    //   {wait} the director is busy · {none: message} nothing can be sent.
    function bootstrapStep(p, requested = null) {
      if (!p) return { none: "This video couldn't be loaded." };
      if (!needsSetup(p)) return { done: true };
      if (!p.concept_id) {
        const plan = conceptPlan(p, requested);
        if (plan.custom) return { custom: true };
        if (plan.select) return { select: plan.select };
        return { none: "Choose the idea to make images for first." };
      }
      const shot = firstShot(p);
      if (!shot) {
        // The concept is chosen but its shots are gone: choosing it again creates them.
        return (p.concepts || []).some((c) => c.id === p.concept_id)
          ? { select: p.concept_id } : { none: "This video has no shot to make images for." };
      }
      if (p.busy) return { wait: true };
      return { images: shot.id };
    }

    // Start the image round: concept, then shot, then images. `send(method, path, body)` returns the
    // fresh project. Each kind of request is sent at most once, so this always ends. `stuck` is set
    // when the project would still start by itself afterwards (nothing was sent, or what was sent
    // didn't start anything): the caller records it so the start isn't retried until asked.
    // `models`: the ticked image models (sent with remember), or null to stop before the images so the
    // person chooses them first; left out, the server uses the remembered choice.
    async function runBootstrap(p, { conceptId = null, send, models } = {}) {
      let cur = p;
      const sent = new Set();
      let none = null;
      for (;;) {
        const step = bootstrapStep(cur, conceptId);
        const kind = step.custom ? "custom" : step.select ? "select" : step.images ? "images" : null;
        if (!kind) { none = step.none || null; break; }
        if (sent.has(kind)) break; // the same request again would change nothing
        if (kind === "images" && models === null) break;   // the chooser comes first
        sent.add(kind);
        if (step.custom) {
          const before = (cur.concepts || []).map((c) => c.id);
          const desc = cur.brief.description || cur.brief.product || cur.name;
          cur = await send("POST", `/api/projects/${cur.id}/concepts/custom`, {
            title: cur.name, logline: desc, shots: [{ description: desc, camera: "" }],
          });
          conceptId = newConceptId(before, cur.concepts);
          if (!conceptId) throw new Error("The idea for this video couldn't be saved. Try again.");
        } else if (step.select) {
          cur = await send("POST", `/api/projects/${cur.id}/concepts/${step.select}/select`);
        } else {
          cur = await send("POST", `/api/projects/${cur.id}/shots/${step.images}/images`,
            models ? { models: [...models], remember: true } : {});
        }
      }
      const stuck = setupAction(cur, { force: models !== null }) === "start"
        ? (none && !sent.size ? none : "The images didn't start. Try again.") : null;
      return { p: cur, sent: [...sent], stuck };
    }

    // The name and brief for a new video from the composer. The name may come from the description;
    // the product never does (a short description is not a product, and a product makes it an advert).
    function nameFrom(text) {
      const first = (text.match(/^[^\n.!?]*/) || [""])[0].trim();
      if (first.length && first.length <= 48) return first;
      const words = text.split(/\s+/).slice(0, 6).join(" ");
      return words.length > 48 ? words.slice(0, 47) + "…" : words + "…";
    }
    function newProjectBody(text, { aspect_ratio = "16:9", duration_seconds = 15, reference_ids = [], video_type = "" } = {}) {
      const description = String(text || "").trim();
      const brief = { description, aspect_ratio, duration_seconds, reference_ids: [...reference_ids] };
      if (video_type) brief.video_type = video_type;
      return { name: nameFrom(description), brief };
    }

    // An error in plain words (the full text stays available as a tooltip).
    const PLAIN_ERRORS = [
      [/out of memory|\bOOM\b|not enough memory|insufficient memory/i,
        "Your Mac ran out of memory making this. Close other apps or pick a smaller model, then try again."],
      [/can.?t reach comfyui|connection refused|urlopen error|failed to establish a new connection/i,
        "Couldn't reach ComfyUI on your Mac. Check it's running, then try again."],
      [/timed out waiting for comfyui/i, "ComfyUI took too long and was stopped. Try again."],
      [/produced no output/i, "ComfyUI finished without making a file. Try again."],
      [/value_not_in_list|not in list|no such file|file not found|missing (model|file)/i,
        "ComfyUI is missing a file this model needs. Check the model is fully downloaded."],
      [/rate.?limit|overloaded|\b529\b|\b429\b/i, "The director is busy right now. Try again in a minute."],
      [/api.?key|authentication|unauthori[sz]ed|\b401\b/i, "The director's API key was refused. Check your Anthropic API key."],
    ];
    function plainError(message, fallback = "Something went wrong while making it.") {
      const raw = String(message || "").trim();
      if (!raw) return fallback;
      for (const [rx, text] of PLAIN_ERRORS) if (rx.test(raw)) return text;
      let lines = raw.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
      // A Python traceback: its last line says what went wrong.
      if (/^Traceback \(most recent call last\)/.test(lines[0] || "")) lines = lines.slice(-1);
      let text = (lines[0] || raw)
        .replace(/^ComfyUI error:\s*/i, "ComfyUI stopped: ")
        .replace(/^(?:[A-Za-z_][\w.]*(?:Error|Exception)):\s*/, "");
      if (text.length > 200) text = text.slice(0, 199).trimEnd() + "…";
      return text;
    }

    // What a clip's take does, in a few words (the director's summary), for the card's note line.
    // Older clips only have an intensity ("Low motion"); a new take says why it was made.
    function clipTakeNote(c) {
      if (!c) return "";
      if (c.quality_of) return "Full quality";   // the same take as its preview, with both stages
      if (c.parent_id) return c.more_movement ? "New take with more movement" : "New take from your change";
      if (c.motion_summary) return c.motion_summary;
      return c.motion_intensity ? `${c.motion_intensity[0].toUpperCase()}${c.motion_intensity.slice(1)} motion` : "";
    }
    // The label from the check after each clip (server: motion_check). Only a label, never a retry.
    function clipMotionFlag(c) {
      const m = c && c.status === "done" && c.motion_check;
      if (!m) return null;
      const alike = (m.alike || []).length > 0;
      if (!m.barely_moves && !alike) return null;
      const bits = [];
      if (m.barely_moves) bits.push("Barely moves");
      if (alike) bits.push("Looks like another take");
      return { text: bits.join(" · "), more: !!m.barely_moves,
        title: `Measured movement ${m.movement} of 255` + (m.barely_moves ? ` (under ${m.still_below})` : "") };
    }
    // "Make it full quality" on a preview: null when it isn't offered (not a preview, or a finished
    // full-quality version of this take exists and wasn't rejected), else whether one is on its way.
    function fullQualityOffer(p, c) {
      if (!c || c.quality !== "preview") return null;
      const versions = ((firstShot(p) || {}).videos || []).filter((v) => v.quality_of === c.id && v.approval !== "rejected");
      if (versions.some((v) => v.status === "done")) return null;
      return { pending: versions.some((v) => ACTIVE_ST.has(v.status)) };
    }
    // "Try again with more movement" already asked for this clip: waiting for the director, or its new
    // take is queued or running. The server refuses a second request; the button says it's on its way.
    function moreMovementPending(p, c) {
      if (!p || !c) return false;
      if ((p.pending || []).some((x) => x.t === "changes" && x.candidate_id === c.id && x.more_movement)) return true;
      return (p.shots || []).some((s) => (s.videos || []).some((v) => v.parent_id === c.id && v.more_movement && ACTIVE_ST.has(v.status)));
    }
    // Minutes for plain sentences inside the step logic ("12 min", "1 h 5 min").
    function mins(seconds) {
      const m = Math.max(1, Math.round((seconds || 0) / 60));
      if (m < 60) return `${m} min`;
      const h = Math.floor(m / 60), r = m % 60;
      return r ? `${h} h ${r} min` : `${h} h`;
    }
    // The note under a clip: a preview says so, then what the take does.
    function clipNote(c) {
      if (!c) return "";
      const bits = [];
      if (c.quality === "preview") bits.push("Preview (first stage only)");
      const take = clipTakeNote(c);
      if (take) bits.push(take);
      return bits.join(" · ");
    }
    // The stronger (heavy) video model's times per quality, for the offer on the clips screen. Honest about
    // times that haven't been measured on this Mac yet.
    function strongerTimes(m) {
      if (!m || !m.qualities) return "";
      const q = m.qualities, parts = [];
      for (const k of ["preview", "full"]) {
        if (!q[k]) continue;
        const range = q[k].range_seconds && !q[k].timed ? ` (${mins(q[k].range_seconds[0])} to ${mins(q[k].range_seconds[1])})` : "";
        parts.push(`${k === "preview" ? "a preview" : "full quality"} about ${mins(q[k].eta_seconds)}${range}`);
      }
      const timed = ["preview", "full"].every((k) => !q[k] || q[k].timed);
      return `Per ${m.clip_seconds || 3}-second clip: ${parts.join(", ")}.` + (timed ? " Measured on this Mac." : " Not timed on this Mac yet, so these are rough.");
    }
    // Whether to offer "Try the stronger model", and whether its clips are already on their way. Offered once
    // the quick model's example clips exist (LTX-Video 2B always goes first), never started by itself.
    function strongerOffer(p, m) {
      const shot = firstShot(p);
      if (!m || !shot) return null;
      const vids = shot.videos || [];
      const quickDone = vids.some((v) => v.model_id !== m.id && v.status === "done");
      const mine = vids.filter((v) => v.model_id === m.id && v.status !== "cancelled" && v.status !== "failed");
      const rounds = (p.clip_rounds || []).filter((r) => (r.model_ids || []).includes(m.id) && r.status !== "cancelled");
      const waiting = (p.pending || []).some((x) => x.t === "clips" && rounds.some((r) => r.id === x.round_id));
      const busy = waiting || mine.some((v) => ACTIVE_ST.has(v.status));
      return { show: quickDone || mine.length > 0, busy, made: mine.filter((v) => v.status === "done").length };
    }
    // What a running job's overlay says: its stage, then the time left, or that it is taking longer than
    // expected with the time so far (a long decode sends no progress, so the bar alone can't tell).
    function runningText(cand, q, fallbackLeft) {
      const stage = cand && cand.stage && !["sampling", "running"].includes(cand.stage) ? cand.stage : "";
      const label = stage ? stage[0].toUpperCase() + stage.slice(1) : "";
      if (q && q.over_estimate) return `${label ? label + " · " : ""}Taking longer than expected (${mins(q.elapsed_seconds)} so far)`;
      const left = q ? q.eta_seconds : fallbackLeft;
      const leftText = left < 45 ? "less than a minute left" : `about ${mins(left)} left`;
      return label ? `${label} · ${leftText}` : leftText[0].toUpperCase() + leftText.slice(1);
    }
    // One job's expected time from the model list: a clip of a model with qualities (LTX 2.5) by its own
    // quality (a preview is about a third of full quality), else the model's time.
    function clipEta(m, quality) {
      if (!m) return 60;
      const q = quality && m.quality_seconds && m.quality_seconds[quality];
      return q || m.avg_seconds || m.est_seconds || 60;
    }
    // "Make pictures" on the things list: the count and time the server gives for the ticked models (it
    // makes at most two per thing, quick ones first), never a guess from the chooser's own numbers.
    // ``ticked``: how many models are ticked, or null when the chooser hasn't loaded (the server's default).
    // A plan the server couldn't give (``plan.error``) never leaves the footer on "Working out the time…":
    // the reason is shown and the button stays usable (the server checks again when it is pressed).
    function thingEstimate(plan, todo, ticked) {
      if (!todo) return { n: 0, seconds: 0, waiting: false };
      if (ticked === 0) return { n: 0, seconds: 0, waiting: false };
      if (plan && plan.error) return { n: 0, seconds: 0, waiting: false, error: plan.error };
      if (!plan) return { n: 0, seconds: 0, waiting: true };
      return { n: plan.picture_count || 0, seconds: plan.estimate_seconds || 0, waiting: false, model_ids: plan.model_ids || [] };
    }
    // How long to wait before asking again after a failed request: 2 s, 4 s, 8 s … at most a minute.
    function retryDelay(failures) {
      const n = Math.max(1, failures | 0);
      return Math.min(60000, 1000 * 2 ** n);
    }
    // "A", "A and B", "A, B and C".
    function joinNames(names) {
      const list = (names || []).filter(Boolean);
      if (list.length < 2) return list[0] || "";
      return `${list.slice(0, -1).join(", ")} and ${list[list.length - 1]}`;
    }
    // The line under the model choice for pictures of things: which models, how many pictures, how long.
    // ``plan``: the server's answer (GET /things/pictures) for the ticked models.
    function thingModelsLine(plan) {
      if (!plan || plan.error) return "";
      const gone = new Set(plan.missing || []);
      const names = joinNames((plan.models || []).map((m) => (m.missing || gone.has(m.name) ? `${m.name} (missing)` : m.name)));
      if (!names) return "";
      const n = plan.picture_count || 0;
      const count = `${n} ${n === 1 ? "picture" : "pictures"}`;
      const how = plan.chosen_by === "default" ? " (two quick models; tick others to change)" : "";
      return `With ${names}${how}: ${count} · about ${mins(plan.estimate_seconds || 0)} on this Mac`;
    }
    const COMFY_OFF = "ComfyUI isn’t running. Open it, and this carries on by itself.";
    // ComfyUI can't be reached and this video has pictures or clips waiting for it: the notice to show
    // (they start by themselves once it answers), else null.
    function comfyOff(queue, p) {
      const st = queue && queue.comfyui;
      if (st && st.ok === true && st.checked) return null;      // it answers: nothing to say
      const off = !!(st && st.ok === false);
      const groups = p ? [...(p.shots || []), ...(p.things && typeof p.things === "object" ? [p.things] : [])] : [];
      const waiting = groups.flatMap((s) => [...(s.images || []), ...(s.videos || [])])
        .filter((c) => c.status === "queued" && (off || c.waiting_for_comfy)).length;
      return waiting ? { message: COMFY_OFF, waiting } : null;
    }
    // What a failed picture's card says: the words without the Terminal command, and the command (behind
    // "How to get this model"), from the server's error_short / fix_command.
    function failedCardText(c) {
      const command = (c && c.fix_command) || null;
      const text = plainError(command && c.error_short ? c.error_short : (c && c.error), "Something went wrong making this picture.");
      return { text, command };
    }
    // Who reads the idea, in the words the design uses: ChatGPT for the Codex CLI, Claude for the Claude CLI
    // and the Claude API director ("claude"), else "The director".
    function directorLabel(provider) {
      if (provider === "codex_cli") return "ChatGPT";
      if (["claude_cli", "claude", "anthropic", "api"].includes(provider || "")) return "Claude";
      return "The director";
    }
    // The bottom bar of page two while the list is worked on: it never says every thing has a picture
    // while the idea is being read, after reading failed, or when there is nothing on the list.
    function thingsSummary(t) {
      const items = (t && t.items) || [];
      if (!t || t.status === "planning") return { text: "Reading your idea…", note: "The list of what the video needs comes next.", make: null };
      if (t.status === "unread") return { text: "We couldn’t read your idea yet.", note: "Try again above, or make images of the whole idea.", make: null };
      const done = items.filter((x) => x.approved_id).length;
      const all = items.length > 0 && done === items.length;
      if (t.status === "planned" && !all) return { text: null, note: null, make: "pictures" };
      return { text: all ? "Every thing has a picture." : `${done} of ${items.length} chosen`,
        note: all ? "Next we combine them into scene pictures." : "Approve one picture for each, or upload your own.",
        make: "scenes", ready: all };
    }
    // "Ask for a change" on a thing's picture: the person's words as feedback, never glued onto the prompt.
    const changeRequestBody = (words) => ({ feedback: String(words || "").trim() });
    // "Both clips use LTX-Video 2B, the only video model installed".
    function onlyModelLine(count, name) {
      if (!name || count < 2) return "";
      return `${count === 2 ? "Both clips use" : `All ${count} clips use`} ${name}, the only video model installed.`;
    }

    // 06b · Connect your AI. A director failure the panel can help with: not installed, signed out, offline.
    const CONNECT_REASONS = ["not_installed", "not_signed_in", "offline", "checking"];
    function connectNeeded(reason, message) {
      if (CONNECT_REASONS.includes(reason || "")) return true;
      return /isn[’']t installed|not installed|isn[’']t signed in|not signed in|sign in with your|signed in with a|couldn[’']t reach (claude|chatgpt)/i
        .test(String(message || ""));
    }
    const aiByProvider = (ai, provider) => Object.values((ai && ai.programs) || {}).find((x) => x.provider === provider) || null;
    // The top bar button: the AI that plans the videos (with its plan), or "Connect your AI".
    function aiButton(ai) {
      const use = ai && ai.director && ai.director.in_use;
      const prog = aiByProvider(ai, use);
      if (prog && prog.ready) return { state: "ready", long: prog.plan ? `${prog.name} · ${prog.plan}` : prog.name, short: prog.name };
      return { state: ai ? "none" : "unknown", long: "Connect your AI", short: "Connect AI" };
    }
    // Under "Who plans your videos?": who does now, and what to do when that one isn't ready.
    function aiNowLine(ai) {
      const d = (ai && ai.director) || {};
      if (d.setting === "auto") {
        const p = aiByProvider(ai, d.in_use);
        if (p && p.ready) return { text: `${p.name} plans your videos. Videos you’ve started keep the AI they began with.`, warn: false };
        return { text: "No AI is connected yet, so the free templates plan your videos. Sign in below.", warn: true };
      }
      if (d.setting === "claude_cli" || d.setting === "codex_cli") {
        const p = aiByProvider(ai, d.setting);
        if (!p) return { text: "", warn: false };
        if (p.ready) return { text: `${p.name} plans your videos.`, warn: false };
        return { text: `${p.name} isn’t ready yet: ${p.state === "not_installed" ? "install it" : "sign in"} below.`, warn: true };
      }
      if (d.setting === "claude") return { text: "The Claude API director (billed per use) is chosen in Settings. Pick one above to use your own plan instead.", warn: false };
      if (d.setting === "offline") return { text: "The free offline templates are chosen in Settings. Pick one above to use Claude or ChatGPT.", warn: false };
      return { text: "", warn: false };
    }
    const AI_CHOICE_HELP = { auto: "Auto tries Claude first, then ChatGPT.", claude_cli: "Only Claude plans your videos.", codex_cli: "Only ChatGPT plans your videos." };
    // What a card shows for a program's state: the chip and the line under the name.
    function aiCardText(prog) {
      const n = prog.name;
      switch (prog.state) {
        case "checking": return { chip: "Checking", tone: "wait", line: "Checking this Mac…" };
        case "not_installed": return { chip: "Not installed", tone: "", line: `Install ${prog.program} to use ${n}: run this command in Terminal.` };
        case "signed_out": return { chip: "Signed out", tone: "next", line: `Sign in through your browser with your ${n} account.` };
        case "signing_in": return { chip: "Signing in", tone: "wait", line: "Finish signing in in your browser." };
        case "ready": return { chip: "Ready", tone: "done", line: prog.plan ? `Connected with your ${prog.plan} plan.` : "Connected with your plan." };
        case "wrong_login": return { chip: "Can’t use this login", tone: "error",
          line: `${prog.program} is signed in with a login that’s billed per use, not your ${n} plan. Sign in with your plan instead.` };
        default: return { chip: "Couldn’t check", tone: "error", line: prog.message || `Couldn’t check ${prog.program}. Check again in a moment.` };
      }
    }
    // How soon to look at the programs again (ms), or null for not until the minute's check. Quick
    // while a sign-in runs or Terminal is being watched, also with the panel closed (so the top bar
    // and the notices turn ready by themselves); with the panel open, also while installing or checking.
    function aiPollDelay(data, mounted) {
      const progs = Object.values((data && data.programs) || {});
      const signing = progs.some((x) => x.state === "signing_in" || x.terminal_watch);
      if (signing) return 2000;
      if (!mounted) return null;
      return !data || progs.some((x) => ["not_installed", "checking"].includes(x.state)) ? 2000 : 8000;
    }
    // A finished sign-in worth a line on the card (not when it signed in: the card says Ready).
    function aiSignInResult(prog) {
      const r = prog && prog.signin;
      if (!r || !["cancelled", "timed_out", "failed"].includes(r.status) || prog.state === "ready") return null;
      return { text: r.message || "The sign-in didn’t finish.", error: r.status !== "cancelled", terminal: r.status === "failed" };
    }

    return {
      clipTakeNote, clipMotionFlag, onlyModelLine, moreMovementPending, fullQualityOffer, clipEta, clipNote, strongerTimes, strongerOffer, runningText,
      clipsMadeFrom, rejectImageWarning, sourceImageToSelect, pickFailure, pickBlocked, clipToReconcile,
      needsSetup, setupError, setupAction, sceneCheckLines, conceptPlan, errorRetry, newConceptId, clipRoundRetry,
      errorOnClipRound, lookSummary, planCancelClips, lateClipsToCancel, watchOnNewClipRequest, reallyCancelled, clipsActive,
      notifyStep, shouldFetch, watchAfterCancel, imagesNeedingClips, bootstrapStep, runBootstrap,
      nameFrom, newProjectBody, plainError, chooserPlan, perImageText, imageOffer, strongerLine, mins, heroShot,
      thingEstimate, directorLabel, thingsSummary, changeRequestBody, retryDelay, joinNames, thingModelsLine, comfyOff,
      COMFY_OFF, failedCardText,
      connectNeeded, aiButton, aiNowLine, AI_CHOICE_HELP, aiCardText, aiSignInResult, aiPollDelay,
    };
  })();
  if (typeof document === "undefined") {
    // Loaded by the Node tests: hand over the logic, don't start the app.
    if (typeof module === "object" && module.exports) module.exports = Logic;
    return;
  }

  // ---------------------------------------------------------------------------------------------
  // helpers
  // ---------------------------------------------------------------------------------------------
  const $ = (sel, root = document) => root.querySelector(sel);

  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    if (props) {
      for (const [k, v] of Object.entries(props)) {
        if (v == null || v === false) continue;
        if (k === "class") el.className = v;
        else if (k === "text") el.textContent = v;
        else if (k === "style" && typeof v === "object") {
          for (const [sk, sv] of Object.entries(v)) { if (sk.startsWith("--")) el.style.setProperty(sk, sv); else el.style[sk] = sv; }
        }
        else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2).toLowerCase(), v);
        else if (k in el && typeof v !== "string") el[k] = v;
        else el.setAttribute(k, v === true ? "" : v);
      }
    }
    append(el, kids);
    return el;
  }
  function append(el, kids) {
    for (const kid of kids.flat(Infinity)) {
      if (kid == null || kid === false) continue;
      el.appendChild(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }
  const SVGNS = "http://www.w3.org/2000/svg";
  function icon(name, cls = "i") {
    const svg = document.createElementNS(SVGNS, "svg");
    svg.setAttribute("class", cls);
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(SVGNS, "use");
    use.setAttribute("href", `#i-${name}`);
    svg.appendChild(use);
    return svg;
  }
  const store = {
    get(key, fallback = null) {
      try { const v = localStorage.getItem(key); return v == null ? fallback : JSON.parse(v); } catch (_) { return fallback; }
    },
    set(key, value) {
      try { if (value == null) localStorage.removeItem(key); else localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* private mode */ }
    },
  };

  class ApiError extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }
  async function api(method, path, body) {
    let res;
    try {
      res = await fetch(path, {
        method,
        headers: body !== undefined ? { "Content-Type": "application/json" } : {},
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
    } catch (_) {
      throw new ApiError("Can't reach the studio. Is it still running on this Mac?", 0);
    }
    if (res.status === 204) return null;
    const data = await res.json().catch(() => null);
    if (!res.ok) throw new ApiError((data && data.error) || `Something went wrong (${res.status}).`, res.status);
    return data;
  }
  const isBusyError = (e) => e && e.status === 400 && /busy/i.test(e.message);

  function fmtDuration(seconds) {
    const s = Math.max(0, Math.round(seconds || 0));
    if (s < 45) return "under a minute";
    const m = Math.round(s / 60);
    if (m < 60) return `${m} min`;
    const hr = Math.floor(m / 60), rest = m % 60;
    return rest ? `${hr} h ${rest} min` : `${hr} h`;
  }
  const timeLeft = (s) => (s < 45 ? "Less than a minute left" : `About ${fmtDuration(s)} left`);
  function fmtAgo(iso) {
    const t = Date.parse(iso);
    if (!t) return "";
    const s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    if (s < 86400 * 7) return `${Math.floor(s / 86400)}d ago`;
    return new Date(t).toLocaleDateString();
  }
  const fmtSize = (n) => n == null ? "" : n < 1048576 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / 1048576).toFixed(1)} MB`;
  const plural = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
  const arCss = (ar) => (ar || "16:9").replace(":", " / ");
  const directorName = () => Logic.directorLabel(((state.health && state.health.director) || {}).provider);
  const ACTIVE = new Set(["queued", "running"]);
  // Server-side queue of director work (clip rounds, change requests) for a project.
  const pendingOf = (p, t) => ((p && p.pending) || []).filter((x) => x.t === t);
  const clipsWaiting = (p) => pendingOf(p, "clips").length + (p ? Steps.count(p.id, "clips") : 0);
  const latestRound = (p) => { const r = (p && p.exploration && p.exploration.clip_rounds) || []; return r.length ? r[r.length - 1] : null; };

  // ---------------------------------------------------------------------------------------------
  // app state
  // ---------------------------------------------------------------------------------------------
  const state = {
    route: { name: "home" },
    projects: null,          // summaries for home / my videos
    projectsError: null,
    project: null,           // full project for the open screen
    projectError: null,
    queue: { items: [], total_eta_seconds: 0, running: false },
    models: null,            // /api/models
    presets: null,
    health: null,
    live: "connecting",      // connecting | live | down
  };
  const hidden = new Set();    // candidates rejected in this session, waiting for their undo window
  const shown = (c) => !hidden.has(c.id) && c.approval !== "rejected";
  let view = null;             // current screen object {el, update(), destroy?()}

  // ---------------------------------------------------------------------------------------------
  // toasts
  // ---------------------------------------------------------------------------------------------
  function toast(message, { tone, action, onAction, timeout = 5000 } = {}) {
    const el = h("div", { class: "toast", role: tone === "error" ? "alert" : "status", "data-tone": tone },
      h("span", { class: "msg", text: message }));
    let timer;
    const close = () => { clearTimeout(timer); el.remove(); };
    if (action) el.appendChild(h("button", { type: "button", text: action, onclick: () => { close(); onAction && onAction(); } }));
    el.appendChild(h("button", { type: "button", "aria-label": "Dismiss", onclick: close }, icon("x")));
    $("#toasts").appendChild(el);
    timer = setTimeout(close, timeout);
    return close;
  }
  const toastError = (e) => toast(e && e.message ? e.message : String(e), { tone: "error", timeout: 8000 });
  // ComfyUI is off and this video's pictures or clips wait for it: they start by themselves once it answers;
  // "Check again" asks it now (and starts them at once if it answers).
  function comfyNotice(p) {
    const off = Logic.comfyOff(state.queue, p);
    if (!off) return null;
    const check = async (e) => {
      const btn = e.currentTarget; btn.disabled = true;
      try { state.queue = await api("POST", "/api/comfyui/check"); } catch (err) { toastError(err); }
      finally { btn.disabled = false; }
      refreshAll().catch(() => {});
    };
    return h("div", { class: "notice", "data-tone": "warn", role: "status", style: { marginBottom: "20px" } }, icon("alert"), h("div", null,
      h("strong", { text: off.message }),
      h("p", { class: "muted", text: `${plural(off.waiting, "picture or clip", "pictures or clips")} of this video ${off.waiting === 1 ? "is" : "are"} waiting. Nothing has started yet.` }),
      h("div", { class: "actions" }, h("button", { type: "button", class: "btn", onclick: check }, icon("retry"), "Check again"))));
  }

  // ---------------------------------------------------------------------------------------------
  // top bar: theme, menu, connection
  // ---------------------------------------------------------------------------------------------
  function syncThemeButton() {
    const dark = document.documentElement.dataset.theme !== "light";
    const btn = $("#theme-toggle");
    btn.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
    btn.replaceChildren(icon(dark ? "sun" : "moon"));
  }
  $("#theme-toggle").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    document.documentElement.dataset.theme = next;
    store.set("vs.theme", next);
    syncThemeButton();
  });
  syncThemeButton();

  const menuBtn = $("#menu-toggle");
  const nav = $("#mainnav");
  const setMenu = (open) => { nav.classList.toggle("open", open); menuBtn.setAttribute("aria-expanded", String(open)); };
  menuBtn.addEventListener("click", () => setMenu(!nav.classList.contains("open")));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") setMenu(false); });

  function renderConn() {
    const el = $("#conn");
    const text = $(".conn-text", el);
    const hl = state.health;
    let st = "warn", label = "Connecting…", title = "";
    if (state.live === "down") { st = "down"; label = "Reconnecting…"; title = "Lost the live connection to the studio. Retrying."; }
    else if (hl) {
      const c = hl.comfyui || {};
      if (hl.mock_mode) { st = "ok"; label = "Demo mode"; title = "Placeholder images and clips, no ComfyUI needed."; }
      else if (c.ok) { st = "ok"; label = "Local studio"; title = c.device ? `ComfyUI on ${c.device}` : "ComfyUI connected"; }
      else { st = "down"; label = "Mac not connected"; title = c.error || "ComfyUI is not reachable."; }
    }
    el.dataset.state = st;
    el.title = title;
    text.textContent = label;
  }

  async function loadHealth() {
    try { state.health = await api("GET", "/api/health"); } catch (_) { state.health = null; }
    renderConn();
  }

  // ---------------------------------------------------------------------------------------------
  // live updates (SSE)
  // ---------------------------------------------------------------------------------------------
  let es = null, lastSeq = null, retryTimer = null, pollTimer = null;
  function connectEvents() {
    if (es) es.close();
    const url = lastSeq != null ? `/api/events?after=${lastSeq}` : "/api/events";
    es = new EventSource(url);
    es.addEventListener("hello", (e) => {
      const d = safeJson(e.data);
      if (d && lastSeq == null) lastSeq = d.seq;
      const wasDown = state.live === "down";
      state.live = "live";
      renderConn();
      stopPolling();
      if (wasDown) { refreshAll(); loadHealth(); }
    });
    es.addEventListener("change", (e) => {
      const d = safeJson(e.data);
      if (!d) return;
      lastSeq = d.seq;
      if (d.queue) {
        // ComfyUI went away or came back: the connection label follows.
        const was = state.queue && state.queue.comfyui, now = d.queue.comfyui;
        state.queue = d.queue;
        if (now && now.checked && (!was || was.ok !== now.ok)) loadHealth();
      }
      onChange(d.project_ids || []);
    });
    es.onerror = () => {
      // Reconnect ourselves so we can pass ?after=<seq> and not miss anything.
      es.close();
      es = null;
      if (state.live !== "down") { state.live = "down"; renderConn(); startPolling(); }
      clearTimeout(retryTimer);
      retryTimer = setTimeout(connectEvents, 3000);
    };
  }
  const safeJson = (s) => { try { return JSON.parse(s); } catch (_) { return null; } };
  function startPolling() {
    stopPolling();
    pollTimer = setInterval(() => refreshAll().catch(() => {}), 5000);
  }
  function stopPolling() { clearInterval(pollTimer); pollTimer = null; }

  const changeTimers = new Map();
  function onChange(ids) {
    // Coalesce bursts of progress events into one fetch per project.
    for (const pid of ids) {
      if (changeTimers.has(pid)) continue;
      changeTimers.set(pid, setTimeout(() => { changeTimers.delete(pid); projectChanged(pid); }, 250));
    }
    if (view && view.wantsList) scheduleListRefresh();
    else if (ids.length) state.projects = null; // stale; refetch when needed
    if (view && view.update) view.update();
  }
  let listTimer = null;
  function scheduleListRefresh() {
    if (listTimer) return;
    listTimer = setTimeout(() => { listTimer = null; loadProjects(); }, 400);
  }

  async function projectChanged(pid) {
    const wanted = Logic.shouldFetch(pid, {
      openId: state.project ? state.project.id : null, hasSteps: Steps.has(pid),
      cancelWatch: CancelWatch.has(pid), notifyWatch: Notifier.watching(pid),
    });
    if (!wanted) return;
    try {
      const p = await api("GET", `/api/projects/${pid}`);
      if (state.project && state.project.id === pid) { state.project = p; state.projectError = null; }
      afterFetch(p);
      if (view && view.update) view.update();
    } catch (e) {
      if (e.status === 404) { CancelWatch.clear(pid); Notifier.unwatch(pid); }
      if (e.status === 404 && state.project && state.project.id === pid) {
        state.project = null; state.projectError = "This video was deleted.";
        if (view && view.update) view.update();
      }
    }
  }

  // Everything that follows a fresh copy of a project: pending steps, late clips to cancel, notifications.
  function afterFetch(p) {
    CancelWatch.apply(p);
    Runner.tick(p);
    Notifier.check(p);
  }

  async function refreshAll() {
    const jobs = [api("GET", "/api/queue").then((q) => { state.queue = q; }).catch(() => {})];
    if (state.project) jobs.push(projectChanged(state.project.id));
    if (view && view.wantsList) jobs.push(loadProjects());
    await Promise.all(jobs);
    if (view && view.update) view.update();
  }

  async function loadProjects() {
    try { state.projects = await api("GET", "/api/projects"); state.projectsError = null; }
    catch (e) { state.projectsError = e.message; }
    if (view && view.update) view.update();
  }
  async function loadModels() {
    if (state.models) return state.models;
    try { state.models = await api("GET", "/api/models"); } catch (_) { state.models = null; }
    return state.models;
  }
  function modelInfo(id) {
    const m = state.models;
    if (!m) return null;
    for (const k of ["image", "video", "upscale"]) {
      const hit = (m[k] || []).find((x) => x.id === id);
      if (hit) return hit;
    }
    return null;
  }
  // Kinds of video, from GET /api/presets (empty until it has loaded).
  const videoTypes = () => (state.presets && state.presets.video_types) || [];
  const typeLabel = (id) => (videoTypes().find((t) => t.id === id) || {}).label || "";

  const modelName = (id) => id === "upload" ? "Your photo" : ((modelInfo(id) || {}).name || id);
  const modelEta = (id, quality) => Logic.clipEta(modelInfo(id), quality);

  // ---------------------------------------------------------------------------------------------
  // per-project step list (persisted) + runner
  // ---------------------------------------------------------------------------------------------
  const Steps = {
    key: (pid) => `vs.steps.${pid}`,
    list(pid) { return store.get(this.key(pid), []); },
    has(pid) { return this.list(pid).length > 0; },
    add(pid, steps) { this.save(pid, this.list(pid).concat(steps)); },
    save(pid, steps) { store.set(this.key(pid), steps.length ? steps : null); },
    // Remove this exact step (the list may have changed meanwhile, e.g. by "Cancel clips").
    drop(pid, step) {
      const s = this.list(pid), key = JSON.stringify(step);
      const i = s.findIndex((x) => JSON.stringify(x) === key);
      if (i >= 0) { s.splice(i, 1); this.save(pid, s); }
    },
    count(pid, type) { return this.list(pid).filter((s) => s.t === type).length; },
  };

  // A failed start of the image round, remembered so it's shown once and retried only when asked.
  const BootFail = {
    key: (pid) => `vs.bootfail.${pid}`,
    get(pid) { return store.get(this.key(pid)); },
    set(pid, message) { store.set(this.key(pid), { message, dismissed: false }); },
    dismiss(pid) { const f = this.get(pid); if (f) store.set(this.key(pid), { ...f, dismissed: true }); },
    clear(pid) { store.set(this.key(pid), null); },
  };
  // The image the latest clip round was started for, so retrying it uses that image.
  const ClipRound = {
    key: (pid) => `vs.clipround.${pid}`,
    get(pid) { return store.get(this.key(pid)); },
    set(pid, imageId) { store.set(this.key(pid), imageId); },
  };
  // After "Cancel clips": cancel clips that planning already under way adds later.
  const CancelWatch = {
    key: (pid) => `vs.cancelwatch.${pid}`,
    has(pid) { return store.get(this.key(pid)) != null; },
    // Each watch gets its own id, so a late write for an older watch can tell it was replaced.
    start(pid, watch) { store.set(this.key(pid), { ...watch, id: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}` }); },
    clear(pid) { store.set(this.key(pid), null); },
    // Call before sending or queueing a new clip request, so the old cancel never touches its clips.
    newRequest(p) {
      if (!p) return;
      const watch = store.get(this.key(p.id));
      if (watch) store.set(this.key(p.id), Logic.watchOnNewClipRequest(p, watch));
    },
    busy: new Set(),
    async apply(p) {
      const watch = p && store.get(this.key(p.id));
      if (!watch || this.busy.has(p.id)) return;
      const { cancel, finished } = Logic.lateClipsToCancel(p, watch, { runnerBusy: Runner.running.has(p.id) });
      this.busy.add(p.id);
      try {
        const done = [];
        for (const id of cancel) {
          const fresh = await api("POST", `/api/projects/${p.id}/candidates/${id}/cancel`).catch(() => null);
          if (fresh && state.project && state.project.id === fresh.id) state.project = fresh;
          if (fresh) done.push(...Logic.reallyCancelled(fresh, [id]));
        }
        // Read the stored watch again: the person may have asked for new clips meanwhile, which
        // drops (or seals) it. Writing the old copy back would then cancel their new clips.
        const next = Logic.watchAfterCancel(store.get(this.key(p.id)), watch, done, finished);
        if (next.write) store.set(this.key(p.id), next.value);
      } finally { this.busy.delete(p.id); }
      if (cancel.length && view && view.update) view.update();
    },
  };

  const Runner = {
    running: new Set(),
    bootstrapping: new Set(),
    pickFailed: new Map(), // clip id -> { until } (until null: the server refused it)
    // Steps left in localStorage by an older version of this page: hand them to the server, which
    // queues them itself (it no longer matters whether the director is busy).
    async tick(p) {
      if (!p || this.running.has(p.id)) return;
      const steps = Steps.list(p.id);
      const shot = Logic.heroShot(p);
      if (!steps.length) { if (shot) this.reconcile(p, shot); return; }
      this.running.add(p.id);
      let fresh = null;
      try {
        for (const step of steps) {
          try {
            if (step.t === "clips") {
              const img = shot && shot.images.find((c) => c.id === step.image && c.status === "done" && c.approval !== "rejected");
              if (img) fresh = await api("POST", `/api/projects/${p.id}/clips`, { image_ids: [img.id] });
            } else if (step.t === "feedback") {
              const c = shot && [...shot.images, ...shot.videos].find((x) => x.id === step.cid);
              if (c) fresh = await api("POST", `/api/projects/${p.id}/candidates/${c.id}/changes`, { text: step.text });
            }
            Steps.drop(p.id, step);
          } catch (e) {
            if (e.status === 0) break; // can't reach the studio: try again on the next update
            Steps.drop(p.id, step);
          }
        }
      } finally {
        this.running.delete(p.id);
      }
      if (fresh) {
        if (state.project && state.project.id === fresh.id) state.project = fresh;
        if (view && view.update) view.update();
      }
    },
    // Keep the shot's picked clip consistent with the approved clips (one chosen clip per shot on main).
    async reconcile(p, shot) {
      if (this.running.has(p.id)) return;
      const clip = Logic.clipToReconcile(shot, hidden, this.pickFailed, Date.now());
      if (!clip) return;
      this.running.add(p.id);
      try { await pickClip(p, shot, clip); this.pickFailed.delete(clip.id); }
      catch (e) { this.pickFailed.set(clip.id, Logic.pickFailure(e, Date.now())); }
      finally { this.running.delete(p.id); }
    },
    // A new project needs a concept with the description as its shot, then an image round.
    // Runs by itself only for a fresh project; after a failure only when the person asks (force).
    async bootstrap(p, { force = false, conceptId = null } = {}) {
      if (!p || this.bootstrapping.has(p.id)) return;
      if (conceptId ? p.busy : Logic.setupAction(p, { failure: BootFail.get(p.id), force }) !== "start") return;
      this.bootstrapping.add(p.id);
      if (force) BootFail.clear(p.id);
      if (view && view.update) view.update(); // e.g. disable the concept buttons
      try {
        // No concepts yet: the description becomes a one-shot concept of its own. Then the image round.
        // The image models are chosen first (the chooser), except when retrying a failed start: then the
        // server uses the remembered choice.
        const models = force && !conceptId && p.concept_id ? undefined : null;
        const out = await Logic.runBootstrap(p, { conceptId, models, send: (method, path, body) => api(method, path, body) });
        // Nothing sent, or nothing started: remember it, so the screen doesn't start it again by
        // itself on its next update (that would call this again, forever). "Try again" still works.
        if (out.stuck) BootFail.set(p.id, out.stuck);
        if (state.project && state.project.id === out.p.id) state.project = out.p;
      } catch (e) {
        if (!isBusyError(e)) BootFail.set(p.id, e.message || String(e));
        else {
          // The director is busy: show that (the screen then waits) instead of asking again at once.
          const fresh = await api("GET", `/api/projects/${p.id}`).catch(() => null);
          if (fresh && state.project && state.project.id === fresh.id) state.project = fresh;
          if (!fresh || !fresh.busy) BootFail.set(p.id, e.message || String(e));
        }
      } finally {
        this.bootstrapping.delete(p.id);
      }
      if (view && view.update) view.update();
    },
  };

  async function pickClip(p, shot, clip) {
    // Only select the clip's image if it still exists (it may have been rejected since).
    const img = Logic.sourceImageToSelect(shot, clip);
    if (img) await api("POST", `/api/projects/${p.id}/candidates/${img}/select`);
    return api("POST", `/api/projects/${p.id}/candidates/${clip.id}/select`);
  }

  // Director errors stay on the project until the next director call; only show ones newer than the
  // user's last dismissal and newer than the work that came after them.
  function isErrorFresh(p) {
    const err = p.last_error;
    if (!err) return false;
    const dismissed = store.get(`vs.dismissed.${p.id}`);
    if (dismissed && dismissed >= err.at) return false;
    const shot = Logic.heroShot(p);
    if (shot) {
      const newest = [...shot.images, ...shot.videos].reduce((m, c) => (c.created_at > m ? c.created_at : m), "");
      if (newest && newest > err.at) return false;
    }
    return true;
  }
  const dismissError = (p) => store.set(`vs.dismissed.${p.id}`, p.last_error && p.last_error.at);
  // Per-image director failures of the clip rounds (newest per image), minus those dismissed and
  // those for images that are rejected, gone or already have clips on the way again.
  function roundFailures(p) {
    const shot = Logic.heroShot(p);
    if (!shot) return [];
    const byImage = new Map();
    for (const r of (p.exploration && p.exploration.clip_rounds) || []) {
      if (r.status === "cancelled") continue;
      for (const f of r.failed_images || []) byImage.set(f.image_id, f);
    }
    const waiting = new Set(pendingOf(p, "clips").map((x) => x.image_id));
    return [...byImage.values()].filter((f) => {
      const img = shot.images.find((c) => c.id === f.image_id);
      if (!img || img.status !== "done" || img.approval === "rejected" || waiting.has(f.image_id)) return false;
      const dismissed = store.get(`vs.dismissed.${p.id}.${f.image_id}`);
      return !(dismissed && dismissed >= f.at);
    });
  }
  const dismissRoundFailure = (pid, f) => store.set(`vs.dismissed.${pid}.${f.image_id}`, f.at);

  // ---------------------------------------------------------------------------------------------
  // notifications when clips are ready
  // ---------------------------------------------------------------------------------------------
  // Projects being watched are kept in storage, so leaving the page (or reloading) doesn't lose them.
  const Notifier = {
    key: "vs.notifywatch",
    enabled() { return store.get("vs.notify", false) && "Notification" in window && Notification.permission === "granted"; },
    watched() { return store.get(this.key, {}) || {}; },
    watching(pid) { return !!this.watched()[pid]; },
    setWatch(pid, on) {
      const w = this.watched();
      if (!!w[pid] === on) return;
      if (on) w[pid] = true; else delete w[pid];
      store.set(this.key, Object.keys(w).length ? w : null);
    },
    unwatch(pid) { this.setWatch(pid, false); },
    check(p) {
      const shot = Logic.heroShot(p);
      if (!shot) return;
      const { watch, notify } = Logic.notifyStep({
        active: Logic.clipsActive(p, clipsWaiting(p)), watched: this.watching(p.id),
        enabled: this.enabled(), hasDone: shot.videos.some((v) => v.status === "done"),
      });
      this.setWatch(p.id, watch);
      if (notify) {
        try { new Notification("Example clips are ready", { body: `${p.name}: compare the movement and approve a take.` }); } catch (_) { /* ignore */ }
      }
    },
  };

  // ---------------------------------------------------------------------------------------------
  // routing
  // ---------------------------------------------------------------------------------------------
  function parseRoute() {
    const path = location.pathname.replace(/\/+$/, "") || "/";
    let m;
    if ((m = path.match(/^\/v\/([\w-]+)\/(images|clips)$/))) return { name: m[2], pid: m[1] };
    if ((m = path.match(/^\/v\/([\w-]+)$/))) return { name: "project", pid: m[1] };
    if (path === "/videos") return { name: "videos" };
    return { name: "home" };
  }
  function go(path, { replace = false } = {}) {
    if (path !== location.pathname) history[replace ? "replaceState" : "pushState"]({}, "", path);
    onRoute();
  }
  window.addEventListener("popstate", onRoute);
  document.addEventListener("click", (e) => {
    const a = e.target.closest("a[data-link]");
    if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    setMenu(false);
    go(a.getAttribute("href"));
  });

  function stepFor(p) {
    const shot = Logic.heroShot(p);
    const hasClips = shot && shot.videos.some((v) => v.status !== "cancelled");
    const waitingClips = clipsWaiting(p) > 0 || (p.busy && p.busy.action === "video_prompts");
    return hasClips || waitingClips ? "clips" : "images";
  }

  async function onRoute() {
    const route = parseRoute();
    const prevPid = state.route.pid;
    state.route = route;
    document.querySelectorAll("[data-nav]").forEach((a) => {
      const on = (a.dataset.nav === "create" && route.name === "home") || (a.dataset.nav === "videos" && route.name === "videos");
      if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    if (route.pid) {
      if (route.pid !== prevPid || !state.project || state.project.id !== route.pid) {
        state.project = null; state.projectError = null;
      }
    }
    if (route.name === "project") {
      mount(loadingView());
      const p = await loadProject(route.pid);
      if (p) go(`/v/${p.id}/${stepFor(p)}`, { replace: true });
      else mount(projectErrorView());
      return;
    }
    if (route.name === "home") mount(homeView());
    else if (route.name === "videos") mount(videosView());
    else if (route.name === "images") mount(imagesView(route.pid));
    else if (route.name === "clips") mount(clipsView(route.pid));
    if (route.pid && !state.project) loadProject(route.pid).then(() => view && view.update && view.update());
  }

  async function loadProject(pid) {
    try {
      const [p] = await Promise.all([api("GET", `/api/projects/${pid}`), loadModels(),
        api("GET", "/api/queue").then((q) => { state.queue = q; }).catch(() => {})]);
      state.project = p; state.projectError = null;
      afterFetch(p);
      return p;
    } catch (e) {
      state.projectError = e.status === 404 ? "We couldn't find that video. It may have been deleted." : e.message;
      return null;
    }
  }

  function mount(v) {
    if (view && view.destroy) view.destroy();
    view = v;
    const main = $("#main");
    main.replaceChildren(v.el);
    if (v.title) document.title = `${v.title} · Video Studio`;
    if (v.update) v.update();
    window.scrollTo(0, 0);
  }

  function loadingView() {
    return { el: h("div", { class: "center-state" }, h("span", { class: "spinner", "aria-hidden": "true" }), h("p", { class: "muted", text: "Opening your video…" })) };
  }
  function projectErrorView() {
    return {
      el: h("div", { class: "center-state" }, icon("alert"), h("h2", { text: "Video not found" }),
        h("p", { class: "muted", text: state.projectError || "Something went wrong." }),
        h("a", { class: "btn", href: "/", "data-link": true }, icon("back"), "Back to my videos")),
    };
  }

  // ---------------------------------------------------------------------------------------------
  // Home: composer + saved videos
  // ---------------------------------------------------------------------------------------------
  let composer = null; // persists across navigation so a half-written idea and its uploads are kept

  function getComposer() {
    if (composer) return composer;
    const draft = store.get("vs.draft", {}) || {};
    const refs = new Map();       // id -> reference
    let pending = 0;

    const desc = h("textarea", { class: "textarea", id: "desc", name: "description", rows: 5, maxlength: 2000,
      placeholder: "Describe the subject, setting and movement…", required: true });
    desc.value = draft.description || "";

    // Kind of video: left on "guess", the studio guesses it from the description (shown on the next screen).
    // The list comes from GET /api/presets (filled in when it arrives; the choice is kept meanwhile).
    const kind = h("select", { class: "select", id: "kind", name: "video_type" });
    let wantedKind = draft.video_type || "";
    const syncKinds = () => {
      kind.replaceChildren(h("option", { value: "", text: "Guess from the description" }),
        ...videoTypes().map((t) => h("option", { value: t.id, text: t.label })));
      kind.value = videoTypes().some((t) => t.id === wantedKind) ? wantedKind : "";
    };
    syncKinds();

    const aspects = (state.presets && state.presets.aspect_ratios) || ["16:9", "9:16", "1:1", "4:5"];
    const shape = h("span", { class: "shape" });
    const aspect = h("select", { class: "select", id: "aspect", name: "aspect_ratio" },
      aspects.map((a) => h("option", { value: a, text: a })));
    aspect.value = aspects.includes(draft.aspect_ratio) ? draft.aspect_ratio : "16:9";
    const syncShape = () => {
      const [w, hh] = aspect.value.split(":").map(Number);
      const scale = 20 / Math.max(w, hh);
      shape.style.width = `${Math.round(w * scale * 1.2)}px`;
      shape.style.height = `${Math.round(hh * scale)}px`;
    };
    syncShape();

    let duration = Number(draft.duration_seconds) || 15;
    const durOut = h("output", { id: "duration", "aria-live": "polite" });
    const minus = h("button", { type: "button", "aria-label": "Shorter" }, icon("minus"));
    const plus = h("button", { type: "button", "aria-label": "Longer" }, icon("plus"));
    const syncDur = () => {
      durOut.textContent = `${duration} s`;
      minus.disabled = duration <= 5; plus.disabled = duration >= 60;
    };
    minus.onclick = () => { duration = Math.max(5, duration - 5); syncDur(); saveDraft(); };
    plus.onclick = () => { duration = Math.min(60, duration + 5); syncDur(); saveDraft(); };
    syncDur();

    const fileInput = h("input", { type: "file", accept: "image/*,video/*", multiple: true, hidden: true });
    const dropzone = h("div", { class: "dropzone", tabindex: "0", role: "button", "aria-label": "Add reference images or videos: drop files, paste, or browse" },
      icon("upload"),
      h("strong", null, "Drop files here or ", h("span", { class: "browse", text: "browse" })),
      h("span", { class: "small", text: "Images up to 25 MB · Videos up to 500 MB · or paste" }));
    const linkInput = h("input", { class: "input", type: "url", placeholder: "Paste a reference URL", "aria-label": "Reference link (image, video, YouTube, Vimeo or web page)" });
    const addLinkBtn = h("button", { type: "button", class: "btn", text: "Add link" });
    const refError = h("p", { class: "error-text", role: "alert" });
    const refList = h("ul", { class: "refs", "aria-label": "References" });
    const formError = h("p", { class: "error-text", role: "alert" });
    const submit = h("button", { type: "submit", class: "btn btn-primary btn-wide" }, "Continue to images", icon("arrow"));

    // Page one (task 06f): only the idea is required; the director works out what is left empty.
    const opt = (id, label, ph) => {
      const inp = h("input", { class: "input", type: "text", id, maxlength: 300, placeholder: ph });
      return { inp, el: h("div", { class: "field" }, h("label", { class: "label", for: id }, label, h("span", { class: "muted", text: "Optional" })), inp) };
    };
    const mustShow = opt("must-show", "Who or what must be shown?", "e.g. a woman in her thirties, a bottle of beer (comma between each)");
    const setting = opt("setting", "Setting", "e.g. a busy pub at night");
    const happens = opt("what-happens", "What happens?", "e.g. she takes the first sip and smiles");
    const mood = opt("mood", "Mood or style", "e.g. warm, golden-hour, relaxed");
    const avoid = opt("avoid", "Anything to avoid?", "e.g. no crowds");
    const product = opt("product", "Product", "Advert only");
    const brandName = opt("brand-name", "Brand", "Advert only. Left empty: an invented, plain label");
    const closing = opt("closing", "Closing message", "Advert only");
    const moreDetails = h("details", { class: "more-details" }, h("summary", { text: "More details" }),
      happens.el, mood.el, avoid.el, product.el, brandName.el, closing.el);
    const briefExtras = () => {
      const v = (o) => o.inp.value.trim();
      const out = { must_show: v(mustShow).split(",").map((x) => x.trim()).filter(Boolean), setting: v(setting),
        what_happens: v(happens), tone: v(mood), avoid: v(avoid) };
      if (v(product)) out.product = v(product);
      if (v(closing)) out.closing_message = v(closing);
      if (v(brandName)) out.brand = { name: v(brandName) };
      return out;
    };

    const form = h("form", { class: "composer", novalidate: true },
      h("h1", { text: "What’s the video?" }),
      h("div", { class: "field" }, h("label", { class: "label", for: "desc", text: "Your idea" }), desc,
        h("p", { class: "muted small idea-hint", text: "Just the idea is enough. The director will fill in the gaps." })),
      mustShow.el, setting.el, moreDetails,
      h("div", { class: "field" },
        h("label", { class: "label", for: "kind" }, "Kind of video", h("span", { class: "muted", text: "Optional" })),
        h("div", { class: "select-wrap plain" }, kind, icon("down", "i chev"))),
      h("div", { class: "row-2" },
        h("div", { class: "field" }, h("label", { class: "label", for: "aspect", text: "Aspect ratio" }),
          h("div", { class: "select-wrap" }, shape, aspect, icon("down", "i chev"))),
        h("div", { class: "field" }, h("span", { class: "label", id: "dur-label", text: "Duration" }),
          h("div", { class: "stepper", role: "group", "aria-labelledby": "dur-label" }, minus, durOut, plus))),
      h("div", { class: "field" },
        h("span", { class: "label" }, "References", h("span", { class: "muted", text: "Optional" })),
        dropzone, fileInput,
        h("div", { class: "link-row" }, h("div", { class: "input-icon" }, icon("link"), linkInput), addLinkBtn),
        refError, refList),
      formError,
      submit);

    const showErr = (el, msg) => { el.textContent = msg || ""; };
    function saveDraft() {
      store.set("vs.draft", { description: desc.value, video_type: wantedKind, aspect_ratio: aspect.value, duration_seconds: duration, reference_ids: [...refs.keys()] });
    }
    desc.addEventListener("input", () => { saveDraft(); if (desc.value.trim()) showErr(formError, ""); });
    aspect.addEventListener("change", () => { syncShape(); saveDraft(); });
    kind.addEventListener("change", () => { wantedKind = kind.value; saveDraft(); });

    // -- reference rows (kept from the first version: drag, paste, browse, links) --
    function thumbFor(url, kind) {
      if (url && kind === "image") return h("img", { src: url, alt: "" });
      if (url && kind === "video") {
        const v = h("video", { src: url, preload: "metadata" });
        v.muted = true; v.playsInline = true;
        v.addEventListener("mouseenter", () => v.play().catch(() => {}));
        v.addEventListener("mouseleave", () => v.pause());
        return v;
      }
      return icon(kind === "video" ? "camera" : kind === "image" ? "image" : "link");
    }
    function row(title, url, kind) {
      const el = h("li", { class: "ref" },
        h("div", { class: "ref-thumb" }, thumbFor(url, kind)),
        h("div", { class: "ref-body" }, h("div", { class: "ref-title", text: title }), h("div", { class: "ref-meta" }),
          h("div", { class: "bar", hidden: true }, h("span")), h("div", { class: "ref-controls", hidden: true })),
        h("button", { type: "button", class: "icon-btn remove", "aria-label": `Remove ${title}` }, icon("x")));
      refList.appendChild(el);
      return el;
    }
    const ROLES = [["general", "General reference"], ["subject", "Subject / product"], ["style", "Style / look"],
      ["composition", "Composition / framing"], ["motion", "Motion / camera move"]];
    function bind(el, ref) {
      refs.set(ref.id, ref);
      saveDraft();
      $(".bar", el).hidden = true;
      const bits = [ref.kind === "link" ? "Web link" : ref.kind === "video" ? "Video" : "Image"];
      if (ref.source === "upload") bits.push(fmtSize(ref.size_bytes));
      if (ref.url) bits.push(ref.url);
      $(".ref-meta", el).textContent = bits.filter(Boolean).join(" · ");
      const role = h("select", { "aria-label": `How to use ${ref.title}` }, ROLES.map(([v, t]) => h("option", { value: v, text: `Use as: ${t}` })));
      role.value = ROLES.some(([v]) => v === ref.role) ? ref.role : "general";
      const notes = h("input", { type: "text", placeholder: "Notes, e.g. match this lighting", "aria-label": `Notes for ${ref.title}` });
      notes.value = ref.notes || "";
      const save = async () => {
        try { Object.assign(ref, await api("PATCH", `/api/references/${ref.id}`, { role: role.value, notes: notes.value })); }
        catch (e) { showErr(refError, e.message); }
      };
      role.addEventListener("change", save);
      notes.addEventListener("change", save);
      const controls = $(".ref-controls", el);
      controls.replaceChildren(role, notes);
      controls.hidden = false;
      $(".remove", el).onclick = async () => {
        el.remove(); refs.delete(ref.id); saveDraft();
        await api("DELETE", `/api/references/${ref.id}`).catch(() => {});
      };
    }
    function upload(file) {
      const kind = file.type.startsWith("video/") ? "video" : file.type.startsWith("image/") ? "image" : null;
      const local = kind ? URL.createObjectURL(file) : null;
      const name = file.name || "Pasted image";
      const el = row(name, local, kind);
      const bar = $(".bar", el);
      bar.hidden = false;
      $(".ref-meta", el).textContent = `Uploading… ${fmtSize(file.size)}`;
      pending++;
      const xhr = new XMLHttpRequest();
      const params = new URLSearchParams({ filename: file.name || "pasted-image.png" });
      xhr.open("POST", `/api/references/upload?${params}`);
      xhr.setRequestHeader("Content-Type", file.type || "application/octet-stream");
      xhr.upload.onprogress = (e) => { if (e.lengthComputable) $("span", bar).style.width = `${(e.loaded / e.total) * 100}%`; };
      const done = () => { pending = Math.max(0, pending - 1); };
      xhr.onload = () => {
        done();
        const body = safeJson(xhr.responseText) || {};
        if (xhr.status === 201) bind(el, body);
        else { el.remove(); if (local) URL.revokeObjectURL(local); showErr(refError, `${name}: ${body.error || "upload failed."}`); }
      };
      xhr.onerror = () => { done(); el.remove(); showErr(refError, `${name}: upload failed (network error).`); };
      $(".remove", el).onclick = () => { xhr.abort(); done(); el.remove(); };
      xhr.send(file);
    }
    const handleFiles = (files) => { showErr(refError, ""); [...files].forEach(upload); };
    async function addLink(url) {
      showErr(refError, "");
      if (!url) return showErr(refError, "Paste a link first.");
      addLinkBtn.disabled = true;
      try {
        const ref = await api("POST", "/api/references/link", { url });
        const previewable = ref.kind !== "link" && ref.media_type;
        bind(row(ref.title, previewable ? ref.url : null, ref.kind), ref);
        linkInput.value = "";
      } catch (e) { showErr(refError, e.message || "Couldn't add that link."); }
      finally { addLinkBtn.disabled = false; }
    }
    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); } });
    fileInput.addEventListener("change", () => { handleFiles(fileInput.files); fileInput.value = ""; });
    ["dragenter", "dragover"].forEach((t) => dropzone.addEventListener(t, (e) => { e.preventDefault(); dropzone.classList.add("over"); }));
    ["dragleave", "drop"].forEach((t) => dropzone.addEventListener(t, () => dropzone.classList.remove("over")));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      if (e.dataTransfer.files.length) return handleFiles(e.dataTransfer.files);
      const url = e.dataTransfer.getData("text/uri-list") || e.dataTransfer.getData("text/plain");
      if (url) addLink(url.split("\n")[0].trim());
    });
    addLinkBtn.addEventListener("click", () => addLink(linkInput.value.trim()));
    linkInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); addLink(linkInput.value.trim()); } });
    // Paste anywhere on the home screen (images from the clipboard become references).
    document.addEventListener("paste", (e) => {
      if (!form.isConnected) return;
      const files = [...((e.clipboardData && e.clipboardData.files) || [])];
      if (files.length) { e.preventDefault(); handleFiles(files); }
    });

    // Restore references attached to the draft before a reload.
    if (Array.isArray(draft.reference_ids) && draft.reference_ids.length) {
      api("GET", "/api/references").then((all) => {
        const wanted = new Set(draft.reference_ids);
        all.filter((r) => wanted.has(r.id)).reverse().forEach((r) => {
          const previewable = r.kind !== "link" && (r.file_url || r.media_type);
          bind(row(r.title, previewable ? (r.file_url || r.url) : null, r.kind), r);
        });
      }).catch(() => {});
    }

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      showErr(formError, "");
      const text = desc.value.trim();
      if (!text) { showErr(formError, "Tell us what the video is about."); desc.focus(); return; }
      if (pending > 0) return showErr(formError, "Please wait for the uploads to finish.");
      submit.disabled = true;
      submit.replaceChildren(h("span", { class: "spinner", "aria-hidden": "true" }), "Starting…");
      try {
        // Never a product from the description: it would turn any short idea into an advert.
        const body = Logic.newProjectBody(text, { aspect_ratio: aspect.value, duration_seconds: duration,
          reference_ids: [...refs.keys()], video_type: wantedKind });
        Object.assign(body.brief || body, briefExtras());
        let p = await api("POST", "/api/projects", body);
        if (!wantedKind) store.set(`vs.typeguess.${p.id}`, true); // the kind shown is the app's guess
        // Read the idea into the things it needs, once, here (the images page never asks by itself).
        try { p = await api("POST", `/api/projects/${p.id}/things/plan`); } catch (_) { /* the images page offers Try again */ }
        state.project = p;
        go(`/v/${p.id}/images`);
        Runner.bootstrap(p);
        // Clear the composer for the next idea.
        desc.value = ""; wantedKind = ""; kind.value = ""; refs.clear(); refList.replaceChildren(); store.set("vs.draft", null);
        state.projects = null;
      } catch (err) {
        showErr(formError, err.message);
      } finally {
        submit.disabled = false;
        submit.replaceChildren("Continue to images", icon("arrow"));
      }
    });

    composer = { el: form, syncKinds };
    return composer;
  }

  const STAGE_CHIP = {
    brief: ["Starting", null], concepts: ["Starting", null], images_needed: ["Starting", null],
    generating_images: ["Making images", null], pick_image: ["Images ready", "next"],
    videos_needed: ["Images approved", null], generating_videos: ["Making clips", null],
    pick_video: ["Clips ready", "next"], done: ["Clip approved", "done"], finish: ["Clip approved", "done"],
  };

  // What the chip on a saved video says: its stage, or that its images / clips all stopped.
  function cardChip(s) {
    if (s.busy) return { label: "Director working", tone: null, icon: "image" };
    if (s.failed) {
      return { label: s.failed.step === "clips" ? "Clips stopped" : "Images stopped", tone: "error", icon: "alert",
        detail: Logic.plainError(s.failed.error, "Something went wrong while making it.") };
    }
    const [label, tone] = STAGE_CHIP[s.stage] || [s.stage, null];
    return { label, tone, icon: tone === "done" ? "check" : /clip/i.test(label) ? "camera" : "image" };
  }

  // Saved-video card, updated in place (a rename being typed survives live updates).
  function videoCard() {
    let s = null, renaming = false;
    const thumb = h("div", { class: "thumb" });
    const name = h("span", { class: "name" });
    const when = h("time", { class: "when" });
    const meta = h("div", { class: "meta" }, name, when);
    const link = h("a", { class: "video-link", "data-link": true }, thumb, meta);
    const renameInput = h("input", { class: "input rename", type: "text", maxlength: 120, hidden: true });
    const renameBtn = h("button", { type: "button", class: "card-btn" }, icon("edit"));
    const deleteBtn = h("button", { type: "button", class: "card-btn" }, icon("trash"));
    const el = h("div", { class: "video-card" }, link, renameInput, h("div", { class: "card-actions" }, renameBtn, deleteBtn));
    let shownThumb;

    const stopRename = () => { renaming = false; renameInput.hidden = true; meta.hidden = false; };
    renameBtn.onclick = () => {
      renaming = true;
      renameInput.value = s.name;
      meta.hidden = true; renameInput.hidden = false;
      renameInput.focus(); renameInput.select();
    };
    const saveRename = async () => {
      if (!renaming) return;
      const text = renameInput.value.trim();
      stopRename();
      if (!text || text === s.name) return;
      const old = s.name;
      s.name = text; paint();
      try {
        await api("PATCH", `/api/projects/${s.id}`, { name: text });
        toast(`Renamed to “${text}”.`);
      } catch (e) { s.name = old; paint(); toastError(e); }
      loadProjects();
    };
    renameInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); saveRename(); }
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); stopRename(); renameBtn.focus(); }
    });
    renameInput.addEventListener("blur", saveRename);
    deleteBtn.onclick = async () => {
      if (!window.confirm(`Delete “${s.name}”? Its images and clips are deleted too. This can't be undone.`)) return;
      deleteBtn.disabled = true;
      try {
        await api("DELETE", `/api/projects/${s.id}`);
        forgetProject(s.id);
        if (state.projects) state.projects = state.projects.filter((x) => x.id !== s.id);
        toast(`Deleted “${s.name}”.`);
        if (view && view.update) view.update();
      } catch (e) { toastError(e); }
      finally { deleteBtn.disabled = false; }
      loadProjects();
    };

    function paint() {
      const chip = cardChip(s);
      link.href = `/v/${s.id}`;
      link.setAttribute("aria-label", `${s.name}, ${chip.label}${chip.detail ? `: ${chip.detail}` : ""}`);
      link.title = chip.detail || "";
      if (shownThumb !== s.thumbnail_url) {
        shownThumb = s.thumbnail_url;
        thumb.replaceChildren(s.thumbnail_url ? h("img", { src: s.thumbnail_url, alt: "", loading: "lazy" })
          : h("div", { class: "placeholder skeleton" }, icon("image")));
      } else if (thumb.lastChild && thumb.lastChild.classList && thumb.lastChild.classList.contains("chip")) thumb.lastChild.remove();
      thumb.appendChild(h("span", { class: "chip", "data-tone": chip.tone }, icon(chip.icon), chip.label));
      name.textContent = s.name;
      when.dateTime = s.updated_at || "";
      when.textContent = fmtAgo(s.updated_at);
      renameBtn.setAttribute("aria-label", `Rename ${s.name}`); renameBtn.title = "Rename";
      deleteBtn.setAttribute("aria-label", `Delete ${s.name}`); deleteBtn.title = "Delete";
    }
    return { el, update(it) { s = { ...it.s }; paint(); } };
  }

  // Drop what this browser keeps for a deleted video.
  function forgetProject(pid) {
    Steps.save(pid, []);
    CancelWatch.clear(pid);
    BootFail.clear(pid);
    Notifier.unwatch(pid);
    for (const k of [`vs.clipround.${pid}`, `vs.dismissed.${pid}`, `vs.typeguess.${pid}`]) store.set(k, null);
  }

  function emptyArt() {
    const wrap = h("div");
    // Static, trusted markup (the film-frames illustration from the approved empty state).
    wrap.innerHTML = `<svg class="art" viewBox="0 0 260 190" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="6" stroke-linejoin="round">
      <g transform="rotate(12 190 110)"><rect x="140" y="58" width="96" height="100" rx="10"/><g fill="currentColor" stroke="none">
      <rect x="154" y="68" width="11" height="9" rx="2"/><rect x="178" y="68" width="11" height="9" rx="2"/><rect x="202" y="68" width="11" height="9" rx="2"/>
      <rect x="154" y="139" width="11" height="9" rx="2"/><rect x="178" y="139" width="11" height="9" rx="2"/><rect x="202" y="139" width="11" height="9" rx="2"/></g></g>
      <g transform="rotate(-8 100 110)"><rect x="30" y="50" width="150" height="116" rx="12" fill="var(--canvas)"/><g fill="currentColor" stroke="none">
      <rect x="46" y="60" width="14" height="10" rx="2"/><rect x="72" y="60" width="14" height="10" rx="2"/><rect x="98" y="60" width="14" height="10" rx="2"/><rect x="124" y="60" width="14" height="10" rx="2"/><rect x="150" y="60" width="14" height="10" rx="2"/>
      <rect x="46" y="146" width="14" height="10" rx="2"/><rect x="72" y="146" width="14" height="10" rx="2"/><rect x="98" y="146" width="14" height="10" rx="2"/><rect x="124" y="146" width="14" height="10" rx="2"/><rect x="150" y="146" width="14" height="10" rx="2"/></g>
      <path d="M92 86l34 22-34 22z" fill="#FFDE59" stroke="#FFDE59"/></g>
      <path d="M205 14l-8 22M228 26l-20 14M236 52l-24 2" stroke="#FFDE59" stroke-linecap="round"/></svg>`;
    return wrap.firstElementChild;
  }

  function emptyState() {
    return h("div", { class: "empty" }, emptyArt(),
      h("h2", { text: "No saved videos yet" }),
      h("p", { class: "muted", text: "Start with a description or a reference." }),
      h("ol", { class: "steps" },
        h("li", null, h("span", { class: "n", text: "1" }), "Pick your favourite images"),
        h("li", null, h("span", { class: "n", text: "2" }), "Try 3-second clips"),
        h("li", null, h("span", { class: "n", text: "3" }), "Approve the theme and make your video")));
  }

  function savedList(limit) {
    const box = h("div");
    const grid = h("div", { class: "video-grid" });
    const cards = new Map();
    const update = () => {
      if (state.projectsError && !state.projects) {
        box.replaceChildren(h("div", { class: "notice", role: "alert" }, icon("alert"),
          h("div", null, h("strong", { text: "Couldn't load your saved videos." }), h("p", { class: "muted", text: state.projectsError }),
            h("div", { class: "actions" }, h("button", { type: "button", class: "btn", text: "Try again", onclick: loadProjects })))));
        return;
      }
      if (!state.projects) {
        box.replaceChildren(h("div", { class: "video-grid", "aria-busy": "true" },
          [0, 1, 2, 3].map(() => h("div", { class: "video-card" }, h("div", { class: "thumb skeleton" }), h("div", { class: "meta" }, h("span", { class: "name muted", text: "Loading…" }))))));
        return;
      }
      if (!state.projects.length) { box.replaceChildren(emptyState()); return; }
      const items = limit ? state.projects.slice(0, limit) : state.projects;
      if (box.firstChild !== grid) box.replaceChildren(grid);
      syncCards(grid, items.map((p) => ({ key: p.id, s: p })), cards, videoCard);
    };
    return { el: box, update };
  }

  function homeView() {
    const c = getComposer();
    const list = savedList(6);
    const viewAll = h("a", { class: "text-link", href: "/videos", "data-link": true }, "View all", icon("arrow"));
    const el = h("div", { class: "home" }, c.el,
      h("section", { class: "saved", "aria-labelledby": "saved-h" },
        h("div", { class: "saved-head" }, h("h1", { id: "saved-h", text: "Saved videos" }), viewAll), list.el));
    if (!state.projects) loadProjects();
    return {
      el, title: "New video", wantsList: true,
      update() { viewAll.hidden = !(state.projects && state.projects.length > 6); list.update(); },
    };
  }

  function videosView() {
    const list = savedList(0);
    const el = h("section", { class: "saved", style: { paddingLeft: "0" } },
      h("div", { class: "saved-head" }, h("h1", { text: "My videos" }),
        h("a", { class: "text-link", href: "/", "data-link": true }, icon("plus"), "New video")), list.el);
    if (!state.projects) loadProjects();
    return { el, title: "My videos", wantsList: true, update: list.update };
  }

  // ---------------------------------------------------------------------------------------------
  // project screens: shared pieces
  // ---------------------------------------------------------------------------------------------
  const STEPS = [["images", "Images"], ["clips", "Example clips"], ["theme", "Theme"], ["making", "Making"], ["finish", "Finish"]];

  function projectHeader(pid, current) {
    const title = h("span", { text: (state.project && state.project.name) || "Loading…" });
    const back = h("a", { class: "back", href: "/", "data-link": true, "aria-label": "Back to saved videos" }, icon("back"), title);
    const ol = h("ol");
    const navEl = h("nav", { class: "steps-nav", "aria-label": "Steps" }, ol);
    const count = h("span", { class: "step-count" });
    const el = h("div", { class: "proj-head" }, back, navEl, count);
    const update = () => {
      const p = state.project;
      title.textContent = p ? p.name : "Loading…";
      const shot = Logic.heroShot(p);
      const clipsOpen = p && stepFor(p) === "clips";
      const imagesDone = shot && shot.images.some((c) => c.favorite) && clipsOpen;
      const clipsDone = shot && !!shot.chosen_video_id && shot.videos.some((v) => v.favorite);
      const idx = STEPS.findIndex(([k]) => k === current);
      count.textContent = `Step ${idx + 1} of ${STEPS.length}`;
      ol.replaceChildren(...STEPS.map(([key, label], i) => {
        const done = (key === "images" && imagesDone) || (key === "clips" && clipsDone);
        const inner = [done ? icon("check") : null, h("span", { class: "num", text: String(i + 1) }), label];
        let node;
        if (key === current) node = h("span", { class: "step", "aria-current": "step" }, inner);
        else if (key === "images" || (key === "clips" && clipsOpen)) node = h("a", { class: "step", href: `/v/${pid}/${key}`, "data-link": true }, inner);
        else node = h("span", { class: "step", "data-state": "soon", title: key === "clips" ? "Approve an image first" : "Coming in the next part of the studio" }, inner);
        return h("li", null, node);
      }));
    };
    return { el, update };
  }

  // The kind of video (brief.video_type): the studio's guess until the person picks one. It can be
  // changed before and after the images are made; new prompts use it, finished work is kept.
  function typePicker(pid, idSuffix) {
    const id = `vt-${idSuffix}`;
    const sel = h("select", { class: "select", id });
    const hint = h("p", { class: "muted small type-hint", id: `${id}-hint` });
    sel.setAttribute("aria-describedby", hint.id);
    const el = h("div", { class: "field type-field" }, h("label", { class: "label", for: id, text: "Kind of video" }),
      h("div", { class: "select-wrap plain" }, sel, icon("down", "i chev")), hint);
    let shownList = null, saving = false;
    sel.addEventListener("change", async () => {
      const p = state.project;
      if (!p || !sel.value || sel.value === p.brief.video_type) return;
      saving = true; sel.disabled = true;
      try {
        state.project = await api("PATCH", `/api/projects/${pid}`, { brief: { video_type: sel.value } });
        store.set(`vs.typeguess.${pid}`, null);
        toast(`Kind of video: ${typeLabel(sel.value) || sel.value}.`);
      } catch (e) { toastError(e); }
      finally { saving = false; sel.disabled = false; if (view && view.update) view.update(); }
    });
    return {
      el,
      update() {
        const p = state.project;
        el.hidden = !p || !videoTypes().length;
        if (el.hidden) return;
        const key = videoTypes().map((t) => t.id).join(",");
        if (key !== shownList) {
          sel.replaceChildren(...videoTypes().map((t) => h("option", { value: t.id, text: t.label })));
          shownList = key;
        }
        if (!saving && document.activeElement !== sel) sel.value = p.brief.video_type || "advert";
        const shot = Logic.heroShot(p);
        const made = shot && (shot.images.length || shot.videos.length);
        const guessed = store.get(`vs.typeguess.${pid}`, false);
        hint.textContent = guessed ? "Guessed from your description. Change it if it's wrong."
          : made ? "New images and clips follow it; finished ones are kept." : "Images are worded for this kind of video.";
      },
    };
  }

  function queueFor(pid) {
    const items = (state.queue && state.queue.items) || [];
    const mine = new Map();
    let ahead = 0, aheadSeconds = 0, lastFinish = 0;
    let seenMine = false;
    for (const it of items) {
      if (it.project_id === pid) {
        mine.set(it.candidate_id, it);
        seenMine = true;
        lastFinish = Math.max(lastFinish, it.finishes_in_seconds || 0);
      } else if (!seenMine) {
        ahead++; aheadSeconds = it.finishes_in_seconds || aheadSeconds;
      }
    }
    return { mine, ahead, aheadSeconds, lastFinish };
  }

  function openLightbox(c, caption) {
    const dlg = $("#lightbox");
    const body = $(".lightbox-body", dlg);
    let media;
    if (c.media_type && c.media_type.startsWith("video/")) {
      media = h("video", { src: c.file_url, controls: true, loop: true, autoplay: true, playsinline: true });
      media.muted = true;
    } else media = h("img", { src: c.file_url, alt: caption || "" });
    body.replaceChildren(media);
    $(".lightbox-caption", dlg).textContent = caption || "";
    dlg.addEventListener("close", () => body.replaceChildren(), { once: true });
    if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
  }

  // Candidate card, updated in place so playing clips and typed text survive live updates.
  function candidateCard(kind, handlers) {
    const mediaBox = h("div", { class: "media" });
    const tick = h("span", { class: "tick", "aria-hidden": "true" }, icon("check"));
    const title = h("span", { class: "title" });
    const by = h("span", { class: "by" });
    const note = h("p", { class: "note" });
    const flag = h("p", { class: "flag", hidden: true });
    const moreBtn = h("button", { type: "button", class: "btn", hidden: true }, icon("retry"), "Try again with more movement");
    const fullBtn = h("button", { type: "button", class: "btn", hidden: true }, icon("expand"), "Make it full quality");
    const actions = h("div", { class: "actions" });
    const askBox = h("div", { class: "ask", hidden: true });
    const el = h("article", { class: "cand" }, mediaBox, h("div", { class: "meta" }, title, by), note, flag, actions, moreBtn, fullBtn, askBox);
    if (handlers.more) moreBtn.onclick = () => handlers.more(c);
    if (handlers.full) fullBtn.onclick = () => handlers.full(c);
    let shownKey = null, c = null, mediaEl = null, overlay = null, playerParts = null;

    function setMedia(cand) {
      const key = `${cand.status}|${cand.file_url}`;
      if (key === shownKey) return;
      shownKey = key;
      mediaBox.replaceChildren();
      mediaEl = null; playerParts = null;
      if (cand.file_url && cand.status === "done") {
        if (cand.media_type && cand.media_type.startsWith("video/")) {
          const v = h("video", { src: cand.file_url, loop: true, autoplay: true, playsinline: true, preload: "auto" });
          v.muted = true;
          mediaEl = v;
          mediaBox.appendChild(v);
          mediaBox.appendChild(player(v));
        } else {
          mediaEl = h("img", { src: cand.file_url, alt: `${kind === "video" ? "Clip" : "Image"} from ${modelName(cand.model_id)}`, loading: "lazy" });
          mediaBox.appendChild(mediaEl);
          if (kind === "video") mediaBox.appendChild(h("span", { class: "demo-tag", text: "Demo loop" }));
        }
        mediaBox.appendChild(h("button", { type: "button", class: "expand", "aria-label": "View larger", onclick: () => openLightbox(c, c.prompt) }, icon("expand")));
        mediaBox.classList.remove("waiting");
      } else {
        mediaBox.classList.add("waiting");
      }
      mediaBox.appendChild(tick);
      overlay = h("div", { class: "overlay" });
      if (cand.status === "done") overlay.hidden = true;
      mediaBox.appendChild(overlay);
    }

    function player(v) {
      const btn = h("button", { type: "button", "aria-label": "Pause" }, icon("pause"));
      const time = h("span", { class: "time", text: "0:00 / 0:03" });
      const fill = h("span");
      const bar = h("div", { class: "bar" }, fill);
      const fmt = (t) => `0:${String(Math.floor(t || 0)).padStart(2, "0")}`;
      v.addEventListener("timeupdate", () => {
        time.textContent = `${fmt(v.currentTime)} / ${fmt(v.duration || 3)}`;
        fill.style.width = `${(v.currentTime / (v.duration || 3)) * 100}%`;
      });
      const sync = () => { btn.replaceChildren(icon(v.paused ? "play" : "pause")); btn.setAttribute("aria-label", v.paused ? "Play" : "Pause"); };
      v.addEventListener("play", sync); v.addEventListener("pause", sync);
      btn.onclick = () => { if (v.paused) v.play().catch(() => {}); else v.pause(); };
      playerParts = { v };
      return h("div", { class: "player" }, btn, time, bar);
    }

    function setOverlay(cand, q) {
      if (!overlay) return;
      if (cand.status === "done") { overlay.hidden = true; return; }
      overlay.hidden = false;
      overlay.dataset.state = cand.status;
      if (cand.status === "running") {
        const pct = Math.round((cand.progress || 0) * 100);
        const left = modelEta(cand.model_id, cand.quality) * (1 - (cand.progress || 0));
        overlay.replaceChildren(h("div", { class: "pct num", text: `${pct}%` }),
          h("div", { class: "bar", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": String(pct), "aria-label": "Progress" },
            h("span", { style: { width: `${pct}%` } })),
          h("div", { class: "small-t eta", text: Logic.runningText(cand, q, left) }));
      } else if (cand.status === "queued") {
        const starts = q ? Math.max(0, (q.finishes_in_seconds || 0) - (q.eta_seconds || 0)) : null;
        if (cand.waiting_for_comfy) overlay.replaceChildren(icon("clock"), h("div", { class: "big", text: "Waiting for ComfyUI" }),
          h("div", { class: "small-t eta", text: "Starts once ComfyUI is open" }));
        else overlay.replaceChildren(icon("clock"), h("div", { class: "big", text: "Next in line" }),
          h("div", { class: "small-t eta", text: starts == null ? "Waiting for the Mac" : starts < 45 ? "Starting soon" : `Starts in about ${fmtDuration(starts)}` }));
      } else if (cand.status === "failed") {
        overlay.replaceChildren(icon("alert"), h("div", { class: "big", text: "This one stopped" }),
          h("div", { class: "small-t err", text: Logic.plainError(cand.error), title: cand.error || null }));
      } else {
        overlay.replaceChildren(h("div", { class: "small-t", text: "Cancelled" }));
      }
    }

    function setActions(cand) {
      const btns = [];
      if (ACTIVE.has(cand.status)) {
        btns.push(h("button", { type: "button", class: "btn", onclick: () => handlers.cancel(c) }, icon("x"), "Cancel"));
        actions.className = "actions one";
      } else if (cand.status === "failed") {
        btns.push(h("button", { type: "button", class: "btn", onclick: () => handlers.reject(c) }, icon("x"), "Remove"));
        btns.push(h("button", { type: "button", class: "btn", onclick: () => handlers.retry(c) }, icon("retry"), "Try again"));
        actions.className = "actions";
      } else {
        btns.push(h("button", { type: "button", class: "btn", "aria-label": `Reject ${title.textContent}`, onclick: () => handlers.reject(c) }, icon("x"), "Reject"));
        btns.push(cand.favorite
          ? h("button", { type: "button", class: "btn btn-selected", "aria-pressed": "true", onclick: () => handlers.approve(c, false) }, icon("check"), "Approved")
          : h("button", { type: "button", class: "btn", "aria-pressed": "false", onclick: () => handlers.approve(c, true) }, icon(kind === "video" ? "check" : "plus"), "Approve"));
        actions.className = "actions";
      }
      actions.replaceChildren(...btns);
    }

    // Per-clip "ask for a change".
    if (handlers.ask) {
      const input = h("input", { class: "input", type: "text", placeholder: "e.g. slower, less camera shake", "aria-label": "Describe the change" });
      const sendBtn = h("button", { type: "button", class: "btn", text: "Send" });
      const send = () => { const t = input.value.trim(); if (!t) { input.focus(); return; } handlers.ask(c, t); input.value = ""; askBox.hidden = true; };
      sendBtn.onclick = send;
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); send(); } });
      askBox.replaceChildren(input, sendBtn);
    }
    const askToggle = handlers.ask ? h("button", { type: "button", class: "text-link small", style: { fontSize: "14px", justifySelf: "start" },
      onclick: () => { askBox.hidden = !askBox.hidden; if (!askBox.hidden) $("input", askBox).focus(); } }, "Ask for a change") : null;
    if (askToggle) el.insertBefore(askToggle, askBox);

    return {
      el,
      get media() { return playerParts ? playerParts.v : null; },
      update(cand, q, meta) {
        c = cand;
        el.classList.toggle("approved", !!cand.favorite && cand.status === "done");
        title.textContent = meta.title;
        by.textContent = meta.by || "";
        note.textContent = meta.note || "";
        note.hidden = !meta.note;
        const f = meta.flag;
        flag.hidden = !f;
        if (f) { setKids(flag, icon("alert"), f.text); flag.title = f.title || ""; }
        moreBtn.hidden = !(f && f.more && handlers.more && cand.status === "done");
        moreBtn.disabled = !!meta.morePending;
        fullBtn.hidden = !(handlers.full && meta.full && cand.status === "done");
        fullBtn.disabled = !!(meta.full && meta.full.pending);
        if (meta.full) fullBtn.replaceChildren(icon(meta.full.pending ? "clock" : "expand"), meta.full.pending ? "Full quality on its way" : "Make it full quality");
        moreBtn.replaceChildren(icon(meta.morePending ? "clock" : "retry"), meta.morePending ? "More movement on its way" : "Try again with more movement");
        setMedia(cand);
        setOverlay(cand, q);
        setActions(cand);
        if (askToggle) askToggle.hidden = cand.status !== "done";
      },
    };
  }
  const setKids = (el, ...kids) => { el.replaceChildren(); append(el, kids); };
  const capital = (s) => s ? s[0].toUpperCase() + s.slice(1) : s;

  function syncCards(container, items, cards, make) {
    const seen = new Set();
    items.forEach((it, i) => {
      let card = cards.get(it.key);
      if (!card) { card = make(it); cards.set(it.key, card); }
      card.update(it);
      const node = card.el;
      if (container.children[i] !== node) container.insertBefore(node, container.children[i] || null);
      seen.add(it.key);
    });
    for (const [key, card] of cards) if (!seen.has(key)) { card.el.remove(); cards.delete(key); }
  }

  // Reject with a short undo window; running/queued work is cancelled straight away.
  function rejectCandidate(p, c, label) {
    if (ACTIVE.has(c.status)) return cancelCandidate(p, c);
    hidden.add(c.id);
    if (view && view.update) view.update();
    let undone = false;
    const commit = async () => {
      window.removeEventListener("pagehide", onHide);
      if (undone) return;
      try {
        const fresh = await api("POST", `/api/projects/${p.id}/candidates/${c.id}/reject`, {});
        if (state.project && state.project.id === fresh.id) state.project = fresh;
      } catch (e) { hidden.delete(c.id); toastError(e); }
      hidden.delete(c.id);
      projectChanged(p.id);
    };
    const onHide = () => {
      if (!undone) fetch(`/api/projects/${p.id}/candidates/${c.id}/reject`, { method: "POST", keepalive: true,
        headers: { "Content-Type": "application/json" }, body: "{}" });
      undone = true;
    };
    window.addEventListener("pagehide", onHide);
    const timer = setTimeout(commit, 6000);
    toast(`${label} rejected.`, {
      action: "Undo", timeout: 6000,
      onAction: () => { undone = true; clearTimeout(timer); window.removeEventListener("pagehide", onHide); hidden.delete(c.id); if (view && view.update) view.update(); },
    });
  }
  async function cancelCandidate(p, c) {
    try { state.project = await api("POST", `/api/projects/${p.id}/candidates/${c.id}/cancel`); if (view && view.update) view.update(); }
    catch (e) { toastError(e); }
  }
  async function retryCandidate(p, c) {
    try {
      state.project = await api("POST", `/api/projects/${p.id}/candidates/${c.id}/regenerate`, {});
      await api("DELETE", `/api/projects/${p.id}/candidates/${c.id}`).catch(() => {});
      projectChanged(p.id);
    } catch (e) { toastError(e); }
  }

  // Dismiss only hides the notice; it never starts work again. "Try again" is the only retry.
  // A failure the "Connect your AI" panel can help with (not installed, signed out, offline) also gets
  // a button that opens it (``reason``: last_error.reason, when known; ``provider``: which AI failed).
  function errorNotice(message, onRetry, onDismiss, reason, provider) {
    return h("div", { class: "notice", role: "alert" }, icon("alert"),
      h("div", null, h("strong", { text: "The director couldn't finish that." }),
        h("p", { text: Logic.plainError(message, "Something went wrong."), title: message || null }),
        h("div", { class: "actions" },
          onRetry ? h("button", { type: "button", class: "btn btn-selected", onclick: onRetry }, icon("retry"), "Try again") : null,
          connectButton(reason, message, provider),
          h("button", { type: "button", class: "btn btn-quiet", text: "Dismiss", onclick: () => { onDismiss(); if (view && view.update) view.update(); } }))));
  }
  function connectButton(reason, message, provider) {
    if (!Logic.connectNeeded(reason, message)) return null;
    const focus = provider === "codex_cli" ? "chatgpt" : provider === "claude_cli" ? "claude" : null;
    return h("button", { type: "button", class: "btn", onclick: () => AiPanel.open(focus) }, "Connect your AI");
  }

  // ---------------------------------------------------------------------------------------------
  // 06b · Connect your AI: sign in to Claude or ChatGPT with the official programs, choose who plans
  // the videos. ``AiPanel.panel()`` is the panel on its own (task 10 shows it on the Settings screen);
  // ``AiPanel.open()`` shows it in the dialog. The studio never asks for or shows a password, code,
  // token, sign-in link or email: the program's own sign-in page does all of that in the browser.
  // ---------------------------------------------------------------------------------------------
  const AiPanel = {
    data: null, error: null, mounted: 0, timer: null, listeners: new Set(), busy: new Set(), seen: new Map(),
    async load(refresh) {
      try {
        const data = await api("GET", refresh ? "/api/ai?refresh=1" : "/api/ai");
        this.noteResults(data);
        this.data = data; this.error = null;
      } catch (e) { this.error = e.message; }
      this.notify();
      return this.data;
    },
    // A sign-in that just ended: say so once (the card shows the rest).
    noteResults(data) {
      for (const prog of Object.values((data && data.programs) || {})) {
        const r = prog.signin;
        if (!r) continue;
        const before = this.seen.get(prog.id);
        this.seen.set(prog.id, `${r.id}:${r.status}`);
        if (!before || !before.startsWith(`${r.id}:`) || before === `${r.id}:${r.status}` || r.status === "running") continue;
        if (r.status === "done") toast(`Signed in to ${prog.name}.`);
      }
    },
    notify() { syncAiButton(); this.listeners.forEach((fn) => fn()); },
    // Quick checks while something may change by itself (a sign-in, an install), slow ones otherwise.
    schedule() {
      clearTimeout(this.timer); this.timer = null;
      const wait = Logic.aiPollDelay(this.data, this.mounted);
      if (wait == null) return;
      this.timer = setTimeout(() => this.load().then(() => this.schedule()), wait);
    },
    async act(path, program, body) {
      this.busy.add(program); this.notify();
      try {
        const prog = await api("POST", path, { program, ...(body || {}) });
        if (this.data && prog && prog.id) this.data.programs[prog.id] = prog;
        if (prog && prog.signin) this.seen.set(prog.id, `${prog.signin.id}:${prog.signin.status}`);
        if (prog && prog.terminal_opened) toast(`Terminal opened. Finish signing in to ${prog.name} there.`);
        return prog;
      } catch (e) { toastError(e); return null; }
      finally { this.busy.delete(program); this.notify(); this.schedule(); }
    },
    async choose(provider) {
      this.busy.add("choice"); this.notify();
      try {
        await api("PATCH", "/api/settings", { director_provider: provider });
        await this.load();
        loadHealth();
      } catch (e) { toastError(e); }
      finally { this.busy.delete("choice"); this.notify(); }
    },
    panel(opts = {}) {
      const self = this;
      const nowLine = h("p", { class: "ai-now muted", "aria-live": "polite" });
      const help = h("p", { class: "muted small" });
      const radios = ["auto", "claude_cli", "codex_cli"].map((v) => {
        const input = h("input", { type: "radio", name: `ai-choice-${opts.id || "dlg"}`, value: v });
        input.onchange = () => { if (input.checked) self.choose(v); };
        return { v, input, label: h("label", null, input, h("span", null, icon("check"), v === "auto" ? "Auto" : v === "claude_cli" ? "Claude" : "ChatGPT")) };
      });
      const choice = h("fieldset", { class: "ai-choice" }, h("legend", { text: "Who plans your videos?" }),
        h("div", { class: "segmented" }, radios.map((r) => r.label)), help, nowLine);
      const cards = h("div", { class: "ai-cards" });
      const cardEls = new Map();
      const errBox = h("p", { class: "error-text", role: "alert" });
      const foot = h("div", { class: "ai-foot" },
        h("p", { text: "This uses your own Claude or ChatGPT plan. No API key is needed. Video Studio never sees your email, password, sign-in codes or tokens: you sign in on the company’s own page." }),
        h("details", null, h("summary", { text: "How to sign out" }),
          h("p", null, "Sign out in the official programs, in Terminal: ", h("code", { text: "claude auth logout" }), " for Claude, ",
            h("code", { text: "codex logout" }), " for ChatGPT. This panel then shows them as signed out.")));
      const el = h("div", { class: "ai-panel" }, choice, errBox, cards, foot);

      function card(prog) {
        const t = Logic.aiCardText(prog);
        const busy = self.busy.has(prog.id);
        const chip = h("span", { class: "ai-chip", "data-tone": t.tone === "wait" ? null : t.tone || null },
          t.tone === "wait" ? h("span", { class: "spinner", "aria-hidden": "true" }) : t.tone === "done" ? icon("check") : t.tone === "error" ? icon("alert") : null, t.chip);
        const kids = [h("div", { class: "ai-card-head" },
          h("div", null, h("h3", { text: prog.name }), h("p", { class: "muted", text: prog.program })), chip)];
        const recommended = prog.id === recommendedId();
        const signInBtn = (label = "Sign in") => h("button", { type: "button", class: recommended ? "btn btn-primary" : "btn", disabled: busy,
          onclick: () => self.act("/api/ai/sign-in", prog.id) }, label);
        if (prog.state === "signing_in") {
          kids.push(h("p", { class: "ai-line" }, h("strong", { text: t.line }),
            `${prog.name}’s sign-in page opened in your browser. This card turns ready by itself.`));
          kids.push(h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-quiet", disabled: busy, text: "Cancel",
            onclick: () => self.act("/api/ai/sign-in/cancel", prog.id) })));
          kids.push(terminalHelp(prog, "Browser showing a code, or no page opened?"));
        } else {
          kids.push(h("p", { class: "ai-line", text: t.line }));
        }
        if (prog.state === "not_installed") {
          const cmd = prog.install.command;
          kids.push(h("div", { class: "cmd-row" }, h("code", { class: "cmd", text: cmd }),
            h("button", { type: "button", class: "btn", onclick: async () => {
              try { await navigator.clipboard.writeText(cmd); toast("Install command copied."); } catch (_) { toast("Select the command and copy it."); }
            } }, "Copy")));
          kids.push(h("div", { class: "actions" },
            h("a", { class: "text-link", href: prog.install.url, target: "_blank", rel: "noopener noreferrer" }, "Installation guide", icon("external")),
            h("span", { class: "ai-watch", role: "status" }, h("span", { class: "pulse", "aria-hidden": "true" }), "Watching for the install…")));
          if (prog.install.other) kids.push(h("p", { class: "muted small", text: `Or ${prog.install.other}. Video Studio doesn’t download or run an installer itself.` }));
        }
        if (prog.state === "signed_out" || prog.state === "wrong_login") kids.push(h("div", { class: "actions" }, signInBtn(prog.state === "wrong_login" ? "Sign in with your plan" : "Sign in")));
        if (prog.state === "wrong_login") kids.push(h("p", { class: "muted small", text: `Or sign out first in Terminal with ${prog.sign_out.command}.` }));
        if (prog.state === "unknown") kids.push(h("div", { class: "actions" }, h("button", { type: "button", class: "btn", text: "Check again", onclick: () => self.load(true) })));
        const res = Logic.aiSignInResult(prog);
        if (prog.terminal_watch && !["ready", "signing_in", "not_installed"].includes(prog.state)) {
          kids.push(h("span", { class: "ai-watch", role: "status" }, h("span", { class: "pulse", "aria-hidden": "true" }),
            "Waiting for you to finish in Terminal. This card turns ready by itself."));
        } else if (res && prog.state !== "signing_in") {
          kids.push(h("p", { class: `ai-result${res.error ? " err" : " muted"}`, role: res.error ? "alert" : "status", text: res.text }));
          if (res.terminal) kids.push(terminalHelp(prog, "Finish in Terminal instead"));
        }
        return kids;
      }
      function terminalHelp(prog, title) {
        const cmd = prog.sign_in.command;
        return h("div", { class: "ai-help" }, h("strong", { text: title }),
          prog.sign_in.terminal
            ? h("p", { text: `Open Terminal runs ${cmd} there. Follow the steps in Terminal; if the browser shows a code, paste it into Terminal, not here.` })
            : h("p", { text: `Open a terminal and run ${cmd}. If the browser shows a code, paste it there, not here.` }),
          prog.sign_in.terminal
            ? h("div", { class: "actions" }, h("button", { type: "button", class: "btn", disabled: self.busy.has(prog.id),
              onclick: () => self.act("/api/ai/terminal", prog.id) }, icon("terminal"), "Open Terminal"))
            : h("div", { class: "cmd-row" }, h("code", { class: "cmd", text: cmd })));
      }
      // The one next step that gets the yellow button: the first AI not ready, when none is ready.
      function recommendedId() {
        const progs = (self.data && self.data.order || []).map((k) => self.data.programs[k]);
        if (progs.some((x) => x.ready)) return null;
        const next = progs.find((x) => x.state === "signed_out" || x.state === "wrong_login");
        return next ? next.id : null;
      }
      const keys = new Map();
      function update() {
        const d = self.data;
        errBox.textContent = self.error && !d ? `Couldn’t check your AI: ${self.error}` : "";
        if (!d) { cards.replaceChildren(h("p", { class: "status-line muted" }, h("span", { class: "spinner", "aria-hidden": "true" }), "Checking this Mac…")); return; }
        const setting = d.director.setting;
        for (const r of radios) { r.input.checked = r.v === setting; r.input.disabled = self.busy.has("choice"); }
        help.textContent = Logic.AI_CHOICE_HELP[setting] || "";
        const now = Logic.aiNowLine(d);
        nowLine.textContent = now.text;
        nowLine.classList.toggle("warn", now.warn);
        if (cards.firstChild && !cards.firstChild.classList.contains("ai-card")) cards.replaceChildren();
        for (const id of d.order) {
          const prog = d.programs[id];
          let box = cardEls.get(id);
          if (!box) { box = h("section", { class: "ai-card", id: `ai-card-${id}`, "aria-label": prog.name }); cardEls.set(id, box); cards.append(box); }
          // Rebuilt only when something on it changed, so a poll never moves the keyboard focus.
          const key = JSON.stringify([prog.state, prog.plan, prog.signin && [prog.signin.id, prog.signin.status], self.busy.has(id), recommendedId(), prog.sign_in.terminal, prog.terminal_watch]);
          if (keys.get(id) !== key) { keys.set(id, key); box.replaceChildren(...card(prog)); }
          box.classList.toggle("focus", opts.focus === id);
        }
      }
      this.listeners.add(update);
      this.mounted += 1;
      update();
      this.load().then(() => this.schedule());
      return {
        el, update,
        focus(id) { opts.focus = id; update(); const c = cardEls.get(id); if (c) c.scrollIntoView({ block: "nearest" }); },
        destroy() { self.listeners.delete(update); self.mounted = Math.max(0, self.mounted - 1); self.schedule(); },
      };
    },
    current: null,
    open(focus) {
      const dlg = $("#ai-dialog");
      if (!dlg) return;
      if (!this.current) {
        this.current = this.panel({ id: "dlg", focus: focus || null });
        $(".ai-dialog-body", dlg).replaceChildren(this.current.el);
        // Toasts go inside the dialog while it is open: a modal dialog covers everything else.
        const toasts = $("#toasts");
        dlg.append(toasts);
        dlg.addEventListener("close", () => {
          if (this.current) this.current.destroy();
          this.current = null;
          $(".ai-dialog-body", dlg).replaceChildren();
          document.body.append(toasts);
        }, { once: true });
        if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
      }
      if (focus) setTimeout(() => this.current && this.current.focus(focus), 50);
    },
  };
  function syncAiButton() {
    const btn = $("#ai-btn");
    if (!btn) return;
    const b = Logic.aiButton(AiPanel.data);
    btn.dataset.state = b.state;
    $(".long", btn).textContent = b.long;
    $(".short", btn).textContent = b.short;
    btn.setAttribute("aria-label", b.state === "ready" ? `${b.long} plans your videos. Connect your AI` : "Connect your AI");
    btn.title = b.state === "ready" ? `${b.long} plans your videos` : "Connect your AI";
  }
  $("#ai-btn").addEventListener("click", () => AiPanel.open());
  $("#ai-dialog-close").addEventListener("click", () => $("#ai-dialog").close());

  // ---------------------------------------------------------------------------------------------
  // Step 1: images
  // ---------------------------------------------------------------------------------------------
  function imagesView(pid) {
    const head = projectHeader(pid, "images");
    const sub = h("p", { class: "sub" });
    const status = h("div", { role: "status", "aria-live": "polite" });
    const grid = h("div", { class: "cand-grid" });
    const emptyBox = h("div");
    const cards = new Map();
    const feedback = h("input", { class: "input", type: "text", id: "img-feedback", maxlength: 500, placeholder: "Try a softer shadow under the shoe…" });
    const feedbackBtn = h("button", { type: "button", class: "btn", text: "Make variations" });
    const feedbackHint = h("p", { class: "muted small" });
    const ask = h("section", { class: "ask-panel", "aria-labelledby": "ask-h" },
      h("label", { class: "label", id: "ask-h", for: "img-feedback", text: "Ask for changes" }),
      h("div", { class: "ask-row" }, feedback, feedbackBtn), feedbackHint);
    const summary = h("div", { class: "summary" });
    const next = h("button", { type: "button", class: "btn btn-primary" }, "Make example clips", icon("arrow"));
    const bar = h("div", { class: "action-bar" }, summary, next);
    const kindPick = typePicker(pid, "images");
    const offerBox = h("div");
    const thingsBox = h("div");
    const make = h("button", { type: "button", class: "btn btn-primary", text: "Make images", hidden: true });
    bar.appendChild(make);
    const thingBtn = h("button", { type: "button", class: "btn btn-primary", hidden: true });
    bar.appendChild(thingBtn);
    const el = h("div", null, head.el,
      h("div", { class: "screen-head" }, h("div", null, h("h1", { text: "Choose your images" }), sub), kindPick.el),
      status, thingsBox, offerBox, emptyBox, grid, ask, bar);

    // Page two (task 06f): what the video needs, a picture of each thing, then scenes. The idea is read once,
    // straight after "Continue to images" (the idea page asks); this page never calls the director by itself.
    const THING_ICON = { person: "person", object: "bottle", place: "pin" };
    const PHOTO_TYPES = ["image/jpeg", "image/png", "image/gif", "image/webp", "image/heic", "image/heif", "image/avif"];
    const thingRows = new Map();       // thing id -> {el, name, descr, update}: kept, so typing and focus survive updates
    const groupErr = new Map();        // thing id -> a photo error shown in its group
    const changeOpen = new Set();      // picture ids whose "Ask for a change" field is open
    const changeFields = new Map();    // picture id -> its field, kept so typing survives updates
    let saveChain = Promise.resolve();
    let planWanted = false;
    const thingsActive = (p) => !!(p && p.things && ["planning", "unread", "planned", "pictures"].includes(p.things.status));
    const tpost = (path, body) => api("POST", path, body || {}).then((out) => { state.project = out; update(); return out; }).catch(toastError);
    // The list as the rows show it now (typed text included), so a second edit never undoes the first.
    const rowItems = (t) => t.items.map((y) => {
      const r = thingRows.get(y.id);
      return { id: y.id, name: r ? r.name.value : y.name, description: r ? r.descr.value : y.description };
    });
    const saveList = (items) => {
      saveChain = saveChain.then(() => api("PATCH", `/api/projects/${pid}/things`, { things: items }))
        .then((out) => { state.project = out; update(); }).catch(toastError);
      return saveChain;
    };
    function readIdea() {
      planWanted = true;
      tpost(`/api/projects/${pid}/things/plan`).finally(() => { planWanted = false; });
    }
    function uploadThingPhoto(x, f) {
      groupErr.delete(x.id);
      if (!PHOTO_TYPES.includes((f.type || "").toLowerCase()) && !/\.(jpe?g|png|gif|webp|heic|heif|avif)$/i.test(f.name)) {
        groupErr.set(x.id, "That file type can’t be used. Choose a JPG, PNG, GIF, WebP, HEIC or AVIF photo."); update(); return;
      }
      if (f.size > 25 * 1024 * 1024) { groupErr.set(x.id, "Choose a photo up to 25 MB."); update(); return; }
      const xhr = new XMLHttpRequest();
      xhr.open("POST", `/api/references/upload?${new URLSearchParams({ filename: f.name })}`);
      xhr.setRequestHeader("Content-Type", f.type || "application/octet-stream");
      xhr.onload = () => {
        const body = safeJson(xhr.responseText) || {};
        if (xhr.status === 201) tpost(`/api/projects/${pid}/things/${x.id}/photo`, { reference_id: body.id });
        else { groupErr.set(x.id, body.error || "Choose a JPG, PNG, GIF, WebP, HEIC or AVIF photo."); update(); }
      };
      xhr.onerror = () => { groupErr.set(x.id, "The upload didn’t reach the studio. Try again."); update(); };
      xhr.send(f);
    }
    function uploadButton(x, cls, label) {
      const file = h("input", { type: "file", accept: "image/jpeg,image/png,image/gif,image/webp,image/heic,image/avif", hidden: true,
        "aria-label": `Upload your own photo of ${x.name}` });
      file.onchange = () => { if (file.files[0]) uploadThingPhoto(x, file.files[0]); file.value = ""; };
      return h("span", { class: "thing-upload" }, h("button", { type: "button", class: cls, onclick: () => file.click() }, icon("upload"), label), file);
    }
    function planRow(t, x) {
      let r = thingRows.get(x.id);
      if (!r) {
        const name = h("input", { class: "input thing-name", type: "text", maxlength: 80, "aria-label": "Name" });
        const descr = h("input", { class: "input", type: "text", maxlength: 300, "aria-label": "Description" });
        const ic = h("span", { class: "thing-icon" });
        const tail = h("div", { class: "thing-photo" });
        const note = h("p", { class: "muted small thing-note" });
        const remove = h("button", { type: "button", class: "btn btn-quiet btn-icon" }, icon("trash"));
        const el = h("div", { class: "thing-row", "data-thing": x.id }, ic, name, descr, tail, remove, note);
        name.value = x.name; descr.value = x.description;
        r = { el, name, descr, ic, tail, note, remove, shown: { name: x.name, description: x.description } };
        const save = () => { const cur = state.project && state.project.things; if (cur) saveList(rowItems(cur)); };
        name.onchange = save; descr.onchange = save;
        thingRows.set(x.id, r);
      }
      // Live updates change a field only when nobody is typing in it and it still shows what it showed.
      for (const [inp, key] of [[r.name, "name"], [r.descr, "description"]]) {
        if (document.activeElement !== inp && inp.value === r.shown[key]) inp.value = x[key];
        r.shown[key] = x[key];
      }
      r.ic.replaceChildren(icon(THING_ICON[x.kind] || "image"));
      r.remove.setAttribute("aria-label", `Remove ${x.name}`);
      r.remove.onclick = () => {
        const cur = state.project.things, before = rowItems(cur);
        if (cur.items.length <= 1) { toast("Keep at least one thing."); return; }
        saveList(before.filter((y) => y.id !== x.id)).then(() =>
          toast(`Removed ${x.name}.`, { action: "Undo", timeout: 8000, onAction: () => saveList(before) }));
      };
      const own = x.approved_id && (t.images || []).some((c) => c.id === x.approved_id && c.source === "upload");
      r.tail.replaceChildren(own ? h("span", { class: "chip", "data-tone": "ok" }, icon("check"), "Your photo") : uploadButton(x, "btn", "Upload your own"));
      r.note.textContent = groupErr.get(x.id) || (x.kind === "person" ? "Only use a photo of someone who has agreed to it." : "");
      r.note.className = groupErr.get(x.id) ? "error-text small thing-note" : "muted small thing-note";
      return r.el;
    }
    function thingCard(p, t, x, c) {
      const chosen = x.approved_id === c.id;
      const ar = arCss(p.brief.aspect_ratio);
      let media;
      const failed = c.status === "failed" ? Logic.failedCardText(c) : null;
      if (c.status === "done" && c.file_url) media = h("img", { src: c.file_url, alt: `${x.name}, ${modelName(c.model_id)}`, loading: "lazy" });
      else if (failed) media = h("div", { class: "thing-failed", role: "alert" }, icon("alert"), h("strong", { text: "Picture failed" }),
        h("span", { class: "muted small", text: failed.text }));
      else media = h("div", { class: "thing-making" }, h("span", { class: "spinner", "aria-hidden": "true" }),
        h("span", { class: "muted small", text: c.status === "running" ? `Making… ${Math.round((c.progress || 0) * 100)}%` : c.waiting_for_comfy ? "Waiting for ComfyUI" : "Waiting its turn" }));
      const kids = [h("div", { class: "thing-media", style: `aspect-ratio:${ar}` }, media),
        h("strong", { class: "thing-model", text: c.source === "upload" ? "Your photo" : modelName(c.model_id) })];
      if (c.model_note) kids.push(h("p", { class: "muted small", text: c.model_note }));
      if (failed) {
        if (failed.command) {
          kids.push(h("details", { class: "thing-help" }, h("summary", { text: "How to get this model" }),
            h("p", { class: "muted small", text: "Run this in Terminal, then restart ComfyUI. Video Studio won’t download it for you." }),
            commandBlock(failed.command)));
        }
        kids.push(h("div", { class: "thing-buttons" },
          h("button", { type: "button", class: "btn", onclick: () => rejectCandidate(p, c, `The ${x.name} picture`) }, icon("x"), "Remove"),
          h("button", { type: "button", class: "btn btn-selected", onclick: () => retryCandidate(p, c) }, icon("retry"), "Try again")));
      } else if (c.status === "done") {
        kids.push(h("div", { class: "thing-buttons" },
          c.source === "upload" ? uploadButton(x, "btn", "Replace")
            : h("button", { type: "button", class: "btn", onclick: () => rejectCandidate(p, c, `The ${x.name} picture`) }, icon("x"), "Reject"),
          h("button", { type: "button", class: chosen ? "btn btn-chosen" : "btn", "aria-pressed": String(chosen),
            onclick: () => tpost(`/api/projects/${pid}/things/${x.id}/approve`, { candidate_id: chosen ? null : c.id }) },
          icon(chosen ? "check" : "plus"), chosen ? (c.source === "upload" ? "Your photo" : "Approved") : "Approve")));
        if (c.source !== "upload") {
          if (changeOpen.has(c.id)) {
            if (!changeFields.has(c.id)) changeFields.set(c.id, h("input", { class: "input", type: "text", maxlength: 500, placeholder: "e.g. make the label green", "aria-label": `Change to ${x.name}` }));
            const field = changeFields.get(c.id);
            const send = () => {
              const words = field.value.trim();
              if (!words) { field.focus(); return; }
              changeOpen.delete(c.id); changeFields.delete(c.id);
              // A new picture with the change; the original is kept. The words go to the director as feedback
              // (the prompt is reworked once, not grown by every request).
              tpost(`/api/projects/${pid}/candidates/${c.id}/regenerate`, Logic.changeRequestBody(words));
            };
            field.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); send(); } };
            kids.push(h("div", { class: "ask-row" }, field, h("button", { type: "button", class: "btn btn-primary", text: "Send", onclick: send })));
          } else {
            kids.push(h("button", { type: "button", class: "link-btn", text: "Ask for a change", onclick: () => { changeOpen.add(c.id); update(); const fl = changeFields.get(c.id); if (fl) fl.focus(); } }));
          }
        }
      }
      return h("div", { class: `thing-card${chosen ? " chosen" : ""}`, "data-candidate": c.id }, kids);
    }
    function uploadTile(x) {
      const file = h("input", { type: "file", accept: "image/jpeg,image/png,image/gif,image/webp,image/heic,image/avif", hidden: true });
      file.onchange = () => { if (file.files[0]) uploadThingPhoto(x, file.files[0]); file.value = ""; };
      const tile = h("div", { class: "dropzone thing-drop", tabindex: "0", role: "button", "aria-label": `Upload your own photo of ${x.name}` },
        icon("upload"), h("strong", { text: "Upload your own" }), h("span", { class: "small" }, "Drop a photo here or ", h("span", { class: "browse", text: "browse" })));
      tile.onclick = () => file.click();
      tile.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); file.click(); } };
      tile.ondragover = (e) => { e.preventDefault(); tile.classList.add("over"); };
      tile.ondragleave = () => tile.classList.remove("over");
      tile.ondrop = (e) => { e.preventDefault(); tile.classList.remove("over"); if (e.dataTransfer.files[0]) uploadThingPhoto(x, e.dataTransfer.files[0]); };
      const err = groupErr.get(x.id);
      return h("div", { class: "thing-card" }, tile, file,
        h("p", { class: err ? "error-text small" : "muted small", role: err ? "alert" : null,
          text: err || (x.kind === "person" ? "Only use a photo of someone who has agreed to it." : "Photos up to 25 MB · Approved straight away") }));
    }
    const groupState = (t, x) => {
      const c = (t.images || []).find((y) => y.id === x.approved_id);
      return c ? (c.source === "upload" ? "Your photo" : "Approved") : "Choose one";
    };
    function thingPanel(p) {
      const t = p.things;
      if (!t) {
        // Only for a video that hasn't started its images: reading the idea is asked for, never by itself.
        const shot = Logic.heroShot(p);
        if ((shot && shot.images.length) || planWanted) return null;
        if (p.busy) return h("p", { class: "status-line muted" }, `The director is busy (${p.busy.message}). You can read your idea when it’s done.`);
        return h("div", { class: "notice" }, icon("spark"), h("div", null, h("strong", { text: "Work out what the video needs" }),
          h("p", { text: "We read your idea and list each person, product and place that needs its own picture." }),
          h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-selected", onclick: readIdea }, icon("retry"), "Read my idea"))));
      }
      if (t.status === "planning") return h("div", { class: "things-panel" }, h("p", { class: "status-line" }, h("span", { class: "spinner", "aria-hidden": "true" }), `${directorName()} is reading your idea…`));
      if (t.status === "unread") return h("div", { class: "notice", role: "alert" }, icon("alert"), h("div", null,
        h("strong", { text: "We couldn’t read your idea this time." }),
        h("p", { text: p.busy ? `The director is busy (${p.busy.message}). Try again when it’s done.` : "Try again, or make images of the whole idea." }),
        h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-selected", disabled: !!p.busy, onclick: readIdea }, icon("retry"), "Try again"),
          p.last_error ? connectButton(p.last_error.reason, p.last_error.message, p.last_error.provider) : null,
          h("button", { type: "button", class: "btn btn-quiet", text: "Make images of the whole idea", onclick: () => tpost(`/api/projects/${pid}/things/skip`) }))));
      if (t.status === "single" || t.status === "whole_scene") return null;
      if (t.status === "scenes") return scenesSummary(p, t);
      const combine = thingInfo && thingInfo.combine;
      const kids = [];
      if (t.status === "planned") {
        kids.push(h("div", { class: "thing-head", "aria-hidden": "true" }, h("span"), h("span", { text: "Name" }), h("span", { text: "Description" }), h("span", { text: "Your photo · Optional" })));
        kids.push(h("div", { class: "thing-rows" }, t.items.map((x) => planRow(t, x))));
        const full = t.items.length >= 6;
        kids.push(h("div", { class: "thing-add" }, h("button", { type: "button", class: "link-btn", disabled: full,
          onclick: () => saveList([...rowItems(t), { name: "New thing", description: "" }]) }, icon("plus"), "Add another"),
          full ? h("span", { class: "muted small", text: "The list is full: up to 6 things. Remove one to add another." }) : null));
        if (combine && !combine.available) kids.push(missingNotice(combine));
        else kids.push(thingModelsPanel(t));
      } else {
        // Choosing: the summary links to each group.
        const done = t.items.filter((x) => x.approved_id).length;
        kids.push(h("nav", { class: "thing-summary", "aria-label": "Things in the video" }, t.items.map((x) =>
          h("a", { class: "thing-sum", href: `#thing-${x.id}`, onclick: (e) => { e.preventDefault(); const g = document.getElementById(`thing-${x.id}`); if (g) g.scrollIntoView({ behavior: "smooth", block: "start" }); } },
            h("span", { class: "thing-icon" }, icon(THING_ICON[x.kind] || "image")),
            h("span", null, h("strong", { text: x.name }), h("span", { class: `thing-state${x.approved_id ? " ok" : ""}`, text: groupState(t, x) })),
            icon("down", "i chev")))));
        kids.push(h("div", { class: "thing-sumline" }, h("span", null, h("strong", { text: `${done} of ${t.items.length} chosen` }), h("span", { class: "muted small", text: " Your own photos are approved straight away." }))));
        t.items.forEach((x) => {
          const pics = (t.images || []).filter((c) => c.thing_id === x.id && c.status !== "cancelled" && !hidden.has(c.id) && c.approval !== "rejected");
          const stale = x.stale ? h("div", { class: "notice", "data-tone": "warn" }, icon("alert"), h("div", null,
            h("p", { text: "You changed the words after approving this picture, so it may no longer match." }),
            h("div", { class: "actions" }, h("button", { type: "button", class: "btn", onclick: () => tpost(`/api/projects/${pid}/things/pictures`, { thing_id: x.id }) }, icon("retry"), "Make new pictures")))) : null;
          const canMore = !pics.some((c) => ACTIVE.has(c.status)) && !x.approved_id;
          if (!canMore) moreOpen.delete(x.id);
          const again = !canMore ? null : moreOpen.has(x.id) ? morePanel(p, t, x)
            : h("button", { type: "button", class: "link-btn", "aria-expanded": "false",
              onclick: () => { moreOpen.set(x.id, new Set((thingInfo && thingInfo.model_ids) || [])); update(); } }, icon("retry"), "Make more");
          kids.push(h("section", { class: "thing-group", id: `thing-${x.id}`, "aria-labelledby": `thing-h-${x.id}` },
            h("div", { class: "thing-group-head" }, h("div", null, h("h2", { id: `thing-h-${x.id}`, text: x.name }), h("p", { class: "muted small", text: x.description })),
              h("span", { class: `thing-state${x.approved_id ? " ok" : ""}`, text: groupState(t, x) })),
            stale, h("div", { class: "thing-cards" }, pics.map((c) => thingCard(p, t, x, c)), uploadTile(x)), again));
        });
      }
      return h("section", { class: "things-panel", "aria-label": "What the video needs" }, kids);
    }
    function missingNotice(combine) {
      const m = combine.models && combine.models[0];
      return h("div", { class: "notice", "data-tone": "warn" }, icon("alert"), h("div", null,
        h("strong", { text: "The model that combines your pictures isn’t installed" }), h("p", { text: combine.message }),
        m && m.command ? commandBlock(m.command) : null,
        h("div", { class: "actions" },
          m && m.url ? h("a", { class: "btn", href: m.url, target: "_blank", rel: "noopener", text: "View download" }) : null,
          h("button", { type: "button", class: "btn", text: "Check again", onclick: () => { forgetPlans(); update(); } }),
          h("button", { type: "button", class: "btn btn-primary", text: "Carry on with one picture of the whole scene", onclick: () => tpost(`/api/projects/${pid}/things/whole-scene`) })),
        h("p", { class: "muted small", text: "We’ll use your words alone. The picture may look different." })));
    }
    // After "Make scenes": the approved pictures, each a link back to its group, and what the review said.
    function scenesSummary(p, t) {
      const back = (x) => tpost(`/api/projects/${pid}/things/back`, { thing_id: x.id });
      return h("section", { class: "things-panel", "aria-label": "Your approved pictures" },
        h("div", { class: "thing-chosen" }, t.items.map((x) => {
          const c = (t.images || []).find((y) => y.id === x.approved_id);
          return h("button", { type: "button", class: "thing-chip", title: `Go back to ${x.name}`, onclick: () => back(x) },
            c && c.file_url ? h("img", { src: c.file_url, alt: "" }) : h("span", { class: "thing-icon" }, icon(THING_ICON[x.kind] || "image")),
            h("span", null, h("strong", { text: x.name }), h("span", { class: "muted small", text: "Change" })));
        })));
    }
    // The server's count and time (GET /things/pictures) for the models chosen for pictures of things, per
    // question asked. A failed answer is kept with its reason and asked again after 2 s, 4 s, 8 s… (never on
    // every update), so the footer says what went wrong and "Make pictures" stays usable.
    const plans = new Map();   // key -> {data, error, failures, timer, inflight}
    function planFor(key, query) {
      let e = plans.get(key);
      if (!e) {
        if (plans.size > 40) { for (const old of plans.values()) clearTimeout(old.timer); plans.clear(); }
        e = { data: null, error: null, failures: 0, timer: null, inflight: false };
        plans.set(key, e);
      }
      if (e.data || e.inflight || e.timer) return e;
      e.inflight = true;
      const q = new URLSearchParams(query).toString();
      api("GET", `/api/projects/${pid}/things/pictures` + (q ? `?${q}` : ""))
        .then((out) => { e.data = out; e.error = null; e.failures = 0; })
        .catch((err) => {
          e.failures += 1;
          e.error = (err && err.message) || "The studio didn’t answer.";
          e.timer = setTimeout(() => { e.timer = null; if (plans.get(key) === e && view && view.update) view.update(); }, Logic.retryDelay(e.failures));
        })
        .finally(() => { e.inflight = false; if (plans.get(key) === e && view && view.update) view.update(); });
      return e;
    }
    const forgetPlans = () => { for (const e of plans.values()) clearTimeout(e.timer); plans.clear(); };
    // The models for pictures of things: shown openly on the list. Until the person ticks something, the
    // server's choice (the one remembered for this video, else two quick ones) is what is shown and used.
    let thingTicked = null, thingTouched = false, thingInfo = null;
    const tickedModels = () => (thingTouched && thingTicked ? [...thingTicked] : []);
    function thingPlanKey(t, models, thingId) {
      return `${t.items.map((x) => x.id + (x.approved_id || "")).join(",")}|${t.status}|${models.join(",")}|${thingId || ""}|${(t.models || []).join(",")}`;
    }
    function refreshThingInfo(p) {
      const t = p.things;
      if (!t || !["planned", "pictures"].includes(t.status)) return null;
      const models = tickedModels();
      const e = planFor(thingPlanKey(t, models), models.length ? { models: models.join(",") } : {});
      if (e.data) {
        thingInfo = e.data;
        if (!thingTouched) thingTicked = new Set(e.data.model_ids || []);
      }
      return e;
    }
    // The one "Make pictures" of the plan: every model chosen, with the count and time before it starts.
    function thingFooter(p) {
      const t = p.things;
      const todo = t.items.filter((x) => !x.approved_id).length;
      const models = tickedModels();
      const e = refreshThingInfo(p) || {};
      const f = Logic.thingEstimate(e.data || (e.error ? { error: e.error } : null), todo, thingTouched ? models.length : null);
      const n = f.n, secs = f.seconds;
      const combine = thingInfo && thingInfo.combine;
      const note = "Upload a photo and we’ll use it instead.";
      if (f.waiting) return { text: "Working out the time…", note, disabled: true, models, allPhotos: false };
      if (f.error) {
        return { text: `Couldn’t work out the time (${f.error}). Trying again…`, note, disabled: !!p.busy || (combine && !combine.available),
          models: models.length ? models : null, allPhotos: false };
      }
      return { text: n ? `${plural(n, "picture")} · about ${Logic.mins(secs)} on this Mac` : todo ? "Tick at least one image model." : "Every thing has your photo.",
        note, disabled: (!n && todo > 0) || (combine && !combine.available) || !!p.busy,
        models: models.length ? models : null, allPhotos: !todo };
    }
    // One model row of the choice for pictures of things (quick and stronger ones, each with its time).
    function thingModelRow(r, set, onChange, scope) {
      const box = h("input", { type: "checkbox", checked: set.has(r.id), "aria-label": r.name, "data-focus-key": `${scope}:${r.id}` });
      box.onchange = () => { if (box.checked) set.add(r.id); else set.delete(r.id); onChange(); };
      return h("label", { class: "model-row" }, box,
        h("span", { class: "model-text" }, h("span", { class: "model-name" }, r.name, r.heavy ? h("span", { class: "muted small", text: " · Stronger, slower" }) : null),
          h("span", { class: "muted small", text: r.tagline })),
        h("span", { class: "eta model-eta", text: Logic.perImageText(r) }));
    }
    // The choice, open on the list: which models make the pictures, the count and the time before anything starts.
    function thingModelsPanel(t) {
      const rows = (thingInfo && thingInfo.choices) || [];
      if (!thingInfo || !thingTicked) return h("section", { class: "thing-models" }, h("h2", { text: "Image models for these pictures" }), h("p", { class: "muted", text: "Loading your image models…" }));
      const e = plans.get(thingPlanKey(t, tickedModels())) || {};
      const line = e.data ? Logic.thingModelsLine(e.data) : e.error ? `Couldn’t work out the time (${e.error}). Trying again…` : "Working out the time…";
      const changed = () => { thingTouched = true; update(); };
      const quick = rows.filter((r) => !r.heavy), heavy = rows.filter((r) => r.heavy);
      return h("section", { class: "thing-models", "aria-labelledby": "thing-models-h" },
        h("h2", { id: "thing-models-h", text: "Image models for these pictures" }),
        h("p", { class: "muted small", text: "Each ticked model makes one picture of each thing." }),
        quick.length ? h("div", { class: "model-list" }, quick.map((r) => thingModelRow(r, thingTicked, changed, "list"))) : null,
        heavy.length ? h("h3", { class: "model-group", text: "Stronger models" }) : null,
        heavy.length ? h("div", { class: "model-list" }, heavy.map((r) => thingModelRow(r, thingTicked, changed, "list"))) : null,
        h("p", { class: "thing-models-line", role: "status", text: thingTicked.size ? line : "Tick at least one image model." }));
    }
    // "Make more" on a thing: the same choice for that thing (stronger models too), its count and time; the
    // choice is remembered for this video.
    const moreOpen = new Map();   // thing id -> Set of ticked model ids
    function morePanel(p, t, x) {
      const set = moreOpen.get(x.id);
      const rows = (thingInfo && thingInfo.choices) || [];
      const models = [...set];
      const e = models.length ? planFor(thingPlanKey(t, models, x.id), { models: models.join(","), thing_id: x.id }) : {};
      const n = e.data ? e.data.picture_count : 0;
      const line = !models.length ? "Tick at least one image model." : e.data ? Logic.thingModelsLine(e.data)
        : e.error ? `Couldn’t work out the time (${e.error}). Trying again…` : "Working out the time…";
      const changed = () => update();
      const send = () => {
        moreOpen.delete(x.id);
        tpost(`/api/projects/${pid}/things/pictures`, { thing_id: x.id, models });
      };
      return h("div", { class: "thing-more", role: "group", "aria-label": `More pictures of ${x.name}` },
        h("strong", { text: `More pictures of ${x.name}` }),
        h("div", { class: "model-list" }, rows.map((r) => thingModelRow(r, set, changed, `more-${x.id}`))),
        h("p", { class: "thing-models-line", role: "status", text: line }),
        h("div", { class: "actions" },
          h("button", { type: "button", class: "btn btn-primary", disabled: !models.length || !!p.busy, onclick: send },
            n ? `Make ${plural(n, "picture")}` : "Make pictures"),
          h("button", { type: "button", class: "btn btn-quiet", text: "Cancel", onclick: () => { moreOpen.delete(x.id); update(); } })));
    }
    // The model chooser (before the first images) and the offers after a round, from the server.
    let choices = null, choicesKey = null, ticked = null, starting = false;
    let imgPlan = null, imgPlanKey = null, offerComment = "";
    function refreshChoices(p) {
      const key = `${p.id}|${p.brief.description}`;
      if (key === choicesKey) return;
      choicesKey = key;
      api("GET", `/api/projects/${pid}/images/choices`)
        .then((out) => { if (choicesKey === key) { choices = out; if (!ticked) ticked = new Set(out.ticked); update(); } })
        .catch(() => { if (choicesKey === key) { choices = null; update(); } });
    }
    function refreshImagePlan(p) {
      const shot = Logic.heroShot(p);
      if (!shot || !shot.images.length) { imgPlan = null; imgPlanKey = null; return; }
      const key = [shot.images.map((c) => `${c.id}:${c.status}:${c.approval || ""}:${c.favorite ? 1 : 0}`).join(","),
        (shot.image_review || {}).at || "", p.busy ? p.busy.action : "", (state.queue.items || []).length].join("|");
      if (key === imgPlanKey) return;
      imgPlanKey = key;
      api("GET", `/api/projects/${pid}/images/plan`)
        .then((out) => { if (imgPlanKey === key) { imgPlan = out; update(); } })
        .catch(() => { if (imgPlanKey === key) { imgPlan = null; update(); } });
    }
    const copyBtn = (text) => h("button", { type: "button", class: "btn btn-quiet", onclick: async () => {
      try { await navigator.clipboard.writeText(text); toast("Command copied."); } catch (_) { toast("Select the command and copy it."); }
    } }, "Copy command");
    const commandBlock = (cmd) => h("div", { class: "cmd-row" }, h("code", { class: "cmd", text: cmd }), copyBtn(cmd));

    function chooserRow(r) {
      const box = h("input", { type: "checkbox", checked: ticked.has(r.id), "aria-label": r.name });
      box.onchange = () => { if (box.checked) ticked.add(r.id); else ticked.delete(r.id); update(); };
      return h("label", { class: "model-row" }, box,
        h("span", { class: "model-text" }, h("span", { class: "model-name", text: r.name }),
          h("span", { class: "muted small", text: r.tagline })),
        h("span", { class: "eta model-eta", text: Logic.perImageText(r) }));
    }
    function chooserPanel() {
      if (!choices) return h("p", { class: "muted", text: "Loading your image models…" });
      const kids = [h("h2", { text: "Choose your image models" }),
        h("p", { class: "muted small", text: "We’ll remember your choice for your next video." })];
      if (choices.quick.length) {
        kids.push(h("h3", { class: "model-group", text: "Quick models" }), h("div", { class: "model-list" }, choices.quick.map(chooserRow)));
        if (choices.unticked_note) kids.push(h("p", { class: "muted small", text: choices.unticked_note }));
      }
      if (choices.heavy.length) {
        kids.push(h("h3", { class: "model-group" }, "Stronger models", h("span", { class: "muted small", text: ` · Over ${Logic.mins(choices.heavy_image_seconds)} per image` })),
          h("div", { class: "model-list" }, choices.heavy.map(chooserRow)));
        if (choices.quick.length) kids.push(h("p", { class: "muted small", text: "If you tick a quick model, we’ll save the stronger ones for later. Otherwise, we’ll use them straight away." }));
      }
      if (choices.not_installed.length) {
        kids.push(h("details", { class: "model-missing" }, h("summary", { text: `Not installed (${choices.not_installed.length})` }),
          choices.not_installed.map((r) => h("div", { class: "model-row static" },
            h("span", { class: "model-text" }, h("span", { class: "model-name" }, r.name, h("span", { class: "muted small", text: ` · ${r.download_gb} GB download` })),
              h("span", { class: "muted small", text: r.tagline }),
              h("span", { class: "muted small", text: "To add this model, run this command in Terminal. Video Studio won’t download it for you." + (r.why ? ` It ${r.why}.` : "") }),
              commandBlock(r.command))))));
      }
      return h("section", { class: "chooser", "aria-label": "Choose your image models" }, kids);
    }
    async function makeImages() {
      const p = state.project, shot = Logic.heroShot(p);
      if (!shot || !ticked || !ticked.size || starting) return;
      starting = true; make.disabled = true;
      try { state.project = await api("POST", `/api/projects/${pid}/shots/${shot.id}/images`, { models: [...ticked], remember: true }); }
      catch (e) { toastError(e); }
      finally { starting = false; update(); }
    }
    make.onclick = makeImages;
    async function sendOffer(kind) {
      try {
        const path = kind === "fixes" ? `/api/projects/${pid}/images/fixes` : `/api/projects/${pid}/images/stronger`;
        state.project = await api("POST", path, { comment: offerComment });
        offerComment = ""; imgPlanKey = null; update();
      } catch (e) { toastError(e); }
    }
    function offerNotice(o) {
      const st = o.stronger || {};
      const name = st.model ? st.model.name : "";
      if (o.kind === "busy") {
        return h("div", { class: "notice", "data-tone": "info", role: "status" }, icon("image"), h("div", null, h("strong", { text: "Stronger images are on their way" }),
          h("p", { text: `${name} is making ${plural(st.image_count || 1, "image")}. About ${Logic.mins(st.left_seconds || st.estimate_seconds)} left. Your earlier images are still here.` })));
      }
      const addBits = (a) => a ? [h("p", { text: `${a.name} is a ${a.download_gb} GB download. To add it, run this command in Terminal.` }), commandBlock(a.command)] : [];
      if (o.kind === "add") {
        return h("div", { class: "notice", "data-tone": "info" }, icon("image"), h("div", null, h("strong", { text: "A stronger model is available to install" }), addBits(st.add)));
      }
      if (o.kind === "stronger") {
        return h("div", { class: "notice", "data-tone": "info" }, icon("image"), h("div", null, h("strong", { text: "No images approved yet" }),
          h("p", { text: `Try ${name}. ${Logic.strongerLine(st)}. We’ll keep your earlier images.` }),
          h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-primary", text: "Try the stronger model", onclick: () => sendOffer("stronger") }))));
      }
      const input = h("input", { class: "input", type: "text", id: "fix-comment", maxlength: 500, value: offerComment, placeholder: "e.g. The cup should be in her left hand" });
      input.oninput = () => { offerComment = input.value; };
      const f = o.fixes;
      const kids = [h("strong", { text: "These images could be better" })];
      if (o.flaw) kids.push(h("p", { text: o.flaw }));
      kids.push(h("p", { class: "muted", text: `We can try the same models again with clearer instructions. About ${Logic.mins(f.estimate_seconds)}.` }),
        h("label", { class: "label", for: "fix-comment", text: "What’s wrong? (optional)" }), input,
        h("div", { class: "actions" }, h("button", { type: "button", class: "btn btn-primary", text: "Try again with these fixes", onclick: () => sendOffer("fixes") })));
      if (st.state === "offer") {
        kids.push(h("p", { class: "muted", text: `Or try ${name}. ${Logic.strongerLine(st)}. We’ll keep your earlier images.` }),
          h("div", { class: "actions" }, h("button", { type: "button", class: "btn", text: "Try the stronger model", onclick: () => sendOffer("stronger") })));
      } else if (st.state === "add") kids.push(...addBits(st.add));
      return h("div", { class: "notice", "data-tone": "warn" }, icon("alert"), h("div", { class: "offer-body" }, kids));
    }

    const handlers = {
      approve: async (c, on) => {
        try { state.project = await api("POST", `/api/projects/${pid}/candidates/${c.id}/approve`, { approved: on }); update(); }
        catch (e) { toastError(e); }
      },
      reject: (c) => {
        const p = state.project;
        const warning = c.status === "done" && Logic.rejectImageWarning(Logic.heroShot(p), c);
        if (warning && !window.confirm(warning)) return;
        rejectCandidate(p, c, "Image");
      },
      cancel: (c) => cancelCandidate(state.project, c),
      retry: (c) => retryCandidate(state.project, c),
    };

    feedbackBtn.onclick = () => {
      const p = state.project;
      const text = feedback.value.trim();
      if (!p) return;
      if (!text) { feedback.focus(); feedbackHint.textContent = "Describe what to change in everyday words, for example “warmer light, less clutter”."; return; }
      const shot = Logic.heroShot(p);
      const done = shot.images.filter((c) => c.status === "done" && c.model_id !== "upload" && shown(c));
      const approved = done.filter((c) => c.favorite);
      const targets = (approved.length ? approved : done).slice(0, 6);
      if (!targets.length) { feedbackHint.textContent = "Wait for at least one image to finish first."; return; }
      feedback.value = "";
      (async () => {
        let sent = 0;
        for (const c of targets) {
          try { state.project = await api("POST", `/api/projects/${pid}/candidates/${c.id}/changes`, { text }); sent++; }
          catch (e) { toastError(e); }
        }
        if (sent) toast(`Asked for ${plural(sent, "new variation")}: “${text}”.`);
        update();
      })();
    };
    feedback.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); feedbackBtn.click(); } });

    next.onclick = async () => {
      const p = state.project;
      if (!p) return;
      const shot = Logic.heroShot(p);
      const approved = shot.images.filter((c) => c.favorite && c.status === "done" && shown(c));
      if (!approved.length) return;
      // The server makes clips for the approved images that have none yet (an image whose clips all
      // failed or were cancelled gets new ones) and keeps the round going with this page closed.
      const need = Logic.imagesNeedingClips(shot, approved, pendingOf(p, "clips").map((x) => ({ t: "clips", image: x.image_id })));
      next.disabled = true;
      try {
        if (need.length) state.project = await api("POST", `/api/projects/${pid}/clips`, { image_ids: need.map((c) => c.id) });
        go(`/v/${pid}/clips`);
      } catch (e) { toastError(e); next.disabled = false; }
    };

    // The clips "Make example clips" would start and how long they take, from the server.
    let plan = null, planKey = null;
    function refreshPlan(p, approvedIds) {
      const shot = Logic.heroShot(p);
      if (!shot) { plan = null; planKey = null; return; }
      const key = [approvedIds.join(","), shot.videos.length, (p.pending || []).length, (state.queue.items || []).length].join("|");
      if (key === planKey) return;
      planKey = key;
      if (!approvedIds.length) { plan = null; return; }
      api("GET", `/api/projects/${pid}/clips/plan`)
        .then((out) => { if (planKey === key) { plan = out; update(); } })
        .catch(() => { if (planKey === key) { plan = null; update(); } });
    }

    function update() {
      head.update();
      kindPick.update();
      const p = state.project;
      if (!p) {
        if (state.projectError) { sub.textContent = state.projectError; grid.replaceChildren(); }
        else sub.textContent = "Loading…";
        next.disabled = true;
        return;
      }
      if (p.name) document.title = `${p.name} · Images · Video Studio`;
      refreshThingInfo(p);
      // Rows and fields are reused, so typing survives; moving them would drop the focus, so it is put back.
      const ae = document.activeElement;
      const keep = ae && thingsBox.contains(ae) && ae.tagName === "INPUT" ? { el: ae, a: ae.selectionStart, b: ae.selectionEnd } : null;
      const focusKey = ae && thingsBox.contains(ae) ? ae.getAttribute("data-focus-key") : null;   // a model checkbox
      const tp = thingPanel(p);
      thingsBox.replaceChildren(...(tp ? [tp] : []));
      if (focusKey) {
        const again = [...thingsBox.querySelectorAll("[data-focus-key]")].find((n) => n.getAttribute("data-focus-key") === focusKey);
        if (again) again.focus({ preventScroll: true });
      }
      if (keep && keep.el.isConnected && document.activeElement !== keep.el) {
        keep.el.focus({ preventScroll: true });
        try { keep.el.setSelectionRange(keep.a, keep.b); } catch (_) { /* not a text field */ }
      }
      if (thingsActive(p)) {
        // Page two's list and groups: the chooser belongs to the things' pictures, and the bar has one action.
        refreshChoices(p);
        const off = comfyNotice(p);
        status.replaceChildren(...(off ? [off] : []));
        grid.hidden = true; emptyBox.replaceChildren(); offerBox.replaceChildren(); ask.hidden = true;
        make.hidden = true; next.hidden = true;
        const t = p.things;
        thingBtn.hidden = !["planned", "pictures"].includes(t.status);
        sub.textContent = t.status === "planned" ? "Check what’s in the video before you make any pictures."
          : t.status === "pictures" ? "Approve one picture for each, or upload your own." : "";
        const combine = thingInfo && thingInfo.combine;
        const sumUp = Logic.thingsSummary(t);
        const allChosen = !!sumUp.ready;
        if (!sumUp.make) {   // reading the idea, or reading failed: no action in the bar
          setKids(summary, sumUp.text, h("small", { class: "eta", text: sumUp.note }));
          thingBtn.hidden = true;
        } else if (sumUp.make === "pictures") {
          const f = thingFooter(p);
          setKids(summary, h("span", null, icon("clock"), " ", f.text), h("small", { class: "eta", text: f.note }));
          thingBtn.replaceChildren("Make pictures", icon("arrow"));
          thingBtn.disabled = f.disabled || starting;
          thingBtn.onclick = () => { starting = true; tpost(`/api/projects/${pid}/things/pictures`, f.models ? { models: f.models } : {}).finally(() => { starting = false; update(); }); };
        } else {
          setKids(summary, sumUp.text, h("small", { class: "eta", text: sumUp.note }));
          thingBtn.replaceChildren("Make scenes", icon("arrow"));
          thingBtn.disabled = !allChosen || (combine && !combine.available) || !!p.busy || starting;
          thingBtn.onclick = () => { starting = true; tpost(`/api/projects/${pid}/things/scenes`).finally(() => { starting = false; update(); }); };
        }
        return;
      }
      grid.hidden = false; thingBtn.hidden = true;
      // New or half-started project: finish setting it up (by itself only if nothing failed yet).
      const shot = Logic.heroShot(p);
      const bootFail = BootFail.get(pid);
      const setup = Logic.setupAction(p, { failure: bootFail });
      if (setup === "start") Runner.bootstrap(p);
      const retrySetup = () => Runner.bootstrap(state.project, { force: true });

      const q = queueFor(pid);
      const images = shot ? shot.images.filter((c) => c.status !== "cancelled" && shown(c)) : [];
      const active = images.filter((c) => ACTIVE.has(c.status));
      const doneImgs = images.filter((c) => c.status === "done");
      const approved = doneImgs.filter((c) => c.favorite);
      const directorWorking = p.busy && ["image_prompts", "refine", "concepts"].includes(p.busy.action);
      const imageIds = new Set(shot ? shot.images.map((c) => c.id) : []);
      const pendingFeedback = pendingOf(p, "changes").filter((x) => imageIds.has(x.candidate_id)).length + Steps.count(pid, "feedback");
      const ar = arCss(p.brief.aspect_ratio);

      // Status line
      const parts = [];
      if (directorWorking) parts.push(h("span", { class: "status-line" }, h("span", { class: "spinner", "aria-hidden": "true" }), `${p.busy.message}…`));
      else if ((setup === "start" || setup === "wait") && !isErrorFresh(p)) parts.push(h("span", { class: "status-line" }, h("span", { class: "spinner", "aria-hidden": "true" }), "Getting your images started…"));
      if (active.length) {
        const waitBehind = q.ahead ? ` Waiting behind ${plural(q.ahead, "job")} from other videos.` : "";
        parts.push(h("span", { class: "status-line" }, `Your Mac makes one image at a time. ${timeLeft(q.lastFinish || active.reduce((s, c) => s + modelEta(c.model_id), 0))}.${waitBehind}`));
      }
      if (pendingFeedback) parts.push(h("span", { class: "status-line muted" }, `${plural(pendingFeedback, "change")} waiting for the director.`));
      const look = Logic.lookSummary(p);
      if (look) parts.push(h("span", { class: "status-line muted" }, `The look: ${look}.`));
      sub.textContent = doneImgs.length ? "Approve one or more to try in motion." : "Images appear here as each model finishes.";
      const statusKids = [];
      const comfyOffNotice = comfyNotice(p);
      if (comfyOffNotice) statusKids.push(comfyOffNotice);
      const errorShown = isErrorFresh(p);
      if (errorShown) {
        const retry = Logic.errorRetry(p, setup);
        statusKids.push(errorNotice(p.last_error.message,
          !retry ? null
            : retry === "setup" ? () => { dismissError(p); retrySetup(); }
            : async () => { dismissError(p); try { state.project = await api("POST", `/api/projects/${pid}/shots/${shot.id}/images`, {}); update(); } catch (e) { toastError(e); } },
          () => dismissError(p), p.last_error.reason, p.last_error.provider));
      }
      const failShown = setup === "blocked" && bootFail && !bootFail.dismissed && !errorShown;
      if (failShown) statusKids.push(errorNotice(bootFail.message, retrySetup, () => BootFail.dismiss(pid)));
      if (parts.length) statusKids.push(h("p", { class: "muted", style: { display: "grid", gap: "4px", marginBottom: "20px" } }, parts));
      status.replaceChildren(...statusKids);

      // Placeholders while the director writes prompts.
      const items = images.map((c) => ({ key: c.id, c, q: q.mine.get(c.id) }));
      if (directorWorking && p.busy.action === "image_prompts" && !images.length) {
        const ids = (p.options && p.options.image_models) || (state.models && state.models.selected && state.models.selected.image) || [];
        ids.forEach((id) => items.push({ key: `ph-${id}`, placeholder: true, model: id }));
      }
      syncCards(grid, items, cards, (it) => it.placeholder ? placeholderCard(ar) : wrapCard(candidateCard("image", handlers), ar));

      // Empty state: every image rejected.
      const nothing = shot && !images.length && !directorWorking && Object.keys(shot.image_prompts || {}).length && !active.length;
      emptyBox.replaceChildren();
      if (setup === "choose") {
        // Concepts exist but none is chosen: ask, don't guess.
        emptyBox.appendChild(h("div", { class: "center-state" }, icon("image"), h("h2", { text: "Choose a concept first" }),
          h("p", { class: "muted", text: "This video has more than one idea. Pick the one to make images for." }),
          p.concepts.map((c) => h("button", { type: "button", class: "btn", disabled: !!p.busy || Runner.bootstrapping.has(pid),
            onclick: () => Runner.bootstrap(state.project, { force: true, conceptId: c.id }) },
            c.title || "Untitled concept"))));
      } else if (setup === "blocked" && !errorShown && !failShown) {
        // The start failed and its message was dismissed: wait for the person to ask again.
        emptyBox.appendChild(h("div", { class: "center-state" }, icon("image"), h("h2", { text: "Your images haven't started" }),
          h("p", { class: "muted", text: "Starting the image round didn't work last time." }),
          h("button", { type: "button", class: "btn btn-selected", onclick: retrySetup }, icon("retry"), "Try again")));
      } else if (nothing) {
        emptyBox.appendChild(h("div", { class: "center-state" }, icon("image"), h("h2", { text: "No images left to choose from" }),
          h("p", { class: "muted", text: "Make a fresh round with the same prompts and new seeds, or describe a change." }),
          h("button", { type: "button", class: "btn btn-selected", onclick: async () => {
            try { state.project = await api("POST", `/api/projects/${pid}/shots/${shot.id}/images`, { reuse_prompts: true }); update(); } catch (e) { toastError(e); }
          } }, icon("retry"), "Make new images")));
      }

      // The chooser before the first images; after a round, at most one offer notice.
      const choosing = setup === "models";
      if (choosing) {
        refreshChoices(p);
        emptyBox.replaceChildren(chooserPanel());
      }
      refreshImagePlan(p);
      const o = !choosing && imgPlan ? Logic.imageOffer(imgPlan) : null;
      const focused = document.activeElement && document.activeElement.id === "fix-comment";
      if (!focused) offerBox.replaceChildren(...(o ? [offerNotice(o)] : []));
      make.hidden = !choosing; next.hidden = choosing;
      if (choosing) {
        const cp = choices && ticked ? Logic.chooserPlan(choices, [...ticked]) : null;
        make.disabled = !cp || !cp.image_count || starting || !!p.busy;
        setKids(summary, cp && cp.image_count ? `${plural(cp.image_count, "image")} · About ${Logic.mins(cp.estimate_seconds)}` : "Tick at least one model to make images.",
          cp && cp.later ? h("small", { class: "eta", text: `${plural(cp.later, "stronger model")} saved for later.` })
            : cp && cp.heavy_only ? h("small", { class: "eta", text: "Only stronger models are ticked, so these take a while." }) : null);
        ask.hidden = true;
        return;
      }

      ask.hidden = !doneImgs.length;
      feedbackHint.textContent = approved.length ? `Changes apply to the ${plural(approved.length, "approved image")}.` : "Changes apply to every finished image. Approve some first to narrow it down.";

      // Footer: how many clips "Make example clips" starts and how long they take (one at a time).
      refreshPlan(p, approved.map((c) => c.id));
      const planText = plan && plan.clip_count
        ? `${plural(plan.clip_count, "example clip")} · about ${fmtDuration(plan.finishes_in_seconds)} on this Mac, one at a time` : "";
      setKids(summary, approved.length ? `${plural(approved.length, "image")} approved` : doneImgs.length ? "Approve at least one image" : "Waiting for images",
        approved.length && planText ? h("small", { class: "eta", text: planText }) : null);
      next.disabled = !approved.length;
    }

    function wrapCard(card, ar) {
      return {
        el: card.el,
        update: (it) => {
          card.el.style.setProperty("--ar", ar);
          const c = it.c;
          card.update(c, it.q, { title: modelName(c.model_id), by: c.upscale_of ? "2× upscale" : (c.parent_id ? "Variation" : ""), note: [c.review && c.review.strengths ? `Director: ${c.review.strengths}` : "",
            ...Logic.sceneCheckLines(c.review), c.model_note || ""].filter(Boolean).join("\n") });
        },
      };
    }

    return { el, update, title: "Images" };
  }

  function placeholderCard(ar) {
    const name = h("span", { class: "title" });
    const el = h("article", { class: "cand", "aria-busy": "true" },
      h("div", { class: "media skeleton", style: { "--ar": ar } }, h("div", { class: "overlay", style: { background: "transparent" } }, h("span", { class: "small-t muted", text: "Writing a prompt…" }))),
      h("div", { class: "meta" }, name));
    return { el, update: (it) => { el.style.setProperty("--ar", ar); name.textContent = modelName(it.model); } };
  }

  // ---------------------------------------------------------------------------------------------
  // Step 2: example clips
  // ---------------------------------------------------------------------------------------------
  function clipsView(pid) {
    const head = projectHeader(pid, "clips");
    const h1 = h("h1", { text: "Compare example clips" });
    const sub = h("p", { class: "sub" });
    const pauseAll = h("button", { type: "button", class: "btn" }, icon("pause"), "Pause all");
    const status = h("div", { role: "status", "aria-live": "polite" });
    const grid = h("div", { class: "cand-grid clip-grid" });
    const cards = new Map();
    const notifyInput = h("input", { type: "checkbox", id: "notify", role: "switch" });
    const notifyHint = h("span", { class: "muted small" });
    const notifyRow = h("div", { class: "toggle-row" }, icon("bell"),
      h("label", { class: "switch" }, notifyInput, h("span")),
      h("label", { for: "notify" }, h("strong", { style: { display: "block" }, text: "Notify me when the clips are ready" }),
        h("span", { class: "muted", text: "Keep your Mac awake. You can work on other videos." }), " ", notifyHint));
    const summary = h("div", { class: "summary" });
    const cancelBtn = h("button", { type: "button", class: "btn btn-quiet", text: "Cancel clips" });
    const nextBtn = h("a", { class: "btn btn-primary", href: "/", "data-link": true }, "Back to my videos", icon("arrow"));
    const bar = h("div", { class: "action-bar split" }, summary, cancelBtn, nextBtn);
    const emptyBox = h("div");
    const kindPick = typePicker(pid, "clips");
    const el = h("div", null, head.el,
      h("div", { class: "screen-head" }, h("div", null, h1, sub), h("div", { class: "head-side" }, kindPick.el, pauseAll)),
      status, emptyBox, grid, notifyRow, bar);

    notifyInput.checked = !!store.get("vs.notify", false) && "Notification" in window && Notification.permission === "granted";
    notifyInput.addEventListener("change", async () => {
      if (!("Notification" in window)) { notifyInput.checked = false; notifyHint.textContent = "This browser can't show notifications."; return; }
      if (notifyInput.checked && Notification.permission !== "granted") {
        const perm = await Notification.requestPermission().catch(() => "denied");
        if (perm !== "granted") { notifyInput.checked = false; notifyHint.textContent = "Notifications are blocked for this page in the browser settings."; }
      }
      store.set("vs.notify", notifyInput.checked);
      if (state.project) Notifier.check(state.project); // start (or stop) watching this video's clips
    });

    let paused = false;
    pauseAll.onclick = () => {
      paused = !paused;
      for (const card of cards.values()) {
        const v = card.media;
        if (!v) continue;
        if (paused) v.pause(); else { v.currentTime = 0; v.play().catch(() => {}); }
      }
      if (!paused) syncStart();
      pauseAll.replaceChildren(icon(paused ? "play" : "pause"), paused ? "Play all" : "Pause all");
    };
    // Keep loops in step so the movement can be compared side by side.
    function syncStart() { for (const card of cards.values()) { const v = card.media; if (v) v.currentTime = 0; } }

    const handlers = {
      approve: async (c, on) => {
        // The server also keeps the shot's picked clip in step with the approved clips.
        try {
          state.project = await api("POST", `/api/projects/${pid}/candidates/${c.id}/approve`, { approved: on });
          update();
        } catch (e) { toastError(e); }
      },
      reject: (c) => rejectCandidate(state.project, c, "Clip"),
      cancel: (c) => cancelCandidate(state.project, c),
      retry: (c) => retryCandidate(state.project, c),
      ask: async (c, text) => {
        try {
          state.project = await api("POST", `/api/projects/${pid}/candidates/${c.id}/changes`, { text });
          toast(`Asked for a new take: “${text}”.`);
          update();
        } catch (e) { toastError(e); }
      },
      // A clip that barely moves: the director rewrites its motion and a new take is made.
      more: async (c) => {
        try {
          state.project = await api("POST", `/api/projects/${pid}/candidates/${c.id}/changes`, { more_movement: true });
          toast("Asked for a new take with more movement.");
          update();
        } catch (e) { toastError(e); }
      },
      // A preview from the stronger model: the same take (seed, prompt) with both stages. Slow, so the
      // time is shown first.
      full: async (c) => {
        const m = stronger();
        const full = m && m.qualities && m.qualities.full;
        const time = full ? `about ${fmtDuration(full.eta_seconds)}${full.timed ? "" : " (not timed on this Mac yet)"}` : "a long time";
        if (!window.confirm(`Make this take at full quality with ${modelName(c.model_id)}? It takes ${time} on this Mac, one job at a time.`)) return;
        try {
          state.project = await api("POST", `/api/projects/${pid}/candidates/${c.id}/regenerate`, { quality: "full", seed: "same" });
          toast("Full quality is on its way. It never starts other heavy work by itself.");
          update();
        } catch (e) { toastError(e); }
      },
    };

    // "Try the stronger model" (a heavy model such as LTX 2.5): offered after the quick clips, with its time
    // before it starts. The plan comes from the server (clips/plan with that model).
    const stronger = () => state.models && state.models.install && state.models.install.stronger_video_model;
    let strongPlan = null, strongKey = null, strongQuality = null;
    function refreshStrongPlan(p, m) {
      const shot = Logic.heroShot(p);
      const approved = shot.images.filter((c) => c.favorite && c.status === "done" && shown(c)).map((c) => c.id);
      const quality = strongQuality || m.example_quality || "preview";
      const key = [m.id, quality, approved.join(","), shot.videos.length, (p.pending || []).length].join("|");
      if (key === strongKey) return;
      strongKey = key;
      if (!approved.length) { strongPlan = null; return; }
      api("GET", `/api/projects/${pid}/clips/plan?models=${encodeURIComponent(m.id)}&quality=${quality}&image_ids=${approved.join(",")}`)
        .then((out) => { if (strongKey === key) { strongPlan = out; update(); } })
        .catch(() => { if (strongKey === key) { strongPlan = null; update(); } });
    }
    async function startStronger(quality) {
      const m = stronger();
      if (!m || !strongPlan || !strongPlan.image_ids.length) return;
      try {
        state.project = await api("POST", `/api/projects/${pid}/clips`, { models: [m.id], quality, image_ids: strongPlan.image_ids });
        toast(`${m.short_name || m.name} is on its way: ${plural(strongPlan.clip_count, "clip")}, about ${fmtDuration(strongPlan.finishes_in_seconds)}.`);
        strongKey = null;
        update();
      } catch (e) { toastError(e); }
    }
    function strongerNotice(p) {
      const m = stronger();
      const offer = m && Logic.strongerOffer(p, m);
      if (!offer || !offer.show) return null;
      refreshStrongPlan(p, m);
      const name = m.short_name || m.name;
      const quality = strongQuality || m.example_quality || "preview";
      const other = quality === "preview" ? "full" : "preview";
      const lines = [h("p", { class: "muted", text: `${m.tagline || "A stronger, much slower video model"}. ${Logic.strongerTimes(m)} It never starts by itself.` })];
      if (m.clip_seconds_note) lines.push(h("p", { class: "muted", text: m.clip_seconds_note }));
      if (m.sound) lines.push(h("p", { class: "muted", text: m.sound }));
      if (m.license) lines.push(h("p", { class: "muted small" }, `Licence: ${m.license}. `,
        m.license_url ? h("a", { class: "text-link small", href: m.license_url, target: "_blank", rel: "noopener", style: { fontSize: "14px" } }, "Read the terms") : null));
      const actions = h("div", { class: "actions" });
      if (offer.busy) {
        lines.push(h("p", { class: "status-line" }, h("span", { class: "spinner", "aria-hidden": "true" }), `${name} clips are on their way. They take a long time; you can leave this page.`));
      } else if (strongPlan && strongPlan.clip_count) {
        const label = quality === "preview" ? "preview" : "full-quality";
        lines.push(h("p", { class: "eta", text: `${plural(strongPlan.clip_count, `${label} clip`)} from ${plural(strongPlan.image_ids.length, "approved image")} · about ${fmtDuration(strongPlan.finishes_in_seconds)} on this Mac, one at a time` }));
        actions.append(
          h("button", { type: "button", class: "btn btn-selected", onclick: () => startStronger(quality) }, icon("arrow"), "Try the stronger model"),
          h("button", { type: "button", class: "btn btn-quiet", onclick: () => { strongQuality = other; strongKey = null; update(); } },
            other === "full" ? "Full quality instead" : "A preview instead"));
      } else if (offer.made) {
        lines.push(h("p", { class: "muted", text: `Every approved image has a ${name} clip. Approve another image to try it there.` }));
      }
      return h("div", { class: "notice", "data-tone": "info", style: { marginBottom: "20px" } }, icon("camera"),
        h("div", null, h("strong", { text: `Try the stronger model: ${name}` }), ...lines, actions.childNodes.length ? actions : null));
    }

    cancelBtn.onclick = async () => {
      const p = state.project;
      if (!p) return;
      // The server drops clip work still waiting for the director, cancels queued and running clips,
      // and drops clips that planning already under way would add. Finished clips are kept.
      const shot = Logic.heroShot(p);
      const before = new Set(shot.videos.filter((v) => ACTIVE.has(v.status)).map((v) => v.id));
      Steps.save(pid, Steps.list(pid).filter((x) => x.t !== "clips"));
      try {
        const fresh = await api("POST", `/api/projects/${pid}/clips/cancel`, {});
        if (state.project && state.project.id === fresh.id) state.project = fresh;
        const cancelled = Logic.reallyCancelled(fresh, [...before]);
        toast(cancelled.length ? `Cancelled ${plural(cancelled.length, "clip")}. Finished clips are kept.` : "Cancelled. Finished clips are kept.");
      } catch (e) { toastError(e); }
      projectChanged(pid);
    };

    function update() {
      head.update();
      kindPick.update();
      const p = state.project;
      if (!p) {
        sub.textContent = state.projectError || "Loading…";
        return;
      }
      if (p.name) document.title = `${p.name} · Example clips · Video Studio`;
      const shot = Logic.heroShot(p);
      if (!shot) { go(`/v/${pid}/images`, { replace: true }); return; }
      const q = queueFor(pid);
      const clips = shot.videos.filter((v) => v.status !== "cancelled" && shown(v));
      const active = clips.filter((v) => ACTIVE.has(v.status));
      const done = clips.filter((v) => v.status === "done");
      const approved = done.filter((v) => v.favorite);
      const waitingImages = pendingOf(p, "clips").filter((x) => !x.running).length + Steps.count(pid, "clips");
      const directing = p.busy && p.busy.action === "video_prompts";
      const waiting = active.length > 0 || directing || waitingImages > 0;
      const round = latestRound(p);

      // Headline + time left
      const ar = arCss(p.brief.aspect_ratio);
      let est = q.lastFinish || active.reduce((s, c) => s + modelEta(c.model_id, c.quality) * (1 - (c.progress || 0)), 0);
      // Clips still waiting for their motion prompts aren't in the queue yet: count them from the round.
      const planning = round && round.status === "planning";
      if (planning) est += (round.images_waiting || []).length * (round.estimate_seconds || 0) / Math.max(1, (round.image_ids || []).length);
      if (waiting && !done.length) {
        h1.textContent = "Making your example clips";
        const count = round && (round.status === "planning" || round.status === "making") ? `${plural(round.clip_count, "example clip")} from ${plural(round.image_ids.length, "approved image")}. ` : "";
        sub.textContent = `${count}Your Mac makes one clip at a time.${est ? ` ${timeLeft(est)}.` : ""}`;
      } else {
        h1.textContent = "Compare example clips";
        sub.textContent = `Each clip loops for ${Math.round((shot.videos.find((v) => v.duration) || {}).duration || 3)} seconds. Pick the movement you like.${waiting && est ? ` More on the way: about ${fmtDuration(est)} left.` : ""}`;
      }
      pauseAll.hidden = !done.some((v) => v.media_type && v.media_type.startsWith("video/"));

      const kids = [];
      // Images whose director call failed, kept on their round (a later image clears last_error).
      const failedImages = roundFailures(p);
      for (const f of failedImages) {
        kids.push(errorNotice(f.message, () => {
          dismissRoundFailure(pid, f);
          api("POST", `/api/projects/${pid}/clips`, { image_ids: [f.image_id] })
            .then((fresh) => { state.project = fresh; update(); }).catch(toastError);
        }, () => dismissRoundFailure(pid, f)));
      }
      const waitingAgain = Steps.list(pid).filter((x) => x.t === "clips").map((x) => x.image);
      if (!Logic.errorOnClipRound(p, waitingAgain) && isErrorFresh(p)) {
        kids.push(errorNotice(p.last_error.message, p.last_error.action === "video_prompts" ? () => {
          dismissError(p);
          // Retry the round for the image it was for, not whichever image is chosen now.
          const step = Logic.clipRoundRetry(state.project, p.last_error.image_id || ClipRound.get(pid));
          if (!step) { toast("The image for those clips is no longer there. Approve an image to make new clips.", { tone: "error" }); update(); return; }
          api("POST", `/api/projects/${pid}/clips`, { image_ids: [step.image] })
            .then((fresh) => { state.project = fresh; update(); }).catch(toastError);
        } : null, () => dismissError(p), p.last_error.reason, p.last_error.provider));
      }
      const lines = [];
      if (directing) lines.push(h("span", { class: "status-line" }, h("span", { class: "spinner", "aria-hidden": "true" }), `${p.busy.message}…`));
      else if (p.busy && p.busy.action === "refine") lines.push(h("span", { class: "status-line" }, h("span", { class: "spinner", "aria-hidden": "true" }), `${p.busy.message}…`));
      if (waitingImages) lines.push(h("span", { class: "status-line" }, `Clips for ${plural(waitingImages, "more approved image")} will start next.`));
      if (q.ahead && active.length) lines.push(h("span", { class: "status-line" }, `Waiting behind ${plural(q.ahead, "job")} from other videos (about ${fmtDuration(q.aheadSeconds)}).`));
      if (lines.length) kids.push(h("p", { class: "muted", style: { display: "grid", gap: "4px", marginBottom: "20px" } }, lines));
      // Only one video model installed: every clip comes from it, so say so and where to add another.
      const only = state.models && state.models.install && state.models.install.only_video_model;
      const sameModel = only && clips.length >= 2 && clips.every((v) => v.model_id === only.id);
      const onlyLine = sameModel ? Logic.onlyModelLine(clips.length, only.short_name || only.name) : "";
      if (onlyLine) {
        kids.push(h("div", { class: "notice", "data-tone": "info", style: { marginBottom: "20px" } }, icon("camera"),
          h("div", null, h("strong", { text: onlyLine }), h("p", { class: "muted", text: only.add_hint }))));
      }
      const strong = strongerNotice(p);
      if (strong) kids.push(strong);
      const off = comfyNotice(p);
      if (off) kids.unshift(off);
      status.replaceChildren(...kids);

      // Cards grouped by the still they animate.
      const items = [];
      const bySource = new Map();
      for (const v of clips) {
        const k = v.source_image_id || "none";
        if (!bySource.has(k)) bySource.set(k, []);
        bySource.get(k).push(v);
      }
      const multi = bySource.size > 1;
      for (const [src, list] of bySource) {
        if (multi) items.push({ key: `g-${src}`, group: true, src });
        for (const v of list) items.push({ key: v.id, c: v, q: q.mine.get(v.id) });
      }
      syncCards(grid, items, cards, (it) => it.group ? groupLabel(shot) : clipCard(ar));

      emptyBox.replaceChildren();
      if (!clips.length && !waiting) {
        const approvedImgs = shot.images.filter((c) => c.favorite && c.status === "done" && shown(c));
        emptyBox.appendChild(h("div", { class: "center-state" }, icon("camera"), h("h2", { text: "No example clips yet" }),
          h("p", { class: "muted", text: approvedImgs.length ? "Make 3-second clips from your approved images." : "Approve at least one image to try it in motion." }),
          approvedImgs.length
            ? h("button", { type: "button", class: "btn btn-selected", onclick: () => {
              api("POST", `/api/projects/${pid}/clips`, {}).then((fresh) => { state.project = fresh; update(); }).catch(toastError);
            } }, "Make example clips", icon("arrow"))
            : h("a", { class: "btn btn-selected", href: `/v/${pid}/images`, "data-link": true }, icon("back"), "Back to images")));
      }

      // Footer
      notifyRow.hidden = !waiting;
      cancelBtn.hidden = !waiting;
      if (approved.length) {
        setKids(summary, h("span", { class: "done-note" }, icon("check"), `${plural(approved.length, "clip")} approved`),
          h("small", { text: "Saved. The theme and the full video come next." }));
      } else if (done.length) setKids(summary, `${plural(done.length, "clip")} to compare`, h("small", { text: "Approve the movement you like." }));
      else setKids(summary, waiting ? "Leave this page open or come back later." : "");
      nextBtn.replaceChildren(waiting && !done.length ? "Back to my videos" : "My videos", icon("arrow"));
    }

    function groupLabel(shot) {
      const el = h("div", { class: "group-label" });
      return {
        el, update: (it) => {
          const img = shot.images.find((c) => c.id === it.src) || ((Logic.heroShot(state.project) || { images: [] }).images.find((c) => c.id === it.src));
          setKids(el, img && img.file_url ? h("img", { src: img.file_url, alt: "" }) : null,
            `From the ${img ? modelName(img.model_id) : "approved"} image`);
        },
      };
    }
    function clipCard(ar) {
      const card = candidateCard("video", handlers);
      return {
        el: card.el,
        get media() { return card.media; },
        update: (it) => {
          card.el.style.setProperty("--ar", ar);
          const c = it.c;
          const p = state.project;
          card.update(c, it.q, { title: modelName(c.model_id), note: [Logic.clipNote(c), c.model_note || ""].filter(Boolean).join("\n"), flag: Logic.clipMotionFlag(c),
            morePending: Logic.moreMovementPending(p, c), full: Logic.fullQualityOffer(p, c) });
        },
      };
    }

    return { el, update, title: "Example clips" };
  }

  // ---------------------------------------------------------------------------------------------
  // start
  // ---------------------------------------------------------------------------------------------
  async function start() {
    renderConn();
    connectEvents();
    loadHealth();
    api("GET", "/api/presets").then((p) => {
      state.presets = p;
      if (composer) composer.syncKinds();
      if (view && view.update) view.update();
    }).catch(() => {});
    loadModels();
    AiPanel.load().then(() => AiPanel.schedule());   // a sign-in running since before a reload: keep watching
    onRoute();
    // Resume pending steps for other projects (e.g. clips for a second image) after a reload.
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        if (k && k.startsWith("vs.steps.")) projectChanged(k.slice("vs.steps.".length));
        if (k && k.startsWith("vs.cancelwatch.")) projectChanged(k.slice("vs.cancelwatch.".length));
      }
      Object.keys(Notifier.watched()).forEach(projectChanged);
    } catch (_) { /* storage unavailable */ }
    setInterval(() => { if (view && view.wantsList && state.projects) view.update(); }, 60000); // refresh "2m ago"
    setInterval(loadHealth, 60000);
    // The top bar's AI, signed in elsewhere too (quicker while a sign-in runs: AiPanel.schedule).
    setInterval(() => { if (!AiPanel.mounted && !AiPanel.timer) AiPanel.load().then(() => AiPanel.schedule()); }, 60000);
  }
  start();
})();
