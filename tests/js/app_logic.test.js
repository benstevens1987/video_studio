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
  assert.equal(L.clipToReconcile(shot, new Set(), new Set(["v1"])), null);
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
  assert.equal(L.newConceptId(["k1", "k2"], [{ id: "k1" }, { id: "k2" }, { id: "k3" }]), "k3");
  assert.equal(L.newConceptId(["k1"], [{ id: "k1" }]), null);
});
