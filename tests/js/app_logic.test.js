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
  assert.equal(L.setupAction(fresh), "start");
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
