# Video Studio API

Base URL: `http://127.0.0.1:8000`. All bodies are JSON unless noted. Errors return
`{"error": "human readable message"}` with status 400 (bad input), 403 (a route that starts a program,
not sent by the studio's own page: see "Connect your AI"), 404 (unknown id) or 502 (director / ComfyUI failure). Show `error` to the user as-is; it's written for them.
404 means only that the project, shot, candidate or reference doesn't exist; any other fault inside the
studio is a 500 ("Something went wrong inside the studio"), with its traceback in the server's log.
Connections are kept alive (HTTP/1.1): the server reads every request's body before it answers, even
on routes that ignore it, so the next request on the same connection is never misread.

Slow work is **asynchronous**. Endpoints marked *async* return `202` with the current
project immediately. Then either:
- `project.busy` is set (`{action, message, started_at}`) while the **director** (Claude) thinks,
  and clears when done. If it failed, `project.last_error` is `{action, message, at}`.
- new **candidates** appear with `status: "queued"` and move through `running` to `done`,
  `failed` or `cancelled`, with `progress` (0–1) and `stage` text along the way.

Live updates: open `GET /api/events` (Server-Sent Events). It sends `event: change` with
`data: {"seq", "project_ids": [...], "queue": <queue object>}` whenever something changes;
re-fetch the affected project(s). It sends a comment keepalive every 15 s. Reconnect with
`?after=<seq>` to avoid missing events.

### Kinds of video
`brief.video_type` is one of `advert`, `short_film`, `music_video`, `explainer`, `documentary`, `social`,
`other` (labels in `GET /api/presets`). The director's concepts and prompts are worded for that kind:
only adverts get product hero shots, brand colours, ad copy and an end card. When `video_type` is left
out, empty or `null` on a new project, it is guessed from whole words in the description, with hyphens
treated as spaces ("short-film" matches "short film"), in this order:
1. a kind word describing an advert means `advert` ("an explainer ad", "a documentary-style commercial");
2. words that name a kind outright ("short film", "music video", "documentary", "explainer", "how to",
   "tutorial", "social clip", "social post");
3. advert words ("ad", "advert", "advertising", "commercial", "promo"), unless they are negated:
   "no ads", "ad-free", "non-commercial", "not an advert" and "without adverts" don't count;
4. a filled-in product or brand means `advert`;
5. weaker hints ("story of", "film about", "song", "lyrics", "portrait of", and platforms such as
   "TikTok" or "reels" for `social`); else `other`.

So "a documentary about a commercial fishing crew" is a documentary, "music video for my band, no ads"
is a music video, "a 15s TikTok ad for Aurora cold brew" and "an explainer ad for our app" are adverts,
"an ad-free family vlog" is `other`, "a non-commercial film about my gran" is a short film, and "the story
of our brand" with a product set stays an advert. The screens never fill in `product` from the
description; the person can change the guessed kind at any time (PATCH the brief's `video_type`).
On an update, an empty or `null` `video_type` keeps the current type. Projects saved before
video types existed, or with an empty `video_type`, load and behave as adverts.

### Shot planning
Concepts get enough shots to fill `brief.duration_seconds` at the `clip_seconds` setting:
`round(length / clip_seconds)`, where an advert's length first loses the 2.5 s end card (1–30 shots).
A 30 s short film at 3 s clips → 10 shots; a 30 s advert → 9 shots + end card. The old
`shots_per_concept` setting has been removed (it is ignored if sent or found in an old settings file).

---

## Objects

### Project
```jsonc
{
  "id": "a1b2c3d4e5f6", "name": "A short film about a lighthouse keeper",
  "created_at": "2027-01-01T16:00:00+00:00", "updated_at": "…", "version": 42,
  "stage": "brief | concepts | images_needed | generating_images | pick_image | videos_needed | generating_videos | pick_video | theme | done | finish",
  "brief": {
    "description": "A short film about a lighthouse keeper",  // the video in plain words (alias on input: "idea")
    "video_type": "short_film",       // see /api/presets video_types; inferred if left out (below)
    "duration_seconds": 30,           // 3–60, default 15; sets how many shots are planned
    "end_card": false,                // export a closing card by default (default: true only for adverts)
    "ad_copy": false,                 // UI hint: show the copy step by default (default: true only for adverts; not read by the screens yet)
    "tone": "cinematic", "style_notes": "…", "avoid": "…",
    "platform": "youtube", "aspect_ratio": "16:9",
    // Advert fields: optional, only used when video_type is "advert".
    "product": "", "audience": "", "message": "key message",
    "brand": {"name": "", "tagline": "", "cta": "", "colors": ["#0B3D2E"], "logo_reference_id": null},
    "reference_ids": ["…"]            // ids from /api/references
  },
  "concepts": [Concept], "concept_id": "… | null",
  "shots": [Shot],
  "copy": AdCopy | null,
  "exports": [Export],
  "busy": {"action": "concepts", "message": "Developing creative concepts", "started_at": "…"} | null,
  "last_error": {"action": "image_prompts", "message": "…", "at": "…",
                 "image_id": "… (video_prompts of a clip round: the image it was for)",
                 "round_id": "…", "candidate_id": "… (refine: the image or clip the change was for)",
                 "reason": "budget | plan_limit | not_signed_in | not_installed | checking | offline | timeout | bad_answer | busy | too_old | model_unsupported | cli_error",
                 // budget: the monthly budget stopped the call before it was sent (API director only);
                 // the others come from the CLI directors (see "The director through the Claude CLI" and
                 // "ChatGPT as the director through the Codex CLI"); busy / timeout / offline also from the API director
                 "provider": "claude_cli | codex_cli | claude",   // which director failed
                 "resets_at": 1798902000} | null,   // plan_limit: when the Claude plan's limit resets (Unix s), if known
  "pending": [PendingItem],         // director work waiting its turn (clip rounds, change requests)
  "clip_rounds": [ClipRound],       // example-clip rounds from approved images, oldest first
  "exploration": Exploration,       // computed on GET: the exploration round on the hero shot
  "theme": Theme | null,            // the theme of the whole video (below); null until it is asked for
  "theme_required": true,           // false only for projects saved before the theme step with work on later shots
  "build": Build | null,            // making the rest of the video from the approved theme (below); null until started
  "activity": [{"at": "…", "text": "Queued 5 images across 5 models."}],   // newest last, max 200
  "director_usage": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "calls": 0,
                     "unpriced_calls": 0,    // calls on a model with no known price: counted, never priced
                     "plan_calls": 0},       // calls on the person's Claude or ChatGPT plan (the CLI directors)
  "director_provider": "claude_cli | codex_cli | null",   // the CLI director this video uses; with the setting
                                    // auto it is kept (see "A video keeps its director"); POST …/director changes it
  "options": {"image_models": null, "video_models": null}
}
```
`stage` is the project's overall stage, derived from the **first (hero) shot** until every
shot has a chosen clip (`finish`). A hero shot with example clips from a clip round is at
`generating_videos` / `pick_video` even without a chosen image. Once the hero shot has an approved
image **and** an approved clip, the stage is `theme` until the theme is approved (and again whenever
the approved theme changes); then it goes on as before.

Projects saved before approvals existed open as before: `pending` and `clip_rounds` start empty, and a
candidate with `favorite: true` reads as `approval: "approved"`. Projects saved before the theme step open
with `theme: null`; if their later shots already had images or clips they get `theme_required: false` and
carry on as before, otherwise they agree a theme like a new video.

### Exploration round (approve several images, clips from all of them)
The exploration round works on the **hero (first) shot**, before the full shot list:
1. `POST /api/projects/<id>/explore` makes images of the idea from several image models (the installed
   ones by default; on Ben's Mac Juggernaut XL and RealVisXL).
2. Approve as many as you like (`…/candidates/<cid>/approve`); reject others (`…/reject`).
3. `GET /api/projects/<id>/clips/plan` says how many 3-second example clips that makes, with which
   video models, and how long it should take. Show it before starting: jobs run **one at a time** on the Mac.
4. `POST /api/projects/<id>/clips` starts a clip round. The **server** owns it: the director writes
   motion prompts against each approved image in turn (whenever it's free), then the clips join the
   GPU queue. It carries on after a reload, with the page closed, and after a server restart.
5. Approve one or more clips, reject others, and ask for changes in words (`…/changes`).

Clips are spread across the installed video models: models take turns over the whole round. When a
model is used again for the same image (e.g. only LTX-Video 2B is installed), one director call writes
every take of that image: a clearly different movement each (e.g. take 0 walks past the camera, take 1
turns and trots away as the camera follows), each a complete prompt, with `take` (0, 1, …) and
`motion_summary` (a few words on what it does, shown on the clip). Takes the director leaves out or
repeats word for word come from the offline director's movements. Motion prompts describe the main
action of the idea, visibly under way within the first second and carried through the clip, with a
camera move that fits; negative prompts never ban movement ("fast motion", "camera shake"… are taken
out) unless the person asked for a still scene.

**The check after each clip.** When a clip finishes, the studio measures how much it moves (ffmpeg,
small grey frames sampled across the clip; 0-255) and saves `motion_check` on it. Below
`still_clip_below` (default 4; Ben's nearly still LTX clips measured about 1.5, a walking fox about 48)
it is `barely_moves`; two takes from the same image closer than `alike_clips_below` (default 4) list
each other in `alike`. It is only a label: nothing is redone by itself. The screen shows "Barely moves"
and a "Try again with more movement" button (`POST …/changes {more_movement: true}`). A still scene the
person asked for ("a still scene", "static shot", "stands still", a `motion` reference note "locked-off"…)
is never marked (`still_wanted: true`). Without ffmpeg there is no `motion_check`.

```jsonc
// PendingItem: waits until the director is free, then runs; removed when its director call ends
{"id": "…", "t": "clips", "image_id": "…", "round_id": "…", "created_at": "…", "running": false}
{"id": "…", "t": "changes", "candidate_id": "…", "text": "slower, less shake", "created_at": "…", "running": true}
{"id": "…", "t": "theme", "text": "more fog at sea | null", "base_version": 2, "created_at": "…", "running": false}

// ClipRound (stored)
{"id": "…", "shot_id": "…", "created_at": "…", "status": "active | cancelled",
 "image_ids": ["…", "…"], "clips_per_image": 2, "model_ids": ["ltxv_2b_distilled"],
 "slots": [{"image_id": "…", "model_id": "ltxv_2b_distilled", "take": 0}],   // which model makes each clip
 "clip_count": 4, "estimate_seconds": 360, "finishes_in_seconds": 420,       // as planned when it started
 "candidate_ids": ["…"],                                                      // clips queued so far
 "failures": {"<image_id>": {"message": "…", "at": "…"}}}                     // director failures per image

// Exploration (computed, read-only)
{"shot_id": "…", "approved_image_ids": ["…"], "approved_clip_ids": ["…"], "rejected_ids": ["…"],
 "pending": [PendingItem], "clips_waiting": 1,          // images still waiting for their motion prompts
 "clip_rounds": [{…ClipRound, "status": "planning | making | done | failed | cancelled",
                  "images_waiting": ["…"],
                  "failed_images": [{"image_id": "…", "message": "…", "at": "…"}],  // director failed for these "clips_made": 2, "clips_left": 2,
                  "clips": {"queued": 1, "running": 1, "done": 0, "failed": 0, "cancelled": 0}}]}
// status "failed": the director failed for every image of the round, so it made no clips. A failure
// stays on its round (a later image's director call clears last_error) until clips are asked for that
// image again.
```

```jsonc
// GET /api/projects/<id>/clips/plan
{"shot_id": "…", "image_ids": ["…", "…"], "skipped_image_ids": [],   // asked for, but clips already on their way
 "clips_per_image": 2, "clip_count": 4, "clip_seconds": 3.0,
 "models": [{"id": "ltxv_2b_distilled", "name": "LTX-Video 2B distilled", "clips": 4, "eta_seconds": 90}],
 "estimate_seconds": 360,          // the clips themselves, one after another
 "queue_ahead_seconds": 60,        // work already in the queue (any video) that runs first
 "finishes_in_seconds": 420,       // estimate + queue ahead: "about 7 min on this Mac"
 "one_at_a_time": true, "slots": [{"image_id": "…", "model_id": "…", "take": 0}]}
```
With a heavy model (`?models=ltx25_22b&quality=preview|full`) the plan also says `"heavy": true`, `"quality":
"preview"` (default: the model's `example_quality`), 1 clip per image unless asked, and each model row adds
`"tier": "heavy"`, `"quality"`, `"timed": false` (no run measured on this Mac yet), `"range_seconds": [360, 1500]`
(only while not timed), `"license"` and `"min_free_gb"`. The UI shows this time before it starts anything heavy.
A round that names no models never uses a heavy one (see `studio/tiers.py`).

### Concept
```jsonc
{"id": "…", "title": "Hero on a pedestal", "logline": "…", "visual_style": "…",
 "palette": ["warm white", "#0B3D2E"], "mood": "…", "setting": "…", "why_it_works": "…",
 "idea": "… (the idea for the images, one or two sentences)",
 "shots": [{"description": "…", "camera": "slow push-in"}],
 "look": Look | null,            // the look in force (see below); null until it is planned
 "look_history": [Look]}         // looks it replaced, oldest first (max 20); may be missing
```
`visual_style`, `palette`, `mood`, `setting` and `idea` always hold the look in force: every director
prompt (image, review, motion, refine, copy) reads them, and leaves out any that are empty.

### Look (the plan for the images)
```jsonc
{"visual_style": "moody 35mm film still, storm light", "palette": ["slate", "lamp amber", "sea green"],
 "mood": "lonely but hopeful", "setting": "a lighthouse on a rocky island",
 "idea": "The keeper's small world, then the bottle that opens it.",
 "stage": "start | theme",       // start: planned from the description before the first images
                                 // theme: agreed after the first clips (task 04; replaces the start look)
 "source": "claude | offline | clips | user", "model": "claude-opus-5 | null", "note": "… | null",
 "at": "…", "version": 1}        // +1 each time a new look replaces it
```
**How a video gets its look.** A new video's first concept is the description alone (the screens send
`concepts/custom` with just a title and logline; `explore` does the same). When its first image round
starts without prompts, the director plans the look **in the same call** as the image prompts, so the
plan costs no extra call (`busy.message` "Planning the look and writing image prompts"; `busy.action`
stays `image_prompts`). Fields the person filled in on the concept are kept; any gap the director leaves
is filled from the brief (tone, style notes, colours) and a template for the kind of video, so no prompt
ever has an empty piece. The offline director plans the same way, for free. Concepts from
`POST …/concepts` already have a full look (`stage: "start"`, their logline as the `idea`), so they are
not planned again. Later rounds reuse the look. Task 04 can replace it with
`projects.apply_look(concept, look, stage="theme", source="clips")`, which keeps the old one in
`look_history`. The theme step (below) does exactly that.

### Theme (agreed after the images and example clips)
When the person has approved images and example clips on the hero shot, the director proposes the
**theme of the whole video** from the idea and the approved work (up to 4 approved stills and the middle
frames of up to 4 approved clips are shown to it). The person edits any part, asks for changes in words,
or approves it. **Approving is only ever the person's step**: nothing approves a theme by itself.
1. `POST /api/projects/<id>/theme` asks for it. It waits in `pending` (`t: "theme"`) until the director is
   free, and the **server** keeps it: it carries on after a reload, with the page closed and after a restart.
2. `PATCH /api/projects/<id>/theme` edits any field. `POST …/theme/changes {text}` asks for a revision.
3. `POST …/theme/approve` approves it. The approved version is saved in `theme.approved`.
4. Change it later (edit or revision) and `status` becomes `needs_approval` until it is approved again.

Until the theme is approved, making the rest of the video is refused (400, "Approve the theme first…"):
`…/shots/<sid>/images` and `…/shots/<sid>/videos` for any shot after the hero shot. The hero shot and the
exploration round keep working. Everything already approved stays approved.

The hero shot is remembered by id (`project.hero_shot_id`; projects saved before it use their first shot).
Until the theme is approved (when `theme_required`), `PATCH …/shots/<sid> {index}` that would move the hero
shot off index 0 or move another shot to index 0 is refused (400); later shots can still be reordered among
themselves. After approval, shots may be reordered freely and the hero shot stays the one with that id.
`DELETE` of the hero shot is refused (400) before **and after** approval once it has images or clips or a
theme exists: the theme and the rest of the video are made from its approved work.

**Every shot after the hero shot follows the approved theme.** Their image prompts, motion prompts, reviews
and prompt rewrites get the look **as approved** (`theme.approved.theme`), plus its `lighting`,
`camera_style` and `recurring` people or objects, with the Claude director and the offline one alike. An
edit made after approval is not used until it is approved too. The hero shot keeps the concept's look.

The theme's look is **the concept's look in force** (`visual_style`, `palette`, `mood`, `setting`, `idea`,
set with `apply_look(stage="theme")`, the earlier look kept in `look_history`), so every prompt follows it
and there is one place for the look. `project.theme` shows those fields next to its own.

```jsonc
// Theme (GET /api/projects/<id> → theme)
{"status": "none | writing | failed | proposed | approved | needs_approval | needs_proposal",
 "version": 3,                     // +1 each time the director or the person changes it
 "visual_style": "…", "palette": ["slate", "lamp amber"], "mood": "…", "setting": "…", "idea": "…",  // the look in force
 "lighting": "lamp light against storm blue", "camera_style": "slow push-ins, patient handheld",
 "recurring": [{"name": "the keeper", "description": "grey beard, yellow oilskin"}],   // people or objects in several shots
 "image_model": "juggernaut_xl", "video_model": "ltxv_2b_distilled",   // installed models only (null when none is)
 "model_choices": {"image": [{"id": "juggernaut_xl", "name": "Juggernaut XL", "approved": 1}], "video": […]},
                                   // what may be chosen: installed models, those with approved work first
 "shots": [{"description": "…", "camera": "…"}],   // the full shot list for brief.duration_seconds; shot 1 is the hero shot
 "note": "Kept the storm light of the approved clip.", "source": "claude | offline", "model": "claude-opus-5 | null",
 "proposed_at": "…", "edited_at": "… | null",
 "edited": {"mood": 3},            // fields the person changed, and at which version
 "requests": [{"text": "more fog at sea", "at": "…"}],   // changes asked for in words, newest last
 "error": {"message": "…", "text": "more fog at sea" | null, "at": "…"} | null,
                                   // the last failure for the theme: a director failure, or a waiting
                                   // request that could no longer start; text = the person's words, if any
 "concept_id": "…",                // the concept this theme was written for
 "needs_proposal": false,          // true after another concept was chosen
 "approved": {"version": 2, "look_version": 4, "concept_id": "…", "at": "…",
              "theme": {…every field above as approved…}} | null,
 "look_version": 4, "writing": false, "pending": [PendingItem]}
```
`status`: `writing` while a theme item waits or runs; `failed` when the first proposal failed (ask again);
`proposed` = waiting for the person; `approved`; `needs_approval` = changed after approval;
`needs_proposal` = another concept was chosen since it was written: its approval is withdrawn, editing,
revising and approving it are refused (400), and `POST …/theme` asks for a new theme for the chosen concept
(switching back to the earlier concept needs a new proposal too).

Approving checks again that the hero shot still has an approved, finished image **and** clip, and that the
theme belongs to the chosen concept; otherwise it is refused (400) with the reason. A waiting theme request
that can no longer start (say the approved clip was withdrawn meanwhile) is not dropped silently: the
activity log says so and `theme.error` keeps the message and the person's words (`text`). Approving saves the version, makes its shot list the video's shots and sets
`options.image_models` / `options.video_models` to the theme's models. The shot list is matched **by id**:
the hero shot (`hero_shot_id`, wherever it is in the list) stands for the plan's first shot and keeps its
work and wording; the other shots, in their current order, stand for the rest of the plan; a shot with
images or clips stays as it is, an empty one takes the theme's wording, empty shots beyond the plan go and
missing ones are added at the end. Shots keep their places (a hero moved after approval stays put).

**A concept switched while the theme is written**: the director's answer is thrown away, not saved as the
new concept's theme (the activity log says so). Ask for a theme for the concept now chosen.

**A change made while the director writes is kept.** Edits sent while a revision is being written win over
what the director returns for those fields (`edited` records them; the activity log says "Kept your
changes to …"). Approving while it is being written is refused (400). The free offline director writes the
theme from templates: the look in force, lighting and camera for the kind of video, the subject as the
recurring element, the models the approved work came from and a shot list starting with the hero shot; a
change in words is added to the visual style, **replacing** the wording an earlier offline revision added
(`theme.offline_change` records it). If the person edited the visual style since, their wording is kept and
the change is added to it.

### Build (the rest of the video from the approved theme)
After the theme is approved, **one action** makes every shot that has no picked clip yet, then joins all
the shots into one MP4:
1. `GET /api/projects/<id>/build/plan` — before starting: the shot count, what will be made and how long it
   should take (changes nothing).
2. `POST /api/projects/<id>/build {music_reference_id?, end_card?, denoise?, base_image_id?}` — start.
3. For each shot still to make, in order: the director writes its image prompt, the image is made, the
   director writes its motion prompt from that image, the clip is made. Then the shots are joined.
4. Watch `project.build` (or `GET …/build` for the time left). Pause, resume and cancel at any time; retry a
   failed shot; redo any single shot.

It uses the **image and video model of the approved theme** (`theme.approved.theme.image_model` /
`video_model`; 400 if one isn't installed) and the **approved version of the theme's wording** for every
shot's prompts (as for the per-shot routes; an edit made since approval is not used). Shots with a picked,
finished clip (the hero shot, and any shot made by hand) are kept as they are (`kept: true`); a shot with a
picked image but no clip only gets a clip.

**Consistency: image-to-image from the approved image.** Each new image starts from the hero shot's
approved image (the one whose clip was approved; else the first approved one; `base_image_id` picks another
approved one) and is redrawn with the shot's prompt at `denoise` (default the `shot_denoise` setting, 0.7;
0.3–1.0, lower = closer to the approved image, 1.0 = from the words only). The director also sees up to four
approved images when it writes each shot's prompt. Only core ComfyUI nodes are used (no add-ons). See the
README, "Making the rest of the video", for what this keeps and its limits.

**The server runs it.** Director turns wait in `project.pending` (`t: "build"`, `step: "image" | "clip"`,
`shot_id`, `build_id`) like clip rounds and theme requests; images and clips go through the one GPU queue,
one job at a time. It carries on with the page closed and **after a restart** (a paused build stays paused).
All image prompts are written first and each image is queued as soon as its prompt is ready; each clip
follows its image.

**A failed shot** (ComfyUI error, a job cancelled by hand, a director error) doesn't stop the others: it
gets `state: "failed"` with `failed_step` and `error`, and when the rest are done the build is
`needs_retry`. `POST …/build/shots/<sid>/retry` tries it again from the step that failed (an image that
worked is kept when only the clip failed); when it is done the video is joined.
**Redo one shot**: `POST …/build/shots/<sid>/redo {from: "image" | "clip"}` makes a new image and clip (or
only a new clip from its image) for that shot alone, then joins the video again (a new export). Its current
image and clip stay picked until the new clip is done.

**The monthly limit**: director calls go through the monthly limit as everywhere. When the limit stops a
call, the build is **paused** (`pause_reason: "budget"`) with a plain message ("Paused at shot 4 of 10: the
director's monthly limit is reached, so it wasn't asked for this shot (nothing was charged). Finished shots
are kept. Raise the monthly limit in Settings, or wait for next month, then press Resume."). No shot fails
and nothing finished is lost. `plan.director` has the estimate and whether it fits the budget.

**The plan's limit** (the Claude CLI or the Codex CLI director): every shot needs two director calls, one after the
other (its image prompt, then its motion prompt). When the plan's usage limit is reached part way, the build
is **paused** (`pause_reason: "plan_limit"`) with a plain message ("Paused at shot 4 of 10: your Claude
plan's usage limit is reached, so the director couldn't write this shot. Finished shots are kept. Press
Resume once the limit resets. (… it resets at 15:00 …)"). No shot fails and nothing finished is lost.
With ChatGPT the message names the ChatGPT plan. The same happens when the CLI is signed out, missing, too
old, can't reach Claude or ChatGPT, their servers are busy (429, overloaded), a call takes longer than the
time limit, or the chosen ChatGPT model isn't available to the account (`pause_reason: "not_signed_in" |
"not_installed" | "checking" | "too_old" | "offline" | "busy" | "timeout" | "model_unsupported"`; `checking`: a
status check of the CLI was still running, so the message says to try again in a moment): every shot would likely
fail the same way, so the build waits for Resume instead of failing every shot in turn. A shot whose call
times out twice in a row fails on its own (retry it later; an answer in between starts the count again), and
an answer that doesn't fit fails only that shot. `plan.director` says how many Claude or ChatGPT calls the build makes.

**The theme changes during the build** (an edit, a revision, another concept): the build pauses
(`pause_reason: "theme"`) until the theme is approved again and Resume is pressed. Resume then follows the
theme approved now: its image and video model, its version, and its shot list (shots it added are made
too, shots it dropped go). Finished shots are kept; a shot still on its way starts again with the new
models.

**The join**: the picked clips of every shot, in the order of `project.shots`, each held to exactly
`clip_seconds` (a shorter clip holds its last frame, a longer one is trimmed), plus the end card when on
(default `brief.end_card`; `end_card` must be `true` or `false`, anything else → 400), so the video is
`shots × clip_seconds` (+ the 2.5 s end card, `END_CARD_SECONDS`): a 30 s idea at 3 s
clips is 10 shots = 30 s. Optional music (`music_reference_id`: an uploaded audio file, or a video whose
sound is used) plays under the whole video; **music shorter than the video is followed by silence and never
cuts the video short**, longer music is cut at the end (also when a clip's length can't be read: the video
is joined first and the music is fitted to it). Needs ffmpeg (without it the build ends `failed`
with a message saying so; Resume joins again).

```jsonc
// Build (GET /api/projects/<id> → build)
{"id": "…", "status": "running | paused | joining | done | needs_retry | failed | cancelled",
 "pause_reason": "you | budget | plan_limit | not_signed_in | not_installed | checking | too_old | offline | busy | timeout | model_unsupported | theme | null",
 "message": "… | null",   // plain words for the person
 "created_at": "…", "finished_at": "… | null",
 "theme_version": 3, "image_model": "juggernaut_xl", "video_model": "ltxv_2b_distilled",
 "base_image_id": "… | null", "denoise": 0.7,          // null base = images from the words only
 "music_reference_id": "… | null", "end_card": null,   // null = brief.end_card
 "shot_seconds": 3.0, "expected_seconds": 30.0,
 "estimate": {"shot_count": 10, "shots_to_make": 9, "images_to_make": 9, "clips_to_make": 9,
              "estimate_seconds": 4611, "finishes_in_seconds": 4611},   // as planned at the start
 "export_id": "… | null",          // the finished MP4 (see exports); exports = every join of this build
 "exports": ["…"], "duration": 30.0,
 // computed on GET:
 "shots": [{"shot_id": "…", "index": 2, "description": "…",
            "state": "waiting | image_prompts | image | clip_prompts | clip | done | failed",
            "kept": false, "makes_image": true, "image_id": "… | null", "video_id": "… | null",
            "progress": 0.4,           // the image or clip being made, else null
            "error": "… | null", "failed_step": "image | clip | null", "attempts": 0,
            "can_retry": false, "can_redo": true}],
 "counts": {"kept": 1, "made": 4, "failed": 0, "in_progress": 2, "waiting": 3},
 "shot_count": 10, "fraction": 0.47}   // progress of the whole video, 0–1 (the join counts as one step)
```
`GET …/build` returns the same plus `remaining_seconds` (GPU time left, one job at a time, from measured
times once there are any). `GET /api/projects` summaries have `build_status`.

```jsonc
// GET /api/projects/<id>/build/plan?music_reference_id=&end_card=true|false&denoise=0.7
{"shot_count": 10, "shots_to_make": 9, "shots_kept": 1, "images_to_make": 9, "clips_to_make": 9,
 "shots": [{"shot_id": "…", "index": 0, "kept": true, "make_image": false, "make_clip": false}],
 "image_model": {"id": "juggernaut_xl", "name": "Juggernaut XL v9", "eta_seconds": 120, "basis": "default | measured"},
 "video_model": {"id": "ltxv_2b_distilled", "name": "LTX-Video 2B distilled", "eta_seconds": 390, "basis": "default"},
 "director_calls": 18, "estimate_seconds": 4611, "queue_ahead_seconds": 0, "finishes_in_seconds": 4611,
 "one_at_a_time": true, "clip_seconds": 3.0, "end_card": false, "video_seconds": 30.0, "requested_seconds": 30,
 "consistency": {"method": "image_to_image | text", "base_image_id": "…", "denoise": 0.7, "approved_images_shown": 2},
 "music_reference_id": null,
 "director": {"provider": "offline | claude_cli | claude", "cost_usd": 0.0, "calls": 18,
              "plan": false,               // true: the Claude CLI on your plan (calls and tokens, no money)
              "input_tokens": 0, "output_tokens": 0,
              "message": "The offline director is free: this costs nothing.", "fits_budget": true},
 "message": "9 images and 9 clips to make for 10 shots, one job at a time: about 77 min."}
```
The time is the GPU work (images × the image model's time + clips × the video model's time, one job at a
time), plus the first director call and the join, plus whatever is already queued. Each model's time is
the average of its real runs on this Mac once there are any (`basis: "measured"`), else the built-in time
(`basis: "default"`; measured on an M1 Max: Juggernaut XL 2 min per 1344×768 image, LTX-Video 2B 6.5 min
per 3 s clip). A 30 s video is well over an hour.

### Shot
```jsonc
{"id": "…", "index": 0, "description": "…", "camera": "…",
 "stage": "images_needed | generating_images | pick_image | videos_needed | generating_videos | pick_video | done",
 "image_prompts": {"<model_id>": {"prompt": "…", "negative_prompt": "…"}},
 "video_prompts": {"<model_id>": {"prompt": "…", "negative_prompt": "…", "motion_intensity": "low|medium|high"}},
 "images": [Candidate], "videos": [Candidate],
 "chosen_image_id": "… | null", "chosen_video_id": "… | null",
 "image_review": {"pick_id": "…", "summary": "…", "at": "…"} | null,
 "video_review": {…} | null}
```

### Candidate (one generated image or clip)
```jsonc
{"id": "…", "kind": "image | video", "model_id": "flux_schnell",   // "upload" = the user's own photo
 "prompt": "…", "negative_prompt": "…", "seed": 123456,
 "status": "queued | running | done | failed | cancelled", "progress": 0.42,
 "stage": "queued | starting | loading models | sampling | decoding | done | failed | cancelled | cancelling",
 "error": "… | null",
 "file_url": "/projects/<pid>/assets/<cid>.png | null",   // add ?download=1 to download
 "media_type": "image/png | video/mp4 | image/gif",        // demo-mode clips are GIFs: render with <img>
 "width": 1344, "height": 768, "duration": 3.04, "fps": 24,
 "created_at": "…", "started_at": "…", "finished_at": "…", "elapsed_seconds": 71.3,
 "review": {"score": 8, "strengths": "…", "issues": "…", "pick": true} | null,   // from the director
 "approval": "approved | rejected | null",   // several may be approved; rejected ones are kept but left out of new rounds
 "favorite": false,                         // = approval == "approved" (kept for older screens)
 "source": "generated | upload", "parent_id": "… | null",
 "upscale_of": "… (only on upscaled images)", "source_image_id": "… (videos: the still they animate)",
 "motion_intensity": "medium (videos)", "init_reference_id": "… | null", "denoise": 0.65,
 "round_id": "… (clips from a clip round)", "take": 0, "motion_summary": "Walks past the camera (videos)",
 "motion_variant": "directed | calm | lively | steady (older clips only)",
 "motion_check": {"movement": 1.5, "first_to_last": 1.5, "still_below": 4.0, "still_wanted": false,
                  "barely_moves": true, "alike": ["<other take id>"]} | null,   // videos; see "The check after each clip"
 "more_movement": true,              // a new take asked for with "Try again with more movement"
 "params": {"strength": 0.6, "img_compression": 35},       // a clip's own LTX-Video values (real_test.py --sweep)
 "params_used": {"strength": 1.0, "img_compression": 0},   // what the workflow used (LTX-Video)
 "params_note": "ComfyUI has no LTXVPreprocess node, so the start image wasn't compressed.",
 "init_image_id": "… (images of the whole-video build: the approved image it was made from, image-to-image)",
 "build_id": "… (made by the whole-video build)",
 "quality": "preview | full (LTX 2.5 clips)", "quality_of": "… (a full-quality clip: the preview it was made from)",
 "sound": false,                     // the model makes sound, but it is left out of the file
 "memory_free_gb": 41.2}             // heavy clips: the free memory ComfyUI reported before it started
```
A heavy clip that can't start fails with a plain `error`, e.g. "Not enough free memory for LTX 2.5: ComfyUI
reports 13 GB free of 64 GB, and LTX 2.5 needs about 32 GB. The studio asked ComfyUI to free its memory and
that wasn't enough. Close apps that use a lot of memory, or quit ComfyUI and start it again yourself (the studio
never restarts it) …" Running out of memory inside ComfyUI is said plainly too (and suggests a preview
or a shorter clip).

### AdCopy
For adverts: headline, tagline, call to action, caption, hashtags, voiceover. For other kinds of video
the same fields hold a title (`headline`), subtitle (`tagline`), an optional closing line (`cta`, often
empty), a caption to post it with, hashtags and narration (`voiceover`, empty when narration doesn't suit,
e.g. a music video). Only show it by default when `brief.ad_copy` is true. Note: the current screens
(`studio/static/`) do not read `brief.ad_copy` yet; it is a hint for the next UI update.
```jsonc
{"headline": "…", "tagline": "…", "cta": "Shop now", "caption": "…", "hashtags": ["coldbrew"],
 "voiceover": "…", "end_card_color": "#111111", "updated_at": "…"}
```

### Export
```jsonc
{"id": "…", "status": "rendering | done | failed", "file_url": "… | null", "error": "… | null",
 "note": "… | null", "shots": 3, "end_card": true, "created_at": "…", "finished_at": "…",
 "shot_seconds": 3.0,          // each clip held to this length (null = as long as it is)
 "music_reference_id": "… | null", "duration": 30.0,   // seconds of the MP4 (null when ffprobe is missing)
 "build_id": "… | null"}       // set when the whole-video build made it
```
`note` says plainly what differs from the usual export. With an ffmpeg that has no `drawtext` filter (some
builds can't write text; checked with `ffmpeg -filters`), the end card is drawn by the studio itself as a
picture, the same colour with the words in white in a built-in block font (capitals, digits and common
punctuation; accents are dropped), so the finished video is still made, and `note` says so: "This Mac's
ffmpeg can't write text (it has no drawtext filter), so the studio drew the end card's words itself in a
simple block font…". Words in a script that font doesn't have (or emoji) are left off the card, and the note
says which ("the headline had letters that font can't draw, so it was left off"). Words too long for the
card even at the smallest size are cut at a word and end with "...", and the note says so ("the headline
was too long to fit the card, so it was shortened at a word and ends with "...""). When the filter list
can't be read, drawtext is tried as before. Show `note` with the finished video. With `drawtext`, the end
card is made as before.

### Model (from `/api/models`)
```jsonc
{"id": "flux_schnell", "kind": "image | video | upscale", "name": "FLUX.1 schnell (Q8)",
 "family": "flux", "tagline": "Strong prompt-following, can render text",
 "strengths": ["prompt adherence", "typography"], "default": true,
 "est_seconds": 110, "avg_seconds": 104.2,       // avg of real runs on this Mac once known
 // a model with qualities (LTX 2.5) also has "quality_seconds": {"full": 2400, "preview": 720}
 "memory_gb": 24, "license": "Apache 2.0",
 "installed": true | false | null,                // null = unknown (demo mode, or ComfyUI off and no models folder found)
 "missing_files": [{"folder": "unet", "name": "flux1-schnell-Q8_0.gguf", "size_gb": 12.7, "url": "…",
                    "gated": true,                   // optional: licence must be accepted on Hugging Face
                    "on_disk": "…",                  // optional: in the models folder, but ComfyUI doesn't list it (restart it)
                    "similar_installed": ["…"]}],    // optional: copies left out on purpose (fp8, Lightning, distilled…)
 "substitutes": [{"folder": "checkpoints", "wanted": "ltx-video-2b-v0.9.5.safetensors",
                  "using": "LTX/ltx-video-2b-v0.9.1.safetensors",     // installed files used under another name
                  "warning": "The LTX-Video 2B (full) workflow was made for version 0.9.5; …"}],  // optional: other version
 "files_in_use": ["checkpoints/LTX/ltx-video-2b-v0.9.1.safetensors", "…"],  // when installed
 "download_gb": 12.7,
 "custom_nodes_ok": true | false | null,         // null = couldn't check (ComfyUI off)
 "custom_nodes": [{"name": "ComfyUI-GGUF", "repo": "…"}]}
```
`GET /api/models` returns `{"image": [Model], "video": [Model], "upscale": [Model], "selected": {"image": [ids], "video": [ids]}, "install": Install}`.

`selected` holds the models a round uses when the request names none. It contains **installed models only**
(unless the `only_installed_models` setting is off), so it can be empty: on a Mac with no image model,
`selected.image` is `[]` and starting an image round without `models` fails with a plain message naming the image
models to choose from (size, licence, add-ons) and pointing to "add your own photo" (`POST /api/projects/<id>/shots/<sid>/images/from-reference`).
Naming a missing model explicitly still queues it; that candidate fails with a plain "isn't installed" error.

```jsonc
// Install
{"source": "comfyui | disk | demo | unknown",   // where the file list came from (disk = ComfyUI off, models folder scanned)
 "models_dirs": ["/Users/…/ComfyUI/models", "/Users/…/Shared Models"],
 "comfy_install": "/Users/…/ComfyUI | null", "comfy_install_why": "it's the one running (…)",
 "ambiguous_installs": [],                        // several ComfyUI folders, none running: set comfy_dir to choose
 "installed": ["ltxv_2b"], "missing": ["juggernaut_xl", "…"],
 "missing_download_gb": 98.5,                     // everything missing, shared files counted once
 "only_installed_models": true,
 "notes": ["No image model is installed in your ComfyUI, so there's no image step on this Mac yet. …"],
 // Exactly one video model installed (null otherwise, or when unknown): the clips screen says
 // "Both clips use LTX-Video 2B, the only video model installed" and shows add_hint.
 "only_video_model": {"id": "ltxv_2b", "name": "LTX-Video 2B (full)", "short_name": "LTX-Video 2B",
                      "add_hint": "To compare another video model, add one to your ComfyUI: … --models wan22_ti2v_5b …"},
 // The installed heavy video model offered as "Try the stronger model" (null when none is installed).
 "stronger_video_model": {"id": "ltx25_22b", "name": "LTX 2.5 22B distilled (int8)", "short_name": "LTX 2.5",
   "tagline": "…", "example_quality": "preview", "clip_seconds": 3.0, "max_seconds": 5.0,
   "clip_seconds_note": "LTX 2.5 makes clips of at most 5 seconds. | null",
   "qualities": {"preview": {"label": "Preview", "what": "First stage only: 512x288 for 16:9. …",
                             "eta_seconds": 720, "timed": false, "range_seconds": [360, 1500]},
                 "full": {"label": "Full quality", "what": "Both stages: 1024x576 for 16:9",
                          "eta_seconds": 2400, "timed": false, "range_seconds": [1200, 3600]}},
   "sound": "LTX 2.5 makes sound too, but it is left out of the exported video for now.",
   "license": "LTX-2.x Community License: free, commercial use included, under $10 million a year …",
   "license_details": ["…"], "license_url": "https://github.com/Lightricks/LTX-2/blob/main/LICENSE-2_x",
   "min_free_gb": 32}}
```
Every Model also has `"tier": "quick" | "heavy"` and `"timed": bool`; models with several qualities have
`"qualities"` as above (times per quality, each measured on its own).
Nothing is ever downloaded by the app. Show the command for one model: `python3 scripts/download_models.py --models <id>`.

### Reference (uploaded file or link)
```jsonc
{"id": "…", "source": "upload | link", "kind": "image | video | link", "title": "shot.png",
 "media_type": "image/png", "size_bytes": 12345, "file_url": "/references/<id>/file",
 "url": "https://… (links)", "role": "subject | style | composition | motion | general", "notes": "…",
 "created_at": "…"}
```

---

## Endpoints

### System
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/health?refresh=1` | `{comfyui: {ok, url, device, vram_total_gb, vram_free_gb, comfyui_version, mock?, error?}, director: Director status (below), ffmpeg: bool, sips: bool, mock_mode: bool}`. The Claude CLI's and the Codex CLI's status is cached (10 min when ready, 30 s when not); `refresh=1` checks again now. Checking uses none of either plan, and never holds up this call: while a check runs, the last known status comes back with `checking: true` (or `ready: false, checking: true` when none is known yet). |
| GET | `/api/settings` | See below. `anthropic_api_key` is never returned; `anthropic_api_key_set` / `anthropic_api_key_hint` ("…abcd") are. Also `director_spend_usd`, `director_calls` (all time), `director_budget` (Budget, below), `director_model_priced` (false: the studio has no price for `director_model`, so it can't estimate it or keep to a budget) and `director_plan_usage` (CLI director calls on your plan, Claude and ChatGPT together: `{calls, input_tokens, output_tokens, month, month_calls, month_input_tokens, month_output_tokens, by_provider: {claude_cli: {…the same six…}, codex_cli: {…}}}`; never money). There is no OpenAI API key setting. |
| PATCH | `/api/settings` | Any of: `comfy_url`, `mock_mode`, `director_provider` (`auto`\|`claude_cli`\|`codex_cli`\|`claude`\|`offline`; see "Choosing the director"), `director_cli_model` (the Claude CLI director's model: `opus` (default), `sonnet`, `haiku`, `fable` or a full name such as `claude-sonnet-5`), `claude_cli_path` (the `claude` program; "" = find it; must exist), `director_codex_model` (the ChatGPT director's model: "" (default) = the Codex CLI's own default, or a plain model name as `codex` lists them under `/model`), `director_codex_effort` ("" (default) = the model's default, or `minimal`\|`low`\|`medium`\|`high`\|`xhigh`), `codex_cli_path` (the `codex` program; "" = find it; must exist), `director_cli_timeout_seconds` (30–1800, default 300, both CLI directors), `director_model` (the API director's model, e.g. `claude-opus-5`, `claude-opus-5-6`, `claude-sonnet-5-6`, `claude-haiku-5-5`; see Director cost), `director_effort` (`low`…`max`, both Claude directors; ChatGPT has its own `director_codex_effort`), `anthropic_api_key` (used only with `director_provider: "claude"`), `default_image_models` [ids], `default_video_models` [ids], `clip_seconds` (1–10, default 3), `variations_per_model` (1–6), `clips_per_image` (1–4, default 2), `shot_denoise` (0.3–1.0, default 0.7: how much of the approved image each shot of the whole-video build redraws; 1.0 = from the words only), `concept_count` (1–6), `auto_review` (bool), `free_memory_between_stages` (bool), `monthly_budget_usd` (US dollars per calendar month, 0–100000, default 20; 0 = no limit; 400 otherwise), `comfy_dir` (your ComfyUI folder, "" = find it), `models_dir` (models folder, "" = ComfyUI's own + its extra_model_paths.yaml), `file_overrides` ({"wanted file": "installed file"}), `only_installed_models` (bool, default true), `model_params` (per video model: `{"ltxv_2b": {"strength": 0-1, "img_compression": 0-100}}`; LTX-Video start-image strength, default 1.0 so the clip keeps the approved picture, and LTXVPreprocess compression, default 0 = off and used only when ComfyUI has the node; other names → 400), `still_clip_below` (0–255, default 4: a clip moving less is marked "Barely moves"), `alike_clips_below` (0–255, default 4: two takes closer than this are marked as looking alike), `heavy_image_seconds` (30–3600, default 180: an image model slower than this per picture, measured on this Mac or else estimated, is a stronger (heavy) one that waits for "Try the stronger model"), `review_good_enough` (1–10, default 7: when the review's best image score is under this, the images screen offers "Try again with these fixes"). Folders must exist (400 otherwise). Only from the studio's own page, with the same checks as the sign-in routes (JSON, `Host`, `Origin`, `Sec-Fetch-Site`; see "Connect your AI"), since the CLI paths, `comfy_url` and the folders name programs and places the studio runs: 403 otherwise. A script sends `Content-Type: application/json` and `Origin: http://<the Host it calls>` (as `scripts/demo_http_check.py` does). Demo mode: start the server with `VIDEO_STUDIO_DEMO_MODELS=juggernaut_xl,z_image_turbo,qwen_image_2512` to pretend only those models are installed (to try the chooser and the offers). `POST …/candidates/<cid>/reject` also takes `{reason}`, which the director gets with the next fixes or stronger round. |
| GET | `/api/presets` | `{platforms: [{id, label, aspect_ratio}], tones: [...], video_types: [{id, label}], reference_roles: [...], aspect_ratios: [...], director_efforts: [...], director_providers: ["auto", "claude_cli", "codex_cli", "claude", "offline"], director_provider_labels: {auto: "Auto", claude_cli: "Claude (your Claude plan)", codex_cli: "ChatGPT (your ChatGPT plan)", claude: "Claude API (API key, billed per use)", offline: "Offline templates (free)"}, director_cli_models: [...], director_codex_efforts: ["", "minimal", …]}` |
| GET | `/api/models?refresh=1` | Model catalogue with install status (see above). |
| GET | `/api/queue` | `{items: [{project_id, project_name, shot_id, shot_index, thing_id?, thing_name?, candidate_id, kind, model_id, model_name, status, progress, stage, eta_seconds, finishes_in_seconds, expected_seconds, elapsed_seconds, over_estimate, tier, quality}], total_eta_seconds, running, comfyui: {ok, checked, message, waiting}}` — the first item is the one running. `comfyui` (06g): `ok: false` while ComfyUI can't be reached; nothing starts then, `message` is "ComfyUI isn't running. Open it, and this carries on by itself." and `waiting` counts the queued jobs (each marked `waiting_for_comfy: true` on its candidate, in memory only). The worker asks ComfyUI every 3 s while work waits and starts it by itself when it answers. A job during which ComfyUI stopped answering is put back once (`comfy_drops: 1`); the second time it fails with a plain message that ComfyUI may have run out of memory and to try a smaller or quicker model. A candidate chosen while ComfyUI didn't answer (`models_unchecked`; one chosen while it answered never is, so it is never swapped) whose model turns out missing runs on an installed model of the same kind instead (`swapped_from`, and `model_note` says so), or is left out (`cancelled`, with `model_note`) when every installed model already makes one of that round; otherwise it fails with the missing files named. A failed candidate whose message ends with the download command has `error_short` (the words without it) and `fix_command`. A picture of one thing the video needs (06f) has `shot_id` and `shot_index` null and the thing's `thing_id` and `thing_name` instead. `stage` follows the workflow's phases for LTX 2.5 ("checking memory", "Loading the models", "Stage 1 of 2 (half size)", "Upscaling", "Stage 2 of 2 (full size)", "Decoding"). `eta_seconds` for the running job comes from the time spent as well as the bar, so it keeps counting down through a decode that sends no progress; `over_estimate: true` means it has run past its estimate (show "taking longer than expected", not 0 min); its `eta_seconds` is then 0, but `total_eta_seconds` and the later items' `finishes_in_seconds` still count what its bar shows left (at least a tenth of its estimate). |
| POST | `/api/queue/cancel` | `{project_id?}` cancels everything (or one project's work). |
| POST | `/api/comfyui/check` | "Check again": asks ComfyUI now; work waiting for it starts at once if it answers. Returns the queue (as `GET /api/queue`). |
| GET | `/api/events` | Server-Sent Events (see top). |

### References (uploads & links) — reused in briefs
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/references` | Newest first. |
| POST | `/api/references/upload?filename=…&role=…&notes=…` | Body = raw file bytes; `Content-Type` = file type. Images ≤ 25 MB (JPG, PNG, GIF, WebP, HEIC, AVIF), videos ≤ 500 MB (MP4, MOV, WebM, MKV, AVI), music ≤ 100 MB (MP3, M4A, WAV, AAC, OGG, FLAC; `kind: "audio"`, for the export's music; never sent to the director). Use `XMLHttpRequest` for upload progress. |
| POST | `/api/references/link` | `{url, role?, notes?, title?}` — image/video URLs, YouTube, Vimeo, TikTok, Loom, web pages. |
| PATCH | `/api/references/<id>` | `{role?, notes?}` |
| DELETE | `/api/references/<id>` | 204 |
| GET | `/references/<id>/file` | Supports `Range` (video scrubbing). |

### Projects
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/projects` | Summaries: `[{id, name, created_at, updated_at, stage, aspect_ratio, product, video_type, thumbnail_url, shots, busy, failed, theme_status, build_status, director_cost_usd}]`. `failed` is `{step: "images"\|"clips", error}` when the hero shot's work all stopped (every image failed, every clip of the chosen image failed, or the director failed before any image was made), else `null`. |
| POST | `/api/projects` | `{name?, brief: {...Brief fields}, image_models?, video_models?, auto_concepts?: bool}` → 201 Project. The smallest brief is `{"description": "…"}`. `name` defaults to the product, else the start of the description. With `auto_concepts: true` the director starts on concepts right away. |
| GET | `/api/projects/<id>` | Full Project. |
| PATCH | `/api/projects/<id>` | `{name?, brief?: {partial brief}, image_models?, video_models?}`. Changing `video_type` to a different kind without sending `end_card` / `ad_copy` resets those to the new type's defaults; sending the same type again, or an empty/`null` one, leaves them as they are. |
| DELETE | `/api/projects/<id>` | 204. Cancels its queued work. |
| POST | `/api/projects/<id>/duplicate` | New project with the same brief. |
| GET | `/projects/<id>/assets/<file>` | Generated files. `?download=1` for a download. |

### Creative flow
| Method | Path | Notes |
| --- | --- | --- |
| POST | `/api/projects/<id>/concepts` | *async (director)*. `{count?}` Proposes concepts (replaces previous ones). |
| POST | `/api/projects/<id>/concepts/custom` | `{title, logline?, visual_style?, palette?: [], mood?, setting?, shots?: [{description, camera}]}` — the user's own idea. |
| POST | `/api/projects/<id>/concepts/<cid>/select` | Chooses the concept and creates its shots. |
| POST | `/api/projects/<id>/shots` | `{description?, camera?}` add a shot. |
| PATCH | `/api/projects/<id>/shots/<sid>` | `{description?, camera?, index? (reorder), image_prompts?: {model_id: {prompt, negative_prompt}}, video_prompts?: {…}}` |
| DELETE | `/api/projects/<id>/shots/<sid>` | Returns Project. |
| POST | `/api/projects/<id>/shots/<sid>/images` | *async*. `{models?: [ids], variations?: 1-6, prompts?: {model_id: {prompt, negative_prompt}}, reuse_prompts?: bool, init_reference_id?: ref id, denoise?: 0-1}`. Without `prompts` the director writes one per model first (`busy`), then candidates queue. `init_reference_id` starts from the user's photo (img2img; `denoise` 0.65 keeps the product recognisable, lower = closer to the photo). 06c: `remember: true` keeps `models` as the choice for the next video (`default_image_models`); in a first round only the quick ticked models run now and the heavy ones are kept for "Try the stronger model" (if only heavy ones are ticked, they run). `round_kind` first / fixes / stronger and `notes` are what the fixes and stronger routes send. Without `models`: the remembered choice, quick ones only. |
| POST | `/api/projects/<id>/shots/<sid>/images/from-reference` | `{reference_id}` adds the user's own uploaded photo as a finished candidate (skip generation / use a real product shot). |
| POST | `/api/projects/<id>/shots/<sid>/review` | *async (director, vision)*. `{kind: "image"\|"video"}` scores every finished candidate and picks one. Clips are shown as 4 frames each, in order from start to end (with the measured movement), so the director judges the movement; up to 8 clips per review. Runs automatically after each round when `auto_review` is on and Claude is the director. |
| POST | `/api/projects/<id>/candidates/<cid>/select` | Pick this image (for its shot) or this clip. Picking a different image clears the chosen clip. |
| POST | `/api/projects/<id>/shots/<sid>/unselect` | `{kind: "image"\|"video"}` undo a pick. |
| POST | `/api/projects/<id>/candidates/<cid>/favorite` | `{favorite: bool}` Older form of approve: sets `approval` too, but doesn't change the picked clip. |
| POST | `/api/projects/<id>/candidates/<cid>/regenerate` | *async*. `{}` = same prompt, new seed · `{prompt?, negative_prompt?, seed?: int\|"same", count?: 1-6, motion_intensity?, quality?: "preview"\|"full"}` (`quality` with `seed: "same"` is "Make it full quality" on an LTX 2.5 preview: the new clip has `quality` and `quality_of` = the preview's id; refused once that take has a finished version of that quality that isn't rejected) · `{feedback: "warmer light, less clutter"}` = the director rewrites the prompt (with vision) first. New candidates have `parent_id`. |
| POST | `/api/projects/<id>/candidates/<cid>/upscale` | *async*. 2x upscale of a finished image → new image candidate with `upscale_of`. |
| POST | `/api/projects/<id>/candidates/<cid>/cancel` | Cancel queued/running work. |
| DELETE | `/api/projects/<id>/candidates/<cid>` | Remove a candidate and its file. |
| POST | `/api/projects/<id>/shots/<sid>/videos` | *async*. Requires a chosen image. `{models?: [ids], variations?: 1-4, prompts?: {model_id: {prompt, negative_prompt, motion_intensity}}, reuse_prompts?: bool}`. The director looks at the chosen still and writes a motion prompt per video model, then ~3 s clips queue (one per model). |
| POST | `/api/projects/<id>/copy` | *async (director)*. Writes headline, tagline, CTA, caption, hashtags, voiceover, end-card colour (worded as titles and narration, not sales, when the video isn't an advert). Works for any project; offer it by default only when `brief.ad_copy` is true. |
| PATCH | `/api/projects/<id>/copy` | Edit any AdCopy field (`hashtags` as array or comma string). |
| POST | `/api/projects/<id>/export` | *async*. `{shot_ids?: [order], end_card?: bool, headline?, cta?, color?, music_reference_id?, shot_seconds?}` → concatenates the chosen clips (+ an optional 2.5 s end card with headline + CTA; `end_card` defaults to `brief.end_card`) into one MP4 (needs ffmpeg). `shot_seconds` (0.5–30) holds every clip to that length. `music_reference_id`: an uploaded audio file (or video) laid under the whole video; shorter music is followed by silence and no longer cuts the video short; 400 for an unknown or non-uploaded one. Watch `project.exports`. |

### Exploration round: several images → example clips from all of them
See "Exploration round" above for the flow. The per-shot routes keep working alongside these.

| Method | Path | Notes |
| --- | --- | --- |
| POST | `/api/projects/<id>/explore` | *async*. `{models?: [ids], variations?: 1-6}` Images of the idea from several image models (the installed ones by default) on the hero shot. With no concept yet the description becomes a one-shot concept, whose look the director plans in the same call as the prompts (see Look); with several concepts and none chosen → 400 (choose one first). Same as `…/shots/<sid>/images` otherwise. |
| POST | `/api/projects/<id>/candidates/<cid>/approve` | `{approved?: true|false}` (default true; anything else → 400). Approve an image or clip; several can be approved. Must be finished. Approving a clip also makes it the shot's picked clip (`chosen_video_id`, and its image `chosen_image_id`); un-approving the picked clip picks the newest other approved clip, or none. Un-approving a rejected one leaves it rejected. |
| POST | `/api/projects/<id>/candidates/<cid>/reject` | `{rejected?: true|false}` (default true; `false` undoes it; anything else → 400). Sets `approval: "rejected"`; the file is kept. Queued/running work is cancelled. A rejected image gets no more clips (its finished clips are kept); a rejected clip stops being the picked clip. |
| POST | `/api/projects/<id>/candidates/<cid>/changes` | *async (queued)*. `{text: "slower, less camera shake"}` Ask for a change in words. Waits in `pending` until the director is free, then works like `regenerate` with `feedback`: a new take with `parent_id`. `{more_movement: true}` (text optional) is "Try again with more movement" on a clip: the director rewrites the motion so the main action is clearly under way from the first second (the offline director uses its next movement); the new take has `more_movement: true`. 400 on an image. Not for queued/running work, a rejected one (400: undo the rejection first) or your own photo. |
| GET | `/api/projects/<id>/images/choices` | Changes nothing. The image model chooser shown before a video's first images: `quick[]` and `heavy[]` (installed rows: `id, name, tagline, family, style, people_skill, tier, eta_seconds, timed, range_seconds, load_seconds, first_only, loaded, license, license_url, ticked`; `eta_seconds` is a picture with the model already loaded, `load_seconds` how much longer a first picture took while the model loaded from disk, `first_only` true when only such first pictures were timed (then `eta_seconds` includes the loading), `loaded` when the model is loaded now; `tier` is decided by loaded pictures only, so a slow first picture never makes a quick model heavy), `not_installed[]` (with `download_gb`, `why` and the `command` to run: the app never downloads), `ticked` (the remembered choice, `default_image_models`, else the defaults; for an idea with people eating, drinking or holding things the older SDXL models are unticked when a better quick model is installed, with `unticked_note`), `needs`, `needs_label`, `heavy_image_seconds`, `variations` and `plan` (what a round of the ticked models would make). |
| GET | `/api/projects/<id>/images/plan` | Changes nothing. What the images screen offers now: `stage` choose / making / done, `choices` (before the first round), `verdict` (`good_enough` when the review's best score reaches the `review_good_enough` setting, default 7, with the main `flaw` in one line), `approved`, `finished`, `active`, `fixes` (the same quick models again: `model_ids, names, image_count, estimate_seconds, finishes_in_seconds, timed`) and `stronger` (`state` offer / busy / add / none; `model` with its time and licence; `add`: the stronger model that could be installed, its `download_gb` and `command`). |
| POST | `/api/projects/<id>/images/fixes` | `{comment?}` → 202. "Try again with these fixes": the last round's quick models again, with the review's flaws, the reasons of rejected pictures and the comment given to the director. Earlier images are kept. Refused (400) before the first images, while images are being made, once an image is approved, or with nothing to fix. Never starts by itself. |
| POST | `/api/projects/<id>/images/stronger` | `{comment?}` → 202. "Try the stronger model": the best installed heavy image model makes the same idea, with the same notes as fixes. Earlier images are kept. Refused (400) as for fixes, when its images are already on their way, or when no heavy model is installed (the message names the one to add, its download size and command). |
| GET | `/api/projects/<id>/clips/plan?image_ids=a,b&models=x,y&clips_per_image=2` | Changes nothing. How many clips a round makes and how long it takes (see the `clips/plan` example above). Default images: approved, finished ones without clips (an image whose clips all failed or were cancelled counts as without). Default models: the project's `options.video_models`, else the installed default video models. With `image_ids`, images with clip work on its way are left out and listed in `skipped_image_ids` (for a round of a heavy model such as LTX 2.5, only that model's work counts), and a heavy round also leaves out images that already have a clip of that model that didn't fail, wasn't cancelled and isn't rejected. |
| POST | `/api/projects/<id>/clips` | *async (queued)*. `{image_ids?: [ids], models?: [ids], clips_per_image?: 1-4, quality?: "preview"\|"full"}` → 202 Project with a new `clip_rounds` entry and one `pending` item per image. Defaults as for the plan; 400 if no image needs clips. Images in `image_ids` that are already waiting for the director or have round clips queued/running are skipped (a second click, a second tab or a retry makes no duplicates); if all are skipped, 202 with the project unchanged. An image whose clips are finished may get new ones. Asking again for an image clears its old round failure. The chosen image is not needed or changed. |
| POST | `/api/projects/<id>/theme` | *async (queued)*. Ask the director for the theme (see Theme). 400 until the hero shot has an approved image and clip. A second request while one waits adds nothing. |
| PATCH | `/api/projects/<id>/theme` | Edit any of `visual_style`, `palette` (list or comma string), `mood`, `setting`, `idea`, `lighting`, `camera_style`, `recurring` ([{name, description}] or [names]), `image_model` / `video_model` (one of `model_choices`, else 400), `shots` ([{description, camera}] or [descriptions], 1–30). 400 before there is a theme. An approved theme that changes needs approving again. |
| POST | `/api/projects/<id>/theme/changes` | *async (queued)*. `{text: "more fog at sea"}` The director revises the theme, keeping what the text doesn't mention and any edits sent meanwhile. Joined to a revision still waiting. |
| POST | `/api/projects/<id>/theme/approve` | `{approved?: true\|false}` (default true; anything else → 400). Approves the current version (400 while it is being written, or when its model isn't installed any more); `false` withdraws the approval. |
| POST | `/api/projects/<id>/clips/cancel` | Drops clip work still waiting for the director, cancels queued and running clips of the hero shot, marks active rounds `cancelled`, and drops clips a director call already under way would add. Finished clips are kept. |

### The rest of the video: one action (see "Build")
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/projects/<id>/build/plan?music_reference_id=&end_card=true\|false&denoise=&base_image_id=` | Changes nothing. Shot count, images and clips to make, models, time estimate, director estimate (example above). 400 until the theme is approved, or when its image or video model isn't installed (plain message). |
| POST | `/api/projects/<id>/build` | *async (queued)*. `{music_reference_id?, end_card?: bool, denoise?: 0.3-1.0, base_image_id?}` → 202 Project with `build.status: "running"`. 400 before the theme is approved, or while a build is running, paused or joining. Starting again after a cancel (or after it finished) makes only what is still missing. |
| GET | `/api/projects/<id>/build` | The Build with `remaining_seconds`; `{status: "none", message}` before one was started. |
| POST | `/api/projects/<id>/build/pause` | Nothing new starts (its waiting director turns and queued jobs are held); the job running now finishes. 400 unless running. |
| POST | `/api/projects/<id>/build/resume` | *async*. Carries on (also joins again after a failed join). 400 while the theme isn't approved. |
| POST | `/api/projects/<id>/build/cancel` | Stops it: waiting director turns dropped, queued and running jobs cancelled. Finished shots (their images and clips) are kept. |
| POST | `/api/projects/<id>/build/shots/<sid>/retry` | *async*. A failed shot again, from the step that failed. 400 unless the shot failed. |
| POST | `/api/projects/<id>/build/shots/<sid>/redo` | *async*. `{from: "image" (default) \| "clip"}` Make this one shot again and join the video again; the other shots aren't touched. 400 while that shot is being made, while joining, or after a cancel. |

### Choosing the director
| `director_provider` | Director | Paid how |
| --- | --- | --- |
| `auto` (default) | The Claude CLI when it is installed and signed in with a Claude plan; else the Codex CLI when it is signed in with ChatGPT; else the offline templates (Claude first when both are ready) | the person's plan, or free |
| `claude_cli` | Claude through the Claude CLI (Claude Code) on this Mac | the Claude plan's usage limits; no API key |
| `codex_cli` | ChatGPT through the Codex CLI on this Mac | the ChatGPT plan's usage limits; no API key |
| `claude` | The Anthropic API with `anthropic_api_key` (or `ANTHROPIC_API_KEY`), an optional extra | per use, in dollars, within `monthly_budget_usd` |
| `offline` | Free templates | free |

Each person signs in with their own plan: the studio runs the `claude` or `codex` program on the Mac it runs
on, with that person's own sign-in, and never reads, copies or stores a login.

The API key is used only when `claude` is chosen: `auto` never falls back to it (with `auto` and a key set,
the Director status has `api_key_unused: true` and the summary and start-up line say the key isn't used).
There is no OpenAI API key or SDK. A failed director call (any kind) shows in the error notice
(`last_error`, with `reason` and `provider`) and is never quietly redone with the templates or the other AI.

**A video keeps its director.** With `auto`, the first answer a video gets records which CLI director it uses
(`director_provider` on the project: `"claude_cli"`, `"codex_cli"` or `null` before any answer, or when the
offline templates answered). Later calls for that video use it even when the other one is ready too, so a
video never switches between Claude and ChatGPT part way by itself; if it stops working, its calls fail
plainly (a build pauses). The person switches with the endpoint below, or by choosing a director other
than `auto` in Settings (that wins for every video).

| Method | Path | Notes |
| --- | --- | --- |
| POST | `/api/projects/<id>/director` | `{provider: "claude_cli" \| "codex_cli" \| "auto"}` Which director this video uses from now on, with the setting `auto` (`"auto"` or `null`: let auto choose again at the next call). Returns the project. 400 for anything else. |

```jsonc
// Director status (GET /api/health → director)
{"provider": "claude_cli | codex_cli | claude | offline",   // the director in use now (for a new video)
 "setting": "auto",                              // director_provider
 "model": "opus", "effort": "high", "billing": "plan",   // claude_cli; the API director has priced instead
                                                 // codex_cli: "model": "default" | the name, "model_setting": "",
                                                 //   "effort": "default" | the level, "product": "ChatGPT"
 "ok": true, "error": "… (when not ok)",
 "summary": "Claude CLI on your Claude plan (opus, effort high): ready",   // the start-up line says the same
                                                 // or "ChatGPT through the Codex CLI on your ChatGPT plan (model
                                                 // default, effort default): ready"
 "also_ready": ["codex_cli"],                    // auto: the other CLI is ready too (only when it is)
 "api_key_unused": true,                         // auto with an Anthropic API key set: it isn't used (only then)
 "codex_cli": {                                  // with setting auto or codex_cli (or refresh=1)
   "installed": true, "path": "/opt/homebrew/bin/codex", "found_by": "PATH", "version": "0.180.0",
   "signed_in": true,
   "login": "chatgpt | api_key | other | none",  // only "chatgpt" is used; an API-key login is said ("a pay-per-use
                                                 // OpenAI key") and refused
   "plan": null, "ready": true, "checked_at": 1798900000, "checking": false,
   "message": "Ready: the Codex CLI is signed in with your ChatGPT account."},
 "claude_cli": {                                 // with setting auto or claude_cli (or refresh=1)
   "installed": true, "path": "/Users/ben/.local/bin/claude", "found_by": "PATH | a usual install place | the claude_cli_path setting",
   "version": "2.1.281", "signed_in": true,
   "login": "claude.ai",                         // only a Claude plan login ("claude.ai") is used
   "plan": "max", "ready": true, "checked_at": 1798900000,
   "message": "Ready: the Claude CLI is signed in with your Claude plan (max)."}}
```
The studio keeps only these fields from `claude auth status` and `codex login status`: never the account's
email, organisation, the key hint an API-key login prints, or any part of the login, which it never reads,
copies or stores. Signing in is Anthropic's or OpenAI's own flow: from the studio's "Connect your AI" panel
(below), or in Terminal (`claude auth login`, or `codex login` and choose Sign in with ChatGPT).

### The director through the Claude CLI
`studio/cli_director.py`. Same methods, prompts, schemas and results as the API director. Each call runs
the installed `claude` once: `claude -p --input-format stream-json --output-format stream-json --verbose
--json-schema <schema> --system-prompt <director> --model <director_cli_model> --effort <level> --tools ""
--strict-mcp-config --setting-sources "" --disable-slash-commands --no-session-persistence --permission-mode
dontAsk --max-turns 4`, with the request on stdin (one stream-json user message with the same text and
base64 image blocks as the API call, so pictures need no tool), never through a shell, in an empty
temporary folder that is removed afterwards. The answer is the `structured_output` of the stream's `result`
message; `is_error` and the exit code are both checked, and the answer is checked against the schema.
The process gets a short allow-list of environment variables (no `ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, cloud-provider switches or credentials), no settings
files, CLAUDE.md, memory, MCP servers, hooks, plugins or skills; if its first message says it would use a
key instead of the plan login, it is stopped before it asks anything. `--bare` isn't used (it ignores the
plan login). It is stopped at `director_cli_timeout_seconds`, when the work is cancelled (cancel the build
or the example clips, delete the video) and when the app closes.

Errors, in plain words (`last_error.reason`): `not_installed`, `not_signed_in` ("Open Terminal, run claude
and sign in…"), `plan_limit` (with `resets_at` and the time in the message when the CLI says it),
`offline` (no internet connection), `timeout`, `bad_answer` (an answer that doesn't fit the form),
`busy` (Claude's servers: 429, overloaded, a server error), `too_old` (run `claude update`), `cli_error`.
A whole-video build pauses (finished shots kept, `pause_reason` = the reason) on `not_signed_in`,
`not_installed`, `offline`, `too_old`, `busy`, `timeout`, `model_unsupported` and `plan_limit`, and carries
on after Resume; a shot whose call times out twice in a row fails on its own (the other shots carry on).
The API director's rate-limit, overloaded and timeout errors pause a build the same way (`busy`, `timeout`).

**Money.** Claude CLI calls are covered by the plan: they never count against `monthly_budget_usd` and
are never stopped by it (`budget.applies: false` in their estimates). Their calls and tokens are counted
(`director_plan_usage`, and `director_usage.plan_calls` on the project). The CLI's `total_cost_usd` is
only what a call would cost at API prices: it is never counted or shown as money spent.

### ChatGPT as the director through the Codex CLI
`studio/codex_director.py`. Same methods, prompts, schemas and results as the Claude directors, and the
same process handling (time limit `director_cli_timeout_seconds`, cancelling, stopped when the app closes,
an empty temporary folder). Each call runs the installed `codex` once: `codex exec --json --ephemeral
--ignore-user-config --ignore-rules --skip-git-repo-check --sandbox read-only --web-search disabled
--output-schema <schema file> --output-last-message <answer file> [--model <director_codex_model>]
[--effort <level>] [--image <picture> …] --color never -`. The request goes on stdin (`-`): the director's
instructions first, then the same text as the API call, with "[Picture 2 of 5 is attached here]" where
each picture belongs; the pictures are files in a private temporary folder, removed afterwards. Nothing
from the brief is on the command line or passes through a shell. The answer is the answer file (or the
last `agent_message` of the `--json` stream), checked against the schema. If Codex starts a command, a
tool, a web search or a file change instead of answering, the studio stops it at once (`bad_answer`).

Never an API key: the environment gets the same short allow-list as the Claude CLI (no `OPENAI_API_KEY`,
`CODEX_API_KEY`, `CODEX_ACCESS_TOKEN`, `OPENAI_*`, nothing ending in `_API_KEY` or `_TOKEN`; `CODEX_HOME` is
kept so the CLI finds its own login), and `config.toml` (other providers, MCP servers, profiles) isn't
loaded. Before every call `codex login status` must say "Logged in using ChatGPT"; an API-key login (or
any other kind) is refused with a plain message (`not_signed_in`) and nothing is sent.

Model: no model name is fixed. With `director_codex_model` empty the CLI's own default is used (checked
working with a ChatGPT account, codex-cli 0.180.0). A model the account doesn't have ("… is not supported
when using Codex with a ChatGPT account") gives `reason: "model_unsupported"` and a message saying to clear
the setting (to use the default) or pick a model `codex` lists under `/model`.

Errors (`last_error.reason`, `last_error.provider: "codex_cli"`): `not_installed`, `not_signed_in` ("run
codex login and choose Sign in with ChatGPT"; also a pay-per-use login), `plan_limit` (the message says
when to try again when the CLI does), `busy` (429, high demand, a server error), `offline`, `timeout`,
`model_unsupported`, `too_old` (update the Codex CLI), `checking` (a check of the CLI was still running:
"Try again in a moment"; never reported as not installed), `bad_answer`, `cli_error` (also a reference picture
that can't be read). A build pauses on them as for the Claude CLI (the plan-limit message names the ChatGPT
plan). `--no-subagents` and `--no-read-memories` are passed when `codex exec --help` lists them (older CLIs
don't have them and get neither).

**Money.** Covered by the ChatGPT plan: never counted against `monthly_budget_usd`, never stopped by it.
Calls and tokens are counted (`director_plan_usage.by_provider.codex_cli`, `director_usage.plan_calls`);
estimates say e.g. "6 ChatGPT calls through the Codex CLI on your ChatGPT plan (about 70,000 tokens)".

### Connect your AI: sign in to Claude or ChatGPT from the app (task 06b)
`studio/ai_connect.py`. The "Connect your AI" panel (UI brief §8) signs in with the official programs'
own sign-in, unmodified: `claude auth login --claudeai` (Claude Code, the person's Claude subscription) or
`codex login` (the Codex CLI, "Sign in with ChatGPT"). The program opens the company's sign-in page in the
browser and finishes the sign-in itself; the studio only waits, asking the program's own local status
(`claude auth status`, `codex login status`) every 3 s, so the card turns ready by itself (no restart).
It runs with the cleaned environment of `cli_director.clean_env` (no API keys) in a new, empty folder;
its output is never read, shown or kept (it can hold the sign-in link) and nothing is ever typed into it.
One sign-in per program at a time (a second request gets the one running), stopped after 10 minutes
(`timed_out`), on Cancel (`cancelled`) and when the app closes. The studio never shows, asks for, reads,
stores or logs a password, sign-in code, token, sign-in link or email address. A program that wants a
code pasted back is finished in Terminal (`POST /api/ai/terminal`), never in the app. Signing out
stays in the programs: `claude auth logout`, `codex logout`. The studio never downloads or runs an installer.

**Only from the studio's own page.** The three POST routes start programs (and `PATCH /api/settings`
names the programs and folders the studio runs), so they are refused with 403 unless: `Content-Type` is `application/json` (a form or a "simple" request from another site
can't be one; the studio never answers a CORS preflight, so the browser won't send one cross-site);
`Host` is this studio (`localhost`, `127.0.0.1` or `[::1]`, or the address given with `--host`, and its
port: a page reaching the studio through a name of its own, DNS rebinding, is refused); `Origin` is
exactly `http://<Host>`; and `Sec-Fetch-Site`, when the browser sends it, is `same-origin`. The body
only names the program (`{"program": "claude" | "chatgpt"}`; anything else is a 400): every command
line is fixed in the studio, and the program's path comes from the settings and the usual search.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/ai?refresh=1` | The panel: `{programs: {claude: Program, chatgpt: Program}, order: ["claude", "chatgpt"], director: {setting, in_use, choices: ["auto", "claude_cli", "codex_cli"]}, own_plan: true, api_key_needed: false}`. `director.setting` is `director_provider`; `in_use` the director a new video gets now (`claude_cli`, `codex_cli`, `offline`, or `claude` when the API director is chosen in Settings). Cached like `/api/health`; a program that wasn't installed is looked for again on every call (nothing runs), so an install shows up by itself. `refresh=1` checks again now. |
| POST | `/api/ai/sign-in` | `{program}` → 202 Program (`state: "signing_in"`). Starts the official sign-in (see above). Already signed in with a plan: nothing runs, the Program comes back ready. Not installed: 400. |
| POST | `/api/ai/sign-in/cancel` | `{program}` → 200 Program. Stops the running sign-in (its whole process group); `signin.status: "cancelled"`. |
| POST | `/api/ai/terminal` | `{program}` → 200 Program with `terminal_opened: true`. On a Mac, opens Terminal with the program's own sign-in command (a small script in `<data>/sign-in/`, with no secrets: it leaves API-key variables out of that window's environment, then runs e.g. `claude auth login --claudeai`). Stops a sign-in the studio itself was running (one at a time); the status is then checked every 3 s for 10 minutes (`terminal_watch: true`). Not a Mac: 400 saying what to run. |

To change who plans the videos, the panel uses `PATCH /api/settings` `{director_provider: "auto" | "claude_cli" | "codex_cli"}`.

```jsonc
// Program (GET /api/ai → programs.claude)
{"id": "claude", "name": "Claude", "program": "Claude Code", "provider": "claude_cli",
 "state": "checking | not_installed | signed_out | signing_in | ready | wrong_login | unknown",
 // wrong_login: signed in, but not with a plan (an API key, a token…): the studio won't use it
 "installed": true, "ready": false, "plan": "Pro",        // the plan's name when ready and the program says it
 "version": "2.1.281", "checking": false, "message": "…",  // the same message as /api/health
 "install": {"command": "curl -fsSL https://claude.ai/install.sh | bash",   // from the official page
             "url": "https://code.claude.com/docs/en/setup", "other": "Homebrew: brew install --cask claude-code"},
 // chatgpt: "curl -fsSL https://chatgpt.com/codex/install.sh | sh", "https://learn.chatgpt.com/docs/cli",
 //          "npm: npm install -g @openai/codex"
 "sign_in": {"command": "claude auth login --claudeai", "terminal": true},   // terminal: Open Terminal works here
 "sign_out": {"command": "claude auth logout"},
 "signin": {"id": "claude-1798900000000", "program": "claude",               // the running or last sign-in, or null
            "status": "running | done | cancelled | timed_out | failed",
            "started_at": 1798900000, "ends_at": 1798900600, "ended_at": 1798900042,
            "message": "Signed in to Claude with your plan."},
 "terminal_watch": false}
```

### Director cost: estimate before starting, and the monthly limit
Show the estimate before a round or a whole video starts, and the budget next to it (tasks 09 and 10
put them on screen). Estimates change nothing and send nothing.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/projects/<id>/director/estimate?step=images&models=a,b&variations=1` | Estimate (below). `step`: `images` (the next image round on the hero shot; includes planning the look when there is none yet, and the automatic review), `clips` (a clip round: `image_ids`, `models`, `clips_per_image` as for `clips/plan`; 400 when no image needs clips), `theme` (writing the theme or one revision: one vision call with the approved stills and clip frames; 400 before an image and a clip are approved), `video` (the whole video: the theme while it isn't approved, then every shot of the theme's shot list: image prompts, reviews and motion prompts, plus the copy when `brief.ad_copy`), `rest` (the whole-video build: one image prompt per shot still needing an image, with the reference pictures and up to four approved images, and one motion prompt per clip to make), `concepts`. Other values → 400. |
| POST | `/api/director/estimate` | `{step, brief: {...Brief fields}, models?, variations?}` Same, for a video not created yet (nothing is saved). |
| GET | `/api/director/budget` | Budget (below). |

```jsonc
// Estimate
{"step": "images", "provider": "claude | claude_cli | codex_cli | offline", "model": "claude-opus-5 | opus | default | null", "effort": "high | null",
 "plan": false,                  // true (claude_cli, codex_cli): calls and tokens on your Claude or ChatGPT plan, cost_usd 0.0, no money;
                                 // message e.g. "18 Claude calls through the Claude CLI on your Claude plan (about
                                 // 90,000 tokens). They use your plan's usage limits, not money, so the monthly
                                 // budget doesn't apply." Each call's cost_usd is null.
 "priced": true,                 // false: no known price for the model (cost_usd is null)
 "auto_review": true, "plan_look": true,      // this step plans the look first (same call)
 "calls": [{"action": "plan_image_prompts", "label": "Plan the look + image prompts", "count": 1,
            "images_per_call": 0, "effort": "high",   // reference pictures really sent (uploaded images/videos whose file is there)
            "basis": "typical | measured",    // measured = average of this model's real calls of that kind
            "input_tokens": 2300, "output_tokens": 4500, "cost_usd": 0.124}],
 "total_calls": 2, "input_tokens": 6800, "output_tokens": 6250, "cost_usd": 0.17,   // 0.0 offline; null if unpriced
 "max_call_cost_usd": 0.42,      // the most one of these calls can cost (its input + 16000 output tokens); null if unpriced
 "worst_case_usd": 0.45,         // every call but the last at its typical cost + the most the last can cost; null if unpriced
 "rough": true,                  // thinking makes output length vary: treat it as "about"
 "budget": Budget,               // fits: false when worst_case_usd passes what is left
 "message": "About $0.17 for the director; $19.40 of your $20.00 monthly budget is left."}

// Budget (this calendar month, local time)
{"month": "2027-01", "monthly_budget_usd": 20.0, "limited": true,   // limited false = budget 0, no limit
 "spent_usd": 0.6, "in_progress_usd": 0.0,      // calls being sent right now, held at the most they can cost
 "remaining_usd": 19.4,                          // null when there is no limit
 "calls": 12, "unpriced_calls": 0, "fits": true}
```
`action` values: `concepts`, `plan_image_prompts`, `image_prompts`, `review`, `video_prompts`, `refine`, `ad_copy`, `theme`.

**Does a step fit?** The calls of a step run one after another, and each one is held at the most it can
cost while it runs. So by the time the last call is sent, the earlier ones have usually cost their
typical amount, and the last one needs its most held on top. A step fits only when `worst_case_usd` (the
typical total plus the largest gap between one call's most and its typical cost, since any call may be
the last) fits in what is left; otherwise `budget.fits` is false and the message says so.

**The limit.** Before every paid call the director works out two amounts from the real prompt and its
images: the typical cost (the measured or typical answer length), which is what people are shown, and
the most the call can cost (its known input plus `max_tokens`, 16000, of output). The most is held
while the call runs. When this month's spend plus calls already under way plus that most would pass
`monthly_budget_usd`, the call is **not sent**: the step fails with `last_error.reason: "budget"` and a
plain message, e.g. "Stopped before asking the director: this step usually costs about $0.13, but a long
answer could cost up to $0.42, and only $0.20 of your $1.00 monthly budget is left ($0.80 spent this
month), so the studio won't risk going over it. Nothing was sent or charged. Raise the budget in
Settings, switch to the free offline director, or wait until next month." With a budget set, a model the
studio has no price for is stopped the same way (set the budget to 0 to use it without a limit). The
month's count starts again on the 1st. What a call really cost is counted when it ends. **The limit can
be passed slightly**, in two cases: a refusal fallback (`fallbacks: "default"`) can be answered by a dearer
model than the one the studio held for, and the real input can be a little longer than the studio's
count (it estimates tokens from characters, about 3.2 per token, plus about 1600 per picture). Either can
make one call cost a little more than was held, typically cents. New calls are still stopped against the held
amounts, so the month goes over only by what those calls cost above what was held. When a
refusal fallback model with no known price
answers, the amount held is counted as spent (and the call as `unpriced_calls`), never nothing. Measured
averages are kept under the model that was asked for, so estimates find them even when a fallback answered.

**Prices.** `PRICING` in `studio/director.py`: Anthropic's standard API prices per million tokens,
checked against the pricing page on 2027-01-02 (Fable 5.2 $8/$40, Fable 5.1 $10/$50, Opus 5.6 and 5.5
$4/$20, Opus 5 and 4.8–4.5 $5/$25, Sonnet 5.6, 5.5 and 5 $2/$10, Sonnet 4.6 $3/$15, Haiku 5.5
$0.10/$0.50 up to 100k prompt tokens and $0.50/$2.50 above, Haiku 4.5 $1/$5; cache reads and writes at
their own rates). A dated snapshot of a listed model (`claude-haiku-4-5-20251001`) uses its price; any
other model has none and is never priced as another one.

### Legacy
`GET/POST /api/jobs`: the original simple request queue (`{output_type, prompt, aspect_ratio, duration_seconds, reference_ids}`), kept for compatibility.

## Timing guide (MacBook Pro M1 Max)
Each model's `avg_seconds` is the best ETA (the average of its real runs on this Mac). Built-in times,
corrected after a real run (Juggernaut XL 1 min 59 s for a 1344×768 image, LTX-Video 2B 6 min 24 s for a
3 s 768×448 clip, one job at a time): Juggernaut XL and RealVisXL ~2 min per image, DreamShaper Lightning
~40 s, FLUX schnell ~3 min, FLUX dev ~11 min; LTX-Video 2B ~6.5 min per 3 s clip, LTX full ~20 min, SVD
~8 min, Wan 2.2 5B ~25 min, Wan 2.1 14B an hour (the models not measured are scaled from those runs and
still rough). Jobs run **one at a time** (they share the Mac's unified memory): two images are ~4 min,
2 approved images × 2 clips ~26 min, and **a whole 30 s video (9 more images and clips) is about 77 min**.
Show ETAs and let people keep working (edit copy, add shots) while the queue runs.

## The things an idea needs, then scenes (task 06f)

Page one of the idea sends these extra brief fields (all optional; only `description` is required), and
every director call gets them: `must_show` (list of names: "Who or what must be shown?"), `setting`,
`what_happens`, `tone` (mood or style), `avoid`, and for adverts `product`, `brand.name` and
`closing_message`.

| Method | Path | What it does |
| --- | --- | --- |
| POST | `/api/projects/<id>/things/plan` | One director call (`things_plan`, strict `THINGS_SCHEMA`; offline: word rules) lists `p.things.items`: `{id, name, description, why, kind: person\|object\|place, by, approved_id}` and `p.things.scene`. One thing only → `status: "single"` (no list, no scenes). Everything in `must_show` is on the list, with the person's name for it. |
| PATCH | `/api/projects/<id>/things` | `{things: [{id?, name, description, kind?}], scene?}`: rename, edit, remove or add (up to 6; more is refused with "The list is full"). A removed thing is kept in `things.removed`, so sending its id again (Undo) brings it back with its pictures and approval. Changing the name or look of a thing with an approved generated picture keeps the picture and sets `stale: true` (the page offers new pictures); an own photo stays as it is. |
| GET | `/api/projects/<id>/things/pictures?models=a,b&thing_id=` | `{picture_count, to_make, model_ids, chosen_by, models: [{id, name, heavy, pictures, eta_seconds, timed, load_seconds, …}], missing, estimate_seconds, thing_id, choices: [{id, name, tagline, heavy, eta_seconds, …}], combine}` before "Make pictures" (or "Make more" for `thing_id`). `models`: the ones ticked; every one is used, stronger ones (Qwen-Image) too. Without `models`: the choice remembered for this video (`chosen_by: "remembered"`), else two quick ones (`"default"`). `choices`: every installed image model, quick first, with its time per picture. `missing`: ticked models known not to be installed (each also has `missing: true` in `models`). A remembered or video choice leaves out models no longer installed; with none left it is two quick ones. |
| POST | `/api/projects/<id>/things/pictures` | `{models?, thing_id?}`. A picture per chosen model of every thing without a choice (or of `thing_id` only: "Make more"), each alone on a plain background, in `p.things.images` (each with `thing_id`). `models` is remembered for this video in `p.things.models`. A ticked model that isn't installed is refused (409) in plain words and nothing starts; without `models`, a remembered or video choice leaves out the ones no longer installed (see GET). Refused (409) when no combining model is installed. |
| POST | `/api/projects/<id>/things/<tid>/photo` | `{reference_id}` of an uploaded photo: approved at once for that thing, replaces the earlier choice; no pictures are made for it. |
| POST | `/api/projects/<id>/things/<tid>/approve` | `{candidate_id}` (null un-approves): one approved picture per thing. |
| POST | `/api/projects/<id>/things/scenes` | When every thing is approved: `{count}` (default 2) scene pictures on the hero shot, made by the combining model from the approved pictures (`reference_image_ids`, `scene: true`). Approve them as images; clips start from them. |
| POST | `/api/projects/<id>/things/whole-scene` | No combining model: carry on as before with one whole-scene prompt that describes every thing. |
| POST | `/api/projects/<id>/things/back` | `{thing_id?}`: from the scenes back to the things' groups, to change a picture. Approvals and scenes stay. |
| POST | `/api/projects/<id>/things/skip` | Treat the idea as one thing. |
| GET | `/api/combine` | `{available, model, models, message}`: the combining models (FLUX.2 klein 4B: 2 pictures; Qwen-Image-Edit-2511 is left out until its workflow runs on the Mac), with licence, size and the command. Nothing is downloaded. |

`things.status` is `"planning"` only while the plan call runs; it goes back to what it was (or `"unread"`, with
a Try again button) however the call ends (busy, cancelled, failed) and at startup. Rejecting a thing's
approved picture clears `approved_id` (Undo gives it back); scenes and the build never use a rejected
picture. The image review of scene pictures also gets each thing's approved picture and adds
`review.things: [{thing_id, name, matches, problem}]` to each scene (one plain line per thing that doesn't match).

Candidate routes (`/candidates/{cid}/reject`, `/changes`, `/retry`...) work on thing pictures too. Shots get
`things: [thing ids]` when the theme's shot list is applied; `PATCH /shots/{sid}` takes `{things: [...]}`
(or `null` for "from its words"). The whole-video build gives each shot's image the approved pictures of
its things as reference pictures, when the theme's image model takes them.
