// Tests for the step logic in studio/static/app.js. Run: node --test tests/js/
// (python3 -m unittest runs this through tests/test_app_logic.py).
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const L = require(path.join(__dirname, "..", "..", "studio", "static", "app.js"));

const img = (id, extra = {}) => ({ id, kind: "image", status: "done", favorite: false, ...extra });
const clip = (id, src, extra = {}) => ({ id, kind: "video", status: "done", source_image_id: src, favorite: false, ...extra });
function project(shot = {}, extra = {}) {
  return {
    id: "p1", name: "Shoe", brief: { description: "A shoe" }, busy: null, last_error: null,
    concepts: [{ id: "k1", title: "Shoe" }], concept_id: "k1",
    shots: [{ id: "s1", images: [], videos: [], image_prompts: {}, chosen_image_id: null, chosen_video_id: null, ...shot }],
    ...extra,
  };
}

// 1 -----------------------------------------------------------------------------------------------
test("1: warns before rejecting an image that already has clips", () => {
  const shot = project({ images: [img("a"), img("b")], videos: [clip("v1", "a"), clip("v2", "a"), clip("v3", "b", { status: "cancelled" })] }).shots[0];
  assert.match(L.rejectImageWarning(shot, shot.images[0]), /2 example clips/);
  assert.equal(L.rejectImageWarning(shot, shot.images[1]), null, "cancelled clips don't count");
});

test("1: picking a clip never selects an image that no longer exists", () => {
  // Image "a" was rejected (deleted); its clip remains.
  const shot = project({ images: [img("b")], videos: [clip("v1", "a", { favorite: true })], chosen_image_id: "b" }).shots[0];
  assert.equal(L.sourceImageToSelect(shot, shot.videos[0]), null);
  const shot2 = project({ images: [img("a"), img("b")], chosen_image_id: "b" }).shots[0];
  assert.equal(L.sourceImageToSelect(shot2, clip("v1", "a")), "a");
  assert.equal(L.sourceImageToSelect({ ...shot2, chosen_image_id: "a" }, clip("v1", "a")), null);
});

test("1: a clip that failed to be picked isn't retried on every update", () => {
  const shot = project({ images: [], videos: [clip("v1", "gone", { favorite: true })] }).shots[0];
  assert.equal(L.clipToReconcile(shot).id, "v1");
  assert.equal(L.clipToReconcile(shot, new Set(), new Map([["v1", { until: null }]])), null);
  assert.equal(L.clipToReconcile({ ...shot, chosen_video_id: "v1" }), null);
});

// 2 -----------------------------------------------------------------------------------------------
test("2: dismissing a director error on the images screen doesn't start another request", () => {
  const p = project({}, { last_error: { action: "image_prompts", message: "Director failed", at: "2027-01-01T00:00:00Z" } });
  // Whether or not the notice was dismissed, the project stays blocked: nothing is sent by itself.
  assert.equal(L.setupAction(p), "blocked");
  assert.equal(L.setupAction(p, { failure: null }), "blocked");
  // Only the person's "Try again" starts it.
  assert.equal(L.setupAction(p, { force: true }), "start");
});

// 3 -----------------------------------------------------------------------------------------------
test("3: a failed start of the image round is remembered and not retried by itself", () => {
  const fresh = project();
  assert.equal(L.setupAction(fresh), "models", "06c: concept and shot ready: the person ticks the image models first");
  const failure = { message: "Unknown shot.", dismissed: false };
  assert.equal(L.setupAction(fresh, { failure }), "blocked");
  assert.equal(L.setupAction(fresh, { failure: { ...failure, dismissed: true } }), "blocked");
  assert.equal(L.setupAction(fresh, { failure, force: true }), "start");
  assert.equal(L.setupAction({ ...fresh, busy: { action: "image_prompts" } }, { force: true }), "wait");
  assert.equal(L.setupAction(project({ images: [img("a")] }), { failure }), "none");
});

// 4 -----------------------------------------------------------------------------------------------
test("4: a watched project is fetched on change even when its page isn't open", () => {
  assert.equal(L.shouldFetch("p1", { openId: null }), false);
  assert.equal(L.shouldFetch("p1", { openId: "p2", notifyWatch: true }), true);
  assert.equal(L.shouldFetch("p1", { openId: "p1" }), true);
});

test("4: notifies once when the clips finish, after leaving the page", () => {
  const making = project({ images: [img("a")], videos: [clip("v1", "a", { status: "running" })] });
  let step = L.notifyStep({ active: L.clipsActive(making), watched: false, enabled: true, hasDone: false });
  assert.deepEqual(step, { watch: true, notify: false });
  // Later, on another page, the change arrives with the clip done.
  const ready = project({ images: [img("a")], videos: [clip("v1", "a")] });
  step = L.notifyStep({ active: L.clipsActive(ready), watched: true, enabled: true, hasDone: true });
  assert.deepEqual(step, { watch: false, notify: true });
  // Not again.
  step = L.notifyStep({ active: false, watched: false, enabled: true, hasDone: true });
  assert.equal(step.notify, false);
  // Notifications off: nothing is watched.
  assert.deepEqual(L.notifyStep({ active: true, watched: false, enabled: false, hasDone: false }), { watch: false, notify: false });
});

test("4: waiting clip steps and clip planning count as active", () => {
  assert.equal(L.clipsActive(project(), 1), true);
  assert.equal(L.clipsActive(project({}, { busy: { action: "video_prompts" } })), true);
  assert.equal(L.clipsActive(project({ videos: [clip("v1", "a")] })), false);
});

// 5 -----------------------------------------------------------------------------------------------
test("5: retrying a failed clip round uses the image that round was for", () => {
  const p = project({ images: [img("a"), img("b")], chosen_image_id: "b" });
  assert.deepEqual(L.clipRoundRetry(p, "a"), { t: "clips", image: "a" });
  assert.equal(L.clipRoundRetry(project({ images: [img("b")], chosen_image_id: "b" }), "a"), null, "that image is gone");
  assert.equal(L.clipRoundRetry(p, null), null);
});

// 6 -----------------------------------------------------------------------------------------------
test("6: cancel clips drops waiting clip work and cancels active clips", () => {
  const p = project({ images: [img("a")], videos: [clip("v1", "a"), clip("v2", "a", { status: "running" }), clip("v3", "a", { status: "queued" })] });
  const steps = [{ t: "clips", image: "b" }, { t: "feedback", cid: "v1", text: "slower" }, { t: "feedback", cid: "a", text: "warmer" }];
  const plan = L.planCancelClips(p, steps);
  assert.deepEqual(plan.steps, [{ t: "feedback", cid: "a", text: "warmer" }]);
  assert.deepEqual(plan.cancel, ["v2", "v3"]);
  assert.deepEqual(plan.watch.known.sort(), ["v1", "v2", "v3"]);
});

test("6: clips that planning already in progress adds afterwards are cancelled", () => {
  const planning = project({ images: [img("a")], videos: [clip("v1", "a")] }, { busy: { action: "video_prompts" } });
  const watch = L.planCancelClips(planning, []).watch;
  let r = L.lateClipsToCancel(planning, watch);
  assert.deepEqual(r, { cancel: [], finished: false });
  // The director finishes and adds new clips.
  const after = project({ images: [img("a")], videos: [clip("v1", "a"), clip("v4", "a", { status: "queued" }), clip("v5", "a", { status: "queued" })] });
  r = L.lateClipsToCancel(after, watch);
  assert.deepEqual(r, { cancel: ["v4", "v5"], finished: true });
  // A step still being sent keeps the watch on.
  assert.equal(L.lateClipsToCancel(after, watch, { runnerBusy: true }).finished, false);
});

// 7 -----------------------------------------------------------------------------------------------
test("7: concepts but none chosen: ask, never pick one", () => {
  const p = project({}, { concept_id: null, shots: [], concepts: [{ id: "k1" }, { id: "k2" }] });
  assert.equal(L.setupAction(p), "choose");
  assert.equal(L.setupAction(p, { force: true }), "choose");
  assert.equal(L.setupAction({ ...p, concepts: [] }), "start");
  assert.equal(L.setupAction({ ...p, concepts: [{ id: "k1" }] }), "start", "a single concept is used by itself");
  assert.equal(L.newConceptId(["k1", "k2"], [{ id: "k1" }, { id: "k2" }, { id: "k3" }]), "k3");
  assert.equal(L.newConceptId(["k1"], [{ id: "k1" }]), null);
});

// Follow-up round ----------------------------------------------------------------------------------
test("cancel: a new clip request is never cancelled by an earlier cancel", () => {
  const idle = project({ images: [img("a")], videos: [clip("v1", "a", { status: "cancelled" })] });
  const watch = L.planCancelClips(idle, []).watch;
  // Nothing was still planning: the watch is dropped when new clips are asked for.
  assert.equal(L.watchOnNewClipRequest(idle, watch), null);
  assert.equal(L.watchOnNewClipRequest(idle, null), null);

  // The old planning is still running when the person asks again: the watch only covers that one.
  const planning = { ...idle, busy: { action: "video_prompts" } };
  const sealed = L.watchOnNewClipRequest(planning, watch);
  assert.equal(sealed.sealed, true);
  // Old planning finishes and adds v2: it's cancelled and the watch ends, even though the person's new
  // request is about to be sent (runner busy).
  const oldDone = project({ images: [img("a")], videos: [clip("v1", "a", { status: "cancelled" }), clip("v2", "a", { status: "queued" })] });
  assert.deepEqual(L.lateClipsToCancel(oldDone, sealed, { runnerBusy: true }), { cancel: ["v2"], finished: true });
  // An unsealed watch would have kept waiting for the runner and cancelled the new request's clips.
  assert.equal(L.lateClipsToCancel(oldDone, watch, { runnerBusy: true }).finished, false);
});

test("cancel: only clips the server really cancelled are counted", () => {
  const p = project({ images: [img("a")], videos: [
    clip("v1", "a", { status: "cancelled", stage: "cancelled" }),
    clip("v2", "a", { status: "running", stage: "cancelling" }),
    clip("v3", "a", { status: "done", stage: "done" }),
  ] });
  assert.deepEqual(L.reallyCancelled(p, ["v1", "v2", "v3", "gone"]), ["v1", "v2"]);
});

test("concepts none chosen: no Try again button that does nothing", () => {
  const err = { action: "image_prompts", message: "Director failed", at: "2027-01-01T00:00:00Z" };
  const several = project({}, { concept_id: null, shots: [], concepts: [{ id: "k1" }, { id: "k2" }], last_error: err });
  assert.equal(L.setupAction(several), "choose");
  assert.equal(L.errorRetry(several, L.setupAction(several)), null);
  const blocked = project({}, { last_error: err });
  assert.equal(L.errorRetry(blocked, L.setupAction(blocked)), "setup");
  const started = project({ images: [img("a")] }, { last_error: err });
  assert.equal(L.errorRetry(started, L.setupAction(started)), "images");
  assert.equal(L.errorRetry(project({}, { last_error: { ...err, action: "video_prompts" } }), "none"), null);
});

test("concepts: the only one is picked, a missing id is never used", () => {
  assert.deepEqual(L.conceptPlan({ concepts: [{ id: "k1" }] }), { select: "k1" });
  assert.deepEqual(L.conceptPlan({ concepts: [] }), { custom: true });
  assert.deepEqual(L.conceptPlan({ concepts: [{ id: "k1" }, { id: "k2" }] }), { ask: true });
  assert.deepEqual(L.conceptPlan({ concepts: [{ id: "k1" }, { id: "k2" }] }, "k2"), { select: "k2" });
  for (const p of [{ concepts: [] }, { concepts: [{ id: null }] }, { concepts: [{ id: "a" }, { id: "b" }] }]) {
    const plan = L.conceptPlan(p);
    assert.ok(!("select" in plan) || plan.select, "never a null concept id");
  }
});

test("pick: a temporary error only pauses a clip; a refused pick blocks it", () => {
  const shot = project({ videos: [clip("v1", "a", { favorite: true })] }).shots[0];
  const now = 1000000;
  const temp = new Map([["v1", L.pickFailure({ status: 0, message: "Can't reach the studio." }, now)]]);
  assert.equal(L.clipToReconcile(shot, new Set(), temp, now + 1), null, "paused right after the error");
  assert.equal(L.clipToReconcile(shot, new Set(), temp, now + 60000).id, "v1", "tried again later");
  const busy = L.pickFailure({ status: 400, message: "The director is busy." }, now);
  assert.notEqual(busy.until, null);
  assert.notEqual(L.pickFailure({ status: 500, message: "boom" }, now).until, null);
  const refused = new Map([["v1", L.pickFailure({ status: 400, message: "Unknown candidate." }, now)]]);
  assert.equal(L.clipToReconcile(shot, new Set(), refused, now + 3600000), null);
});

test("reject warning: failed clips aren't counted as example clips", () => {
  const shot = project({ images: [img("a")], videos: [clip("v1", "a", { status: "failed" }), clip("v2", "a", { status: "cancelled" })] }).shots[0];
  assert.equal(L.rejectImageWarning(shot, shot.images[0]), null);
  shot.videos.push(clip("v3", "a"));
  assert.match(L.rejectImageWarning(shot, shot.images[0]), /1 example clip\b/);
});

// Fixes after testing the first screens (task 08b) ----------------------------------------------------
test("08b-1: a short description names the video but never fills in the product", () => {
  const body = L.newProjectBody("A red fox exploring a snowy city at night", { aspect_ratio: "16:9", duration_seconds: 15 });
  assert.equal(body.name, "A red fox exploring a snowy city at night");
  assert.equal(body.brief.description, "A red fox exploring a snowy city at night");
  assert.ok(!("product" in body.brief), "product must not come from the description");
  assert.ok(!("video_type" in body.brief), "left to the studio's guess when not chosen");
  for (const text of ["Aurora cold brew", "A shoe.", "x".repeat(200), "One line\nand more"]) {
    assert.ok(!("product" in L.newProjectBody(text).brief), text);
  }
  assert.equal(L.newProjectBody("A long description of a quiet morning in the hills with a dog").name, "A long description of a quiet…");
  assert.equal(L.newProjectBody("A fox", { video_type: "short_film" }).brief.video_type, "short_film");
});

test("08b-5: an old cancel watch is never written back after new clips were asked for", () => {
  const planning = project({ images: [img("a")], videos: [clip("v1", "a", { status: "running" })] }, { busy: { action: "video_prompts" } });
  const watch = { ...L.planCancelClips(planning, []).watch, id: "w1" };
  // While the cancels were being sent, the person asked for new clips: the watch was dropped.
  assert.deepEqual(L.watchAfterCancel(null, watch, ["v4"], false), { write: false });
  assert.deepEqual(L.watchAfterCancel(null, watch, ["v4"], true), { write: false });
  // ...or replaced by a newer "Cancel clips" watch: leave that one alone.
  assert.deepEqual(L.watchAfterCancel({ id: "w2", known: ["v1"] }, watch, ["v4"], true), { write: false });
  // Still the same watch (or the same one, sealed for the old planning): add what was cancelled.
  const sealed = L.watchOnNewClipRequest(planning, watch);
  const next = L.watchAfterCancel(sealed, watch, ["v4"], false);
  assert.equal(next.write, true);
  assert.deepEqual(next.value.known.sort(), ["v1", "v4"]);
  assert.equal(next.value.sealed, true, "a sealed watch stays sealed");
  assert.deepEqual(L.watchAfterCancel(watch, watch, ["v4"], true), { write: true, value: null });
  assert.deepEqual(L.watchAfterCancel(watch, watch, [], false), { write: false });
  // Watches saved before ids existed still match themselves.
  const old = { known: ["v1"] };
  assert.equal(L.watchAfterCancel({ known: ["v1"] }, old, ["v2"], false).write, true);
});

test("08b-6: Make example clips includes an approved image whose clips all failed", () => {
  const shot = project({
    images: [img("a", { favorite: true }), img("b", { favorite: true }), img("c", { favorite: true }), img("d", { favorite: true })],
    videos: [clip("v1", "a", { status: "failed" }), clip("v2", "a", { status: "cancelled" }), clip("v3", "b"), clip("v4", "c", { status: "queued" })],
  }).shots[0];
  const need = L.imagesNeedingClips(shot, shot.images, [{ t: "clips", image: "d" }]);
  assert.deepEqual(need.map((c) => c.id), ["a"], "a: only failed/cancelled clips · b: done · c: on the way · d: already waiting");
  // The same rule as clipsMadeFrom.
  for (const c of shot.images) {
    assert.equal(L.imagesNeedingClips(shot, [c], []).length === 1, L.clipsMadeFrom(shot, c.id).length === 0, c.id);
  }
});

test("08b-7: starting the image round never calls itself again when it sends nothing", async () => {
  const sendNothing = () => { throw new Error("nothing should be sent"); };
  // Concept chosen, but it isn't in the list and there are no shots: nothing can be sent.
  const stuck = project({}, { concepts: [], concept_id: "gone", shots: [] });
  assert.equal(L.setupAction(stuck), "start", "the screen would start it by itself…");
  const out = await L.runBootstrap(stuck, { send: sendNothing });
  assert.deepEqual(out.sent, []);
  assert.ok(out.stuck, "…so the runner records why it's stuck");
  assert.equal(L.setupAction(out.p, { failure: { message: out.stuck } }), "blocked", "and it isn't started again by itself");
  // One concept without an id: nothing can be chosen, nothing is sent.
  const noId = project({}, { concept_id: null, shots: [], concepts: [{ title: "x" }] });
  const out2 = await L.runBootstrap(noId, { send: sendNothing });
  assert.deepEqual(out2.sent, []);
  assert.ok(out2.stuck);

  // A server that accepts everything but changes nothing: each request is sent once, then it stops.
  const calls = [];
  const fresh = project({}, { concept_id: null, shots: [], concepts: [] });
  const echo = async (m, path) => { calls.push(path); if (calls.length > 10) throw new Error("loop"); return fresh; };
  await assert.rejects(L.runBootstrap(fresh, { send: echo }), /couldn't be saved/);
  assert.equal(calls.length, 1);
  const chosen = project({}, { shots: [] });
  calls.length = 0;
  const out3 = await L.runBootstrap(chosen, { send: async (m, path) => { calls.push(path); return chosen; } });
  assert.deepEqual(calls, ["/api/projects/p1/concepts/k1/select"], "shots gone: choosing the concept again, once");
  assert.ok(out3.stuck);

  // The normal path: concept from the description, choose it, start the images; then nothing left.
  let cur = project({}, { concept_id: null, shots: [], concepts: [] });
  calls.length = 0;
  const server = async (m, path) => {
    calls.push(path);
    if (path.endsWith("/concepts/custom")) cur = { ...cur, concepts: [{ id: "k9" }] };
    else if (path.endsWith("/select")) cur = { ...cur, concept_id: "k9", shots: project().shots };
    else cur = { ...cur, busy: { action: "image_prompts" } };
    return cur;
  };
  const ok = await L.runBootstrap(cur, { send: server });
  assert.deepEqual(calls, ["/api/projects/p1/concepts/custom", "/api/projects/p1/concepts/k9/select", "/api/projects/p1/shots/s1/images"]);
  assert.equal(ok.stuck, null);
  assert.equal(L.setupAction(ok.p), "wait");
  assert.deepEqual(L.bootstrapStep(project({ images: [img("a")] })), { done: true });
});

test("08b-4: errors are shown in plain words", () => {
  assert.match(L.plainError("ComfyUI error: MPS backend out of memory (MPS allocated: 30 GB)"), /ran out of memory/);
  assert.match(L.plainError("Can't reach ComfyUI at http://127.0.0.1:8188 (<urlopen error [Errno 61] Connection refused>). Is it running?"), /Couldn't reach ComfyUI/);
  assert.equal(L.plainError(""), "Something went wrong while making it.");
  assert.equal(L.plainError("Traceback (most recent call last):\n  File \"x.py\", line 1\nValueError: the seed is too big"), "the seed is too big");
  const long = L.plainError("ComfyUI error: " + "a".repeat(600));
  assert.ok(long.length <= 200 && long.startsWith("ComfyUI stopped: "), long);
  assert.equal(L.plainError("FLUX.1 schnell isn't installed."), "FLUX.1 schnell isn't installed.", "plain messages stay as they are");
});

// 03b ---------------------------------------------------------------------------------------------
test("03b: a failed image's clip error never comes back as the general notice", () => {
  const err = { action: "video_prompts", message: "Director API error (500)", at: "t1", image_id: "a", round_id: "r1" };
  const round = (failed) => ({ id: "r1", status: "failed", image_ids: ["a"], failed_images: failed });
  // Dismiss hides the round's notice; the failure is still on the round (the filtered list is empty).
  const dismissed = project({ images: [img("a")] }, {
    last_error: err, exploration: { clip_rounds: [round([{ image_id: "a", message: "x", at: "t1" }])] } });
  assert.equal(L.errorOnClipRound(dismissed), true);
  // A cancelled round still counts: every failure on every round, not only the ones shown.
  const cancelled = project({ images: [img("a")] }, {
    last_error: err, exploration: { clip_rounds: [{ ...round([{ image_id: "a", message: "x", at: "t1" }]), status: "cancelled" }] } });
  assert.equal(L.errorOnClipRound(cancelled), true);
  // "Try again" while the director is busy: the server cleared the round's failure and queued the image.
  const retried = project({ images: [img("a")] }, {
    last_error: err, exploration: { clip_rounds: [round([])] },
    pending: [{ id: "q1", t: "clips", image_id: "a", round_id: "r2", running: false }] });
  assert.equal(L.errorOnClipRound(retried), true);
  // ... or the retry is still waiting on this page (not sent yet).
  assert.equal(L.errorOnClipRound(project({ images: [img("a")] }, { last_error: err }), ["a"]), true);
  // Other director errors still get the general notice.
  assert.equal(L.errorOnClipRound(project({}, { last_error: { action: "refine", message: "x", at: "t", candidate_id: "c" } })), false);
  assert.equal(L.errorOnClipRound(project({ images: [img("a")] }, { last_error: err })), false, "nothing else shows it");
  assert.equal(L.errorOnClipRound(project()), false);
});

test("03b: the planned look is shown in one line, without empty pieces", () => {
  const look = { visual_style: "soft window light, 35mm grain.", palette: ["warm amber", "", "muted teal"], mood: "tender",
    setting: "", idea: "x", look: { stage: "start", source: "claude" } };
  const p = project({}, { concepts: [{ id: "k1", title: "Shoe", ...look }] });
  assert.equal(L.lookSummary(p), "soft window light, 35mm grain · tender · palette: warm amber, muted teal");
  assert.equal(L.lookSummary(project()), null, "no planned look yet");
  assert.equal(L.lookSummary(project({}, { concept_id: null })), null);
});

// 06a ---------------------------------------------------------------------------------------------
test("06a: each take says what it does, in place of only Low/High motion", () => {
  assert.equal(L.clipTakeNote(clip("v1", "a", { motion_summary: "Walks past the camera", motion_intensity: "medium" })),
    "Walks past the camera");
  assert.equal(L.clipTakeNote(clip("v1", "a", { motion_intensity: "low" })), "Low motion", "older clips keep their label");
  assert.equal(L.clipTakeNote(clip("v2", "a", { parent_id: "v1", motion_summary: "x" })), "New take from your change");
  assert.equal(L.clipTakeNote(clip("v3", "a", { parent_id: "v1", more_movement: true })), "New take with more movement");
  assert.equal(L.clipTakeNote(clip("v4", "a")), "");
});

test("06a: a clip that barely moves is labelled, with the more-movement button; a moving one isn't", () => {
  const still = clip("v1", "a", { motion_check: { movement: 1.5, still_below: 4, barely_moves: true, alike: [] } });
  const f = L.clipMotionFlag(still);
  assert.equal(f.text, "Barely moves");
  assert.equal(f.more, true);
  assert.match(f.title, /1\.5 of 255/);
  assert.equal(L.clipMotionFlag(clip("v2", "a", { motion_check: { movement: 48, still_below: 4, barely_moves: false, alike: [] } })), null);
  const alike = L.clipMotionFlag(clip("v3", "a", { motion_check: { movement: 1.5, still_below: 4, barely_moves: true, alike: ["v1"] } }));
  assert.equal(alike.text, "Barely moves · Looks like another take");
  const onlyAlike = L.clipMotionFlag(clip("v4", "a", { motion_check: { movement: 30, barely_moves: false, alike: ["v5"] } }));
  assert.equal(onlyAlike.text, "Looks like another take");
  assert.equal(onlyAlike.more, false, "a moving clip gets no more-movement button");
  // A still scene the person asked for is never marked (the server leaves barely_moves false).
  assert.equal(L.clipMotionFlag(clip("v6", "a", { motion_check: { movement: 1.2, still_wanted: true, barely_moves: false, alike: [] } })), null);
  assert.equal(L.clipMotionFlag(clip("v7", "a", { status: "running", motion_check: { barely_moves: true } })), null);
});

test("06a: says when every clip uses the only video model installed", () => {
  assert.equal(L.onlyModelLine(2, "LTX-Video 2B"), "Both clips use LTX-Video 2B, the only video model installed.");
  assert.equal(L.onlyModelLine(4, "LTX-Video 2B"), "All 4 clips use LTX-Video 2B, the only video model installed.");
  assert.equal(L.onlyModelLine(1, "LTX-Video 2B"), "");
});

// 06d (e) -----------------------------------------------------------------------------------------
test("06d: 'more movement' shows as on its way while it waits or its new take runs", () => {
  const c = clip("v1", "a", { motion_check: { movement: 1.5, still_below: 4, barely_moves: true, alike: [] } });
  assert.equal(L.moreMovementPending(project({ videos: [c] }), c), false);
  const waiting = project({ videos: [c] }, { pending: [{ id: "x", t: "changes", candidate_id: "v1", more_movement: true }] });
  assert.equal(L.moreMovementPending(waiting, c), true);
  const wordsOnly = project({ videos: [c] }, { pending: [{ id: "x", t: "changes", candidate_id: "v1" }] });
  assert.equal(L.moreMovementPending(wordsOnly, c), false, "a change in words doesn't block it");
  const queued = project({ videos: [c, clip("v2", "a", { parent_id: "v1", more_movement: true, status: "running" })] });
  assert.equal(L.moreMovementPending(queued, c), true);
  const finished = project({ videos: [c, clip("v2", "a", { parent_id: "v1", more_movement: true })] });
  assert.equal(L.moreMovementPending(finished, c), false);
});

// 06d: the stronger model ------------------------------------------------------------------------
const LTX25 = {
  id: "ltx25_22b", name: "LTX 2.5 22B distilled", short_name: "LTX 2.5", clip_seconds: 3, example_quality: "preview",
  qualities: { preview: { eta_seconds: 720, range_seconds: [360, 1500], timed: false },
    full: { eta_seconds: 2400, range_seconds: [1200, 3600], timed: false } },
};
test("06d: the stronger model's times are shown before, honestly", () => {
  const t = L.strongerTimes(LTX25);
  assert.match(t, /a preview about 12 min \(6 min to 25 min\)/);
  assert.match(t, /full quality about 40 min \(20 min to 1 h\)/);
  assert.match(t, /Not timed on this Mac yet/);
  const timed = { ...LTX25, qualities: { preview: { eta_seconds: 600, timed: true }, full: { eta_seconds: 3000, timed: true } } };
  assert.match(L.strongerTimes(timed), /Measured on this Mac/);
  assert.doesNotMatch(L.strongerTimes(timed), /\(/);
});

test("06d: 'Try the stronger model' comes after the quick clips and never by itself", () => {
  assert.equal(L.strongerOffer(project(), LTX25).show, false, "no clips yet: LTX-Video 2B goes first");
  const quick = project({ videos: [clip("v1", "a", { model_id: "ltxv_2b_distilled" })] });
  assert.deepEqual(L.strongerOffer(quick, LTX25), { show: true, busy: false, made: 0 });
  const running = project({ videos: [clip("v1", "a", { model_id: "ltxv_2b_distilled" }), clip("v2", "a", { model_id: "ltx25_22b", status: "running" })] });
  assert.equal(L.strongerOffer(running, LTX25).busy, true);
  const waiting = project({ videos: [clip("v1", "a", { model_id: "ltxv_2b_distilled" })] },
    { clip_rounds: [{ id: "r1", model_ids: ["ltx25_22b"], status: "active" }], pending: [{ t: "clips", round_id: "r1", image_id: "a" }] });
  assert.equal(L.strongerOffer(waiting, LTX25).busy, true, "waiting for the director counts as on its way");
  assert.equal(L.strongerOffer(quick, null), null);
});

test("06d: a long job says its stage and when it runs past its estimate", () => {
  assert.equal(L.runningText({ stage: "Decoding" }, { eta_seconds: 1200, over_estimate: false }), "Decoding · about 20 min left");
  assert.equal(L.runningText({ stage: "Decoding" }, { eta_seconds: 0, over_estimate: true, elapsed_seconds: 3900 }),
    "Decoding · Taking longer than expected (1 h 5 min so far)");
  assert.equal(L.runningText({ stage: "sampling" }, { eta_seconds: 30 }), "Less than a minute left");
  assert.equal(L.runningText({ stage: "sampling" }, null, 600), "About 10 min left");
  assert.equal(L.clipNote(clip("v", "a", { quality: "preview", motion_summary: "Walks past the camera" })),
    "Preview (first stage only) · Walks past the camera");
});

// Review of pull request 13 -------------------------------------------------------------------------
test("PR13-3: 'Make it full quality' isn't offered once a finished full-quality version exists", () => {
  const prev = clip("p1", "a", { quality: "preview", model_id: "ltx25_22b" });
  const full = (extra) => clip("f1", "a", { quality: "full", quality_of: "p1", parent_id: "p1", model_id: "ltx25_22b", ...extra });
  const withVids = (...v) => project({ images: [img("a")], videos: [prev, ...v] });
  assert.deepEqual(L.fullQualityOffer(withVids(), prev), { pending: false });
  assert.deepEqual(L.fullQualityOffer(withVids(full({ status: "running" })), prev), { pending: true });
  assert.equal(L.fullQualityOffer(withVids(full()), prev), null, "a finished one exists");
  assert.deepEqual(L.fullQualityOffer(withVids(full({ approval: "rejected" })), prev), { pending: false }, "unless it was rejected");
  assert.deepEqual(L.fullQualityOffer(withVids(full({ status: "failed" })), prev), { pending: false });
  assert.equal(L.fullQualityOffer(withVids(), clip("x", "a", { quality: "full" })), null, "only on a preview");
});

test("PR13-3: a full-quality version has its own note", () => {
  const full = clip("f1", "a", { quality: "full", quality_of: "p1", parent_id: "p1" });
  assert.equal(L.clipTakeNote(full), "Full quality");
  assert.equal(L.clipNote(full), "Full quality");
  assert.equal(L.clipTakeNote(clip("c2", "a", { parent_id: "p1" })), "New take from your change");
});

test("PR13-6: the time fallback uses the clip's quality", () => {
  const m = { avg_seconds: 2400, quality_seconds: { full: 2400, preview: 720 } };
  assert.equal(L.clipEta(m, "preview"), 720);
  assert.equal(L.clipEta(m, "full"), 2400);
  assert.equal(L.clipEta(m, null), 2400);
  assert.equal(L.clipEta({ est_seconds: 90 }, "preview"), 90, "a model without qualities");
  assert.equal(L.clipEta(null), 60);
});

// 06c ---------------------------------------------------------------------------------------------
const row = (id, eta, extra = {}) => ({ id, eta_seconds: eta, timed: false, ...extra });
const choices = { quick: [row("z", 150), row("k", 75, { timed: true }), row("j", 90)], heavy: [row("q", 900)], variations: 2 };

test("06c: the chooser runs the quick ticked models now and keeps the stronger ones for later", () => {
  const plan = L.chooserPlan(choices, ["z", "k", "q"]);
  assert.deepEqual(plan.model_ids, ["z", "k"]);
  assert.equal(plan.later, 1);
  assert.equal(plan.image_count, 4);
  assert.equal(plan.estimate_seconds, (150 + 75) * 2);
  assert.equal(plan.timed, false);
  const heavy = L.chooserPlan(choices, ["q"]);
  assert.deepEqual([heavy.model_ids, heavy.heavy_only, heavy.later, heavy.estimate_seconds], [["q"], true, 0, 1800]);
  assert.equal(L.chooserPlan(choices, []).image_count, 0, "nothing ticked: nothing to make");
  assert.equal(L.perImageText(row("z", 150)), "About 3 min per image · Not timed on this Mac yet");
  assert.equal(L.perImageText(row("k", 75, { timed: true })), "About 1 min per image · Measured on this Mac");
});

test("06c review: a first image's loading time is said, not hidden, and counted once per model", () => {
  const cold = row("z", 60, { timed: true, load_seconds: 180 });
  assert.equal(L.perImageText(cold), "About 1 min per image (the first one about 3 min more, to load the model) · Measured on this Mac");
  assert.equal(L.perImageText(row("z", 250, { timed: true, first_only: true })),
    "About 4 min per image (timed only on first images, with loading the model) · Measured on this Mac");
  const ch = { quick: [cold], heavy: [], variations: 2 };
  assert.equal(L.chooserPlan(ch, ["z"]).estimate_seconds, 60 * 2 + 180, "the load once, not per picture");
  assert.equal(L.chooserPlan({ ...ch, quick: [{ ...cold, loaded: true }] }, ["z"]).estimate_seconds, 120, "already loaded");
  assert.equal(L.strongerLine({ model: { eta_seconds: 300, timed: true, load_seconds: 120 }, image_count: 1 }),
    "About 5 min per image (the first one about 2 min more, to load the model)");
});

test("06c: the chooser comes before the first images and nothing starts by itself", async () => {
  let cur = project({}, { concept_id: null, shots: [], concepts: [] });
  const calls = [];
  const server = async (m, path, body) => {
    calls.push([path, body]);
    if (path.endsWith("/concepts/custom")) cur = { ...cur, concepts: [{ id: "k9" }] };
    else if (path.endsWith("/select")) cur = { ...cur, concept_id: "k9", shots: project().shots };
    else cur = { ...cur, busy: { action: "image_prompts" } };
    return cur;
  };
  const out = await L.runBootstrap(cur, { send: server, models: null });
  assert.deepEqual(calls.map((c) => c[0]), ["/api/projects/p1/concepts/custom", "/api/projects/p1/concepts/k9/select"]);
  assert.equal(out.stuck, null);
  assert.equal(L.setupAction(out.p), "models");
  calls.length = 0;
  await L.runBootstrap(out.p, { send: server, models: ["z", "k"] });
  assert.deepEqual(calls, [["/api/projects/p1/shots/s1/images", { models: ["z", "k"], remember: true }]]);
});

const offer = (extra = {}) => ({ stage: "done", approved: 0, finished: 4, verdict: null,
  fixes: { model_ids: ["z"], names: ["Z"], image_count: 2, estimate_seconds: 300 },
  stronger: { state: "offer", model: { id: "q", name: "Qwen-Image 2512", eta_seconds: 300, timed: false }, image_count: 4, estimate_seconds: 1200 },
  ...extra });

test("06c: after a round, one notice: fixes when the review finds nothing good enough, else the stronger model", () => {
  const bad = L.imageOffer(offer({ verdict: { good_enough: false, flaw: "The fingers don’t wrap around the cup." } }));
  assert.equal(bad.kind, "fixes");
  assert.match(bad.flaw, /fingers/);
  assert.equal(L.imageOffer(offer({ verdict: { good_enough: true } })).kind, "stronger");
  assert.equal(L.imageOffer(offer()).kind, "stronger");
  assert.equal(L.imageOffer(offer({ approved: 1 })), null, "an approved image: no offer");
  assert.equal(L.imageOffer(offer({ stage: "making" })), null, "images still on their way");
  assert.equal(L.imageOffer(offer({ finished: 0 })), null);
  assert.equal(L.imageOffer(offer({ stage: "choose" })), null);
  assert.equal(L.imageOffer(offer({ stronger: { state: "busy" } })).kind, "busy");
  assert.equal(L.imageOffer(offer({ stronger: { state: "add", add: { name: "Qwen", download_gb: 40 } } })).kind, "add");
  assert.equal(L.imageOffer(offer({ stronger: { state: "none" } })), null);
  assert.equal(L.strongerLine(offer().stronger), "About 5 min per image, 20 min in total (not timed on this Mac yet)");
});

test("06c review: the Images screen shows the hero shot, even after shots are moved", () => {
  const a = { id: "a", images: [] }, b = { id: "b", images: [{ id: "i1" }] };
  assert.equal(L.heroShot({ hero_shot_id: "b", shots: [a, b] }), b);
  assert.equal(L.heroShot({ shots: [a, b] }), a, "older projects: the first shot");
  assert.equal(L.heroShot({ hero_shot_id: "gone", shots: [a, b] }), a);
  assert.equal(L.heroShot(null), null);
  assert.equal(L.needsSetup({ hero_shot_id: "b", shots: [a, b] }), false, "the hero has images: no chooser again");
});

test("scene review: one plain line per thing that doesn't match (06f)", () => {
  const lines = L.sceneCheckLines({ things: [
    { name: "The drinker", matches: true, problem: null },
    { name: "The bottle", matches: false, problem: "The label is green, not cream." }] });
  assert.deepEqual(lines, ["The bottle: The label is green, not cream."]);
  assert.deepEqual(L.sceneCheckLines(null), []);
});

// Review of c79d5dc (task 06f) -------------------------------------------------------------------------
test("06f: the bottom bar never says every thing has a picture while reading or after reading failed", () => {
  for (const status of ["planning", "unread"]) {
    const s = L.thingsSummary({ status, items: [] });
    assert.equal(s.make, null, status);
    assert.doesNotMatch(s.text, /Every thing has a picture/, status);
  }
  assert.doesNotMatch(L.thingsSummary({ status: "pictures", items: [] }).text, /Every thing/, "an empty list isn't done");
  assert.equal(L.thingsSummary({ status: "planned", items: [{ id: "a" }, { id: "b" }] }).make, "pictures");
  const half = L.thingsSummary({ status: "pictures", items: [{ id: "a", approved_id: "x" }, { id: "b" }] });
  assert.equal(half.text, "1 of 2 chosen");
  assert.ok(!half.ready);
  const all = L.thingsSummary({ status: "pictures", items: [{ id: "a", approved_id: "x" }, { id: "b", approved_id: "y" }] });
  assert.equal(all.text, "Every thing has a picture.");
  assert.ok(all.ready);
});

test("06f: the Claude API director is called Claude", () => {
  assert.equal(L.directorLabel("claude"), "Claude");
  assert.equal(L.directorLabel("claude_cli"), "Claude");
  assert.equal(L.directorLabel("codex_cli"), "ChatGPT");
  assert.equal(L.directorLabel("offline"), "The director");
  assert.equal(L.directorLabel(undefined), "The director");
});

test("06f: Ask for a change sends the words as feedback, never a longer prompt", () => {
  assert.deepEqual(L.changeRequestBody("  make the label green "), { feedback: "make the label green" });
  assert.ok(!("prompt" in L.changeRequestBody("x")));
});

test("06f: the estimate is the server's count for the ticked models", () => {
  const plan = { picture_count: 4, estimate_seconds: 300, model_ids: ["a", "b"] };
  assert.deepEqual(L.thingEstimate(plan, 2, 3), { n: 4, seconds: 300, waiting: false, model_ids: ["a", "b"] });
  assert.equal(L.thingEstimate(null, 2, 3).waiting, true, "no guess before the server answers");
  assert.equal(L.thingEstimate(plan, 2, 0).n, 0, "nothing ticked");
  assert.equal(L.thingEstimate(plan, 0, 3).n, 0, "every thing has a photo");
  assert.equal(L.thingEstimate(plan, 2, null).n, 4, "chooser not loaded: the server's default models");
});

// 06g · choosing models, and ComfyUI being off ------------------------------------------------------
test("06g 4: a failed plan shows its reason, keeps Make pictures usable, and is asked again with backoff", () => {
  const f = L.thingEstimate({ error: "The studio didn’t answer." }, 2, null);
  assert.equal(f.waiting, false, "never stuck on Working out the time…");
  assert.equal(f.error, "The studio didn’t answer.");
  assert.equal(L.thingEstimate(null, 2, null).waiting, true, "before any answer it still waits");
  const delays = [1, 2, 3, 4, 5, 6, 7].map(L.retryDelay);
  assert.deepEqual(delays.slice(0, 4), [2000, 4000, 8000, 16000], "doubles after each failure");
  assert.ok(delays.every((d, i) => i === 0 || d >= delays[i - 1]));
  assert.equal(L.retryDelay(20), 60000, "at most a minute");
  assert.equal(L.retryDelay(0), 2000);
});

test("06g 4: the images view asks for the plan through the backoff, never on every update", () => {
  const src = require("node:fs").readFileSync(path.join(__dirname, "..", "..", "studio", "static", "app.js"), "utf8");
  const view = src.slice(src.indexOf("function planFor("), src.indexOf("function thingModelRow("));
  assert.match(view, /Logic\.retryDelay\(e\.failures\)/);
  assert.match(view, /if \(e\.data \|\| e\.inflight \|\| e\.timer\) return e;/, "no second request while one waits");
  assert.doesNotMatch(view, /thingKey = null/);
  assert.match(view, /Couldn’t work out the time/);
});

test("06g 7: the models line names every chosen model with the count and time", () => {
  const plan = { models: [{ name: "Z-Image Turbo" }, { name: "FLUX.2 klein" }, { name: "Qwen-Image 2512" }],
    picture_count: 6, estimate_seconds: 1800, chosen_by: "you" };
  assert.equal(L.thingModelsLine(plan), "With Z-Image Turbo, FLUX.2 klein and Qwen-Image 2512: 6 pictures · about 30 min on this Mac");
  assert.match(L.thingModelsLine({ ...plan, models: plan.models.slice(0, 2), chosen_by: "default", picture_count: 1 }),
    /^With Z-Image Turbo and FLUX\.2 klein \(two quick models; tick others to change\): 1 picture ·/);
  assert.equal(L.thingModelsLine({ error: "x" }), "");
  assert.equal(L.joinNames(["A"]), "A");
  assert.equal(L.joinNames([]), "");
});

test("06g 1: ComfyUI off says so while this video's work waits, and not once it answers", () => {
  const p = project({ images: [img("a", { status: "queued", waiting_for_comfy: true }), img("b")] });
  const off = { comfyui: { ok: false, checked: true, message: "x", waiting: 1 } };
  assert.deepEqual(L.comfyOff(off, p), { message: L.COMFY_OFF, waiting: 1 });
  assert.match(L.COMFY_OFF, /^ComfyUI isn’t running\. Open it, and this carries on by itself\.$/);
  assert.equal(L.comfyOff({ comfyui: { ok: true, checked: true } }, p), null, "it answers: no notice");
  assert.equal(L.comfyOff(off, project({ images: [img("b")] })), null, "nothing of this video waits");
  const things = project({}, { things: { status: "pictures", items: [], images: [img("t", { status: "queued" })] } });
  assert.equal(L.comfyOff(off, things).waiting, 1, "pictures of things count too");
  assert.equal(L.comfyOff(null, p).waiting, 1, "queue not loaded yet: the marks on the pictures say so");
});

test("06g 6: a failed picture's card keeps the Terminal command apart", () => {
  const c = { status: "failed", error: "FLUX.1 schnell isn't installed. Nothing was downloaded. To get it: python3 scripts/download_models.py --models flux_schnell.",
    error_short: "FLUX.1 schnell isn't installed. Nothing was downloaded.", fix_command: "python3 scripts/download_models.py --models flux_schnell" };
  const out = L.failedCardText(c);
  assert.equal(out.text, "FLUX.1 schnell isn't installed. Nothing was downloaded.");
  assert.equal(out.command, "python3 scripts/download_models.py --models flux_schnell");
  assert.doesNotMatch(out.text, /python3/);
  assert.deepEqual(L.failedCardText({ status: "failed", error: "" }), { text: "Something went wrong making this picture.", command: null });
});

// 06b · Connect your AI ----------------------------------------------------------------------------
const prog = (id, state, extra = {}) => ({ id, name: id === "claude" ? "Claude" : "ChatGPT", program: id === "claude" ? "Claude Code" : "Codex",
  provider: id === "claude" ? "claude_cli" : "codex_cli", state, ready: state === "ready", plan: null, signin: null, ...extra });
const ai = (claude, chatgpt, setting = "auto", inUse = "offline") => ({ programs: { claude, chatgpt }, order: ["claude", "chatgpt"],
  director: { setting, in_use: inUse } });

test("06b: a notice about a director not installed, signed out or offline offers the panel", () => {
  assert.ok(L.connectNeeded("not_installed", ""));
  assert.ok(L.connectNeeded("not_signed_in", ""));
  assert.ok(L.connectNeeded("offline", ""));
  assert.ok(L.connectNeeded(null, "Claude isn’t signed in on this Mac. Open Terminal, run claude and sign in…"));
  assert.ok(L.connectNeeded(undefined, "The Claude CLI isn't installed any more where it was found."));
  assert.ok(!L.connectNeeded("plan_limit", "Your Claude plan's usage limit is reached for now."));
  assert.ok(!L.connectNeeded(null, "Your Mac ran out of memory."));
});

test("06b: the top bar says who plans the videos, with the plan", () => {
  assert.equal(L.aiButton(null).long, "Connect your AI");
  assert.equal(L.aiButton(ai(prog("claude", "signed_out"), prog("chatgpt", "not_installed"))).state, "none");
  const b = L.aiButton(ai(prog("claude", "ready", { plan: "Pro" }), prog("chatgpt", "signed_out"), "auto", "claude_cli"));
  assert.deepEqual([b.state, b.long, b.short], ["ready", "Claude · Pro", "Claude"]);
  assert.equal(L.aiButton(ai(prog("claude", "signed_out"), prog("chatgpt", "ready"), "auto", "codex_cli")).long, "ChatGPT");
});

test("06b: the line under the choice says who plans, and what to do when they can't", () => {
  assert.ok(L.aiNowLine(ai(prog("claude", "signed_out"), prog("chatgpt", "signed_out"))).warn);
  assert.match(L.aiNowLine(ai(prog("claude", "ready"), prog("chatgpt", "signed_out"), "auto", "claude_cli")).text, /^Claude plans your videos/);
  const n = L.aiNowLine(ai(prog("claude", "not_installed"), prog("chatgpt", "ready"), "claude_cli", "claude_cli"));
  assert.deepEqual([n.text, n.warn], ["Claude isn’t ready yet: install it below.", true]);
  assert.match(L.aiNowLine(ai(prog("claude", "ready"), prog("chatgpt", "ready"), "offline", "offline")).text, /offline templates/);
});

test("06b: each card state has its words, and a finished sign-in shows only when it didn't sign in", () => {
  assert.equal(L.aiCardText(prog("claude", "signing_in")).line, "Finish signing in in your browser.");
  assert.equal(L.aiCardText(prog("claude", "ready", { plan: "Max" })).line, "Connected with your Max plan.");
  assert.equal(L.aiCardText(prog("chatgpt", "ready")).line, "Connected with your plan.");
  assert.equal(L.aiCardText(prog("chatgpt", "signed_out")).tone, "next");
  assert.equal(L.aiCardText(prog("chatgpt", "wrong_login")).tone, "error");
  assert.equal(L.aiSignInResult(prog("claude", "ready", { signin: { status: "done" } })), null);
  assert.equal(L.aiSignInResult(prog("claude", "signed_out", { signin: { status: "running" } })), null);
  const r = L.aiSignInResult(prog("claude", "signed_out", { signin: { status: "failed", message: "It stopped." } }));
  assert.deepEqual(r, { text: "It stopped.", error: true, terminal: true });
  assert.equal(L.aiSignInResult(prog("claude", "signed_out", { signin: { status: "cancelled", message: "x" } })).error, false);
});

test("06b review: quick checks while signing in or Terminal is watched, also with the panel closed", () => {
  const progs = (...states) => ({ programs: Object.fromEntries(states.map((s, i) => [`p${i}`, typeof s === "string" ? { state: s } : s])) });
  // Panel closed: quick only while a sign-in runs or Terminal is watched, else the minute's check.
  assert.equal(L.aiPollDelay(progs("signing_in", "ready"), 0), 2000);
  assert.equal(L.aiPollDelay(progs({ state: "signed_out", terminal_watch: true }, "ready"), 0), 2000);
  assert.equal(L.aiPollDelay(progs("signed_out", "ready"), 0), null);
  assert.equal(L.aiPollDelay(progs("not_installed"), 0), null, "installing is watched by the open panel only");
  assert.equal(L.aiPollDelay(null, 0), null);
  // Panel open: as before.
  assert.equal(L.aiPollDelay(progs("signing_in"), 1), 2000);
  assert.equal(L.aiPollDelay(progs("not_installed", "ready"), 1), 2000);
  assert.equal(L.aiPollDelay(progs("checking"), 1), 2000);
  assert.equal(L.aiPollDelay(null, 1), 2000);
  assert.equal(L.aiPollDelay(progs("ready", "signed_out"), 1), 8000);
});

test("PR 17 review 1: a ticked model that isn't installed says missing in the models line", () => {
  const plan = { models: [{ name: "FLUX.1 schnell", missing: true }, { name: "Z-Image Turbo", missing: false }],
    missing: ["FLUX.1 schnell"], picture_count: 4, estimate_seconds: 120, chosen_by: "you" };
  assert.match(L.thingModelsLine(plan), /^With FLUX\.1 schnell \(missing\) and Z-Image Turbo: 4 pictures/);
  // An older answer with only the plan's "missing" list.
  assert.match(L.thingModelsLine({ ...plan, models: [{ name: "FLUX.1 schnell" }] }), /^With FLUX\.1 schnell \(missing\):/);
});
