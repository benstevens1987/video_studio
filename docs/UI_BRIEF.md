# UI brief: Video Studio (for ChatGPT to design and build)

You are designing and building the complete browser UI for **Video Studio**, a local app on
a MacBook Pro (M1 Max) that makes professional-looking **short videos of any kind**: adverts,
short films, music videos, explainers, documentaries and social clips (stills and video shots).
A frontier AI (Claude or ChatGPT, whichever the person has, each signed in with their own plan and no API
key) acts as the **creative director**: it writes concepts, prompts, reviews
and, for adverts, ad copy. Open-source models in **ComfyUI** on the Mac do the actual rendering to keep costs down.
The backend is finished. Your job is the whole front end. It must feel like a modern,
premium creative tool (think Linear × Runway × Figma), not a form on a page.

The complete API contract is in `docs/API.md` (included below this brief). Use only the
endpoints and fields documented there.

## Hard constraints
- Output exactly three files: `index.html`, `styles.css`, `app.js`. They are served from `/`
  by the Python backend. **No build step, no frameworks, no npm, no external CDNs or fonts**:
  the app must work fully offline. Use modern vanilla JS (ES2022 modules are fine via
  `<script type="module" src="app.js">`), CSS custom properties, CSS grid/flex, `<dialog>`,
  `<template>`, the `EventSource` API, and inline SVG icons you write yourself.
- The page is a single-page app with hash routing (`#/projects`, `#/p/<id>`, `#/p/<id>/images`,
  `#/queue`, `#/models`, `#/settings`). Back/forward must work; refreshing restores the view.
- All state comes from the API. Keep a small store and re-render on changes. Subscribe to
  `GET /api/events` (SSE); on `change`, re-fetch affected projects (debounced ~250 ms) and update
  the queue indicator from the event's `queue`. Reconnect automatically with `?after=<seq>`.
  Fall back to polling every 3 s if SSE drops.
- Never lose user input on re-render (prompt edits, copy edits, brief drafts). Keep focus and
  scroll positions. Keep unsaved wizard drafts in `localStorage`.
- Show every API `error` message in a toast or inline. They're written for end users.
- Accessibility: keyboard-navigable, visible focus rings, labels on all controls, `aria-live`
  for progress/toasts, respects `prefers-reduced-motion`. Contrast ≥ 4.5:1.
- Responsive from 1024 px laptop to a 32" display. It's a desktop tool; mobile only needs to be usable.
- Performance: hundreds of candidates per project must stay smooth. Use `loading="lazy"`
  images, pause off-screen videos (IntersectionObserver), and no layout thrash.

## Visual direction
- **Dark theme by default** (near-black canvas `#0B0B0F`-ish, elevated surfaces, hairline
  borders), plus a light theme toggle (remember it). One vivid accent (e.g. electric violet
  or a warm coral) for primary actions and the "director" presence; semantic colours for
  success/warn/error. Generous spacing, 12-16 px radii, soft shadows, subtle glass on overlays.
- Typography: system UI stack (`-apple-system, BlinkMacSystemFont, "SF Pro Text", Inter, …`),
  tight headings, tabular numbers for times and costs.
- The **work is the hero**: big, aspect-correct media; chrome recedes. Smooth 150-250 ms
  transitions, skeleton shimmer while generating, delightful but restrained micro-interactions
  (select = accent ring + check badge, director pick = small crown/star badge).
- A consistent "Director" voice: director messages appear as cards with a small avatar glyph,
  so it feels like collaborating with a creative director.

## Information architecture
App shell: collapsible **left sidebar** (Projects, Queue with live count badge, Models,
Settings, theme toggle) and a **top status bar** showing: ComfyUI status (green "Connected ·
Apple M1 Max" / amber "Demo mode" / red "ComfyUI offline"), director status from `health.director`
(`summary`, e.g. "Claude · your plan · opus", "ChatGPT · your plan · default model", "Claude API · claude-opus-5"
or "Offline director"; amber with `claude_cli.message` / `codex_cli.message` when the CLI in use isn't ready;
`api_key_unused: true` means an Anthropic API key is set but auto doesn't use it), queue chip ("3 jobs · ~14 min"; click opens the
queue), and, for the API director only, its spend this month vs `monthly_budget_usd`
(`settings.director_budget`, see 3c). With a CLI director (Claude or ChatGPT) show its calls this month instead
(`settings.director_plan_usage.by_provider.<claude_cli|codex_cli>.month_calls`): they use the plan's limits, not money.

### 1. First-run / setup checklist
If `/api/health` shows ComfyUI offline or no models installed or no AI director ready, show a friendly
checklist card on the Projects page: ① Start ComfyUI (`./scripts/start.sh`), ② Download models
(`python3 scripts/download_models.py --preset starter`, copy button), ③ Link the AI you have (either one,
no API key needed): **Claude**: install Claude Code, open Terminal, run `claude` and sign in; or **ChatGPT**:
install the Codex CLI (`brew install codex`), run `codex login` and choose Sign in with ChatGPT (copy buttons).
`health.director.claude_cli.message` and `health.director.codex_cli.message` say what's missing for each;
"Check again" → `GET /api/health?refresh=1` (a status with `checking: true` is still being checked: show it as
"checking…", not as an error). Or carry on with the free offline director. ④ Or "Try demo mode" (toggles
`mock_mode`). Dismissible, and it returns if things break. Never ask for or show a CLI's login: signing in
happens only in Terminal, with each person's own plan. If `codex_cli.login` is `"api_key"`, say the Codex CLI
is signed in with an API key the studio won't use (the message says how to switch to ChatGPT).

### 2. Projects home (`#/projects`)
Grid of project cards: thumbnail (chosen hero image or latest image, aspect-correct), name,
kind of video (`video_type` label from `/api/presets`) and, for adverts, the product, stage pill (human labels: "Brief", "Choosing concept", "Generating images",
"Pick a hero image", "Animating", "Pick a clip", "Ready to export"), updated time ("2 h ago"),
director cost. Card menu: Open, Rename, Duplicate, Delete (confirm). Search/filter by stage.
Big "New video" primary button. An empty state with a short explainer of the workflow
(Brief → Concept → Hero image → Motion → Export) as a visual 5-step strip.

### 3. New video wizard (modal or full page, 5 steps with progress, back/next, draft autosave)
1. **The idea**: a large "Describe your video" field (`brief.description`, e.g. "A short film
   about a lighthouse keeper") and the **kind of video** (`brief.video_type`, options from
   `/api/presets` `video_types`; may be left unset, the server guesses it from the description).
   A description alone is a valid brief. Only when the kind is **Advert**, also show product /
   subject name and key message.
2. **Look & tone**: tone as selectable chips (from `/api/presets`), style notes,
   "things to avoid"; audience only for adverts. **Platform** as visual cards showing the aspect-ratio frame
   (Reels/TikTok 9:16, Feed 4:5, Square 1:1, YouTube 16:9…). Picking one sets `aspect_ratio`;
   allow an override. Target total length (`brief.duration_seconds`, 3–60). Show the planned
   shot count next to it: `round(length / clip_seconds)` (advert: length minus the 2.5 s end
   card), e.g. 30 s at 3 s clips = 10 shots.
   Toggles for **End card** (`brief.end_card`) and **Ad copy** (`brief.ad_copy`); both default on
   for adverts and off for everything else, and follow the kind of video until the user changes them.
3. **Brand kit** (adverts only; skip this step for other kinds, or offer just a colour palette):
   brand name, tagline, CTA, colour swatches (add with a colour picker or hex, remove, reorder),
   logo upload (stored as a reference; set `brand.logo_reference_id`).
4. **References** (reuse and polish the existing upload experience): a large drop zone (drag &
   drop, click to browse, **paste images from the clipboard**), multiple files, per-file upload
   progress bars (use `XMLHttpRequest` to `POST /api/references/upload`), a paste-a-link field
   (YouTube, Vimeo, TikTok, Loom, image/video URLs, web pages). Each reference shows as a card
   with a thumbnail (image preview, inline muted video preview with scrubbing, or a link
   card with host favicon-style glyph), a **role** selector ("Product / subject", "Style / look",
   "Composition / framing", "Motion / camera move", "General") and a notes field ("match this
   lighting"), saved via `PATCH`. Remove with undo. Also let users pick from previously uploaded
   references (`GET /api/references`) in a "Library" tab. Show limits: images ≤ 25 MB
   (JPG/PNG/GIF/WebP/HEIC/AVIF), videos ≤ 500 MB (MP4/MOV/WebM/MKV/AVI).
5. **Models & review**: image models and video models as toggle cards from `/api/models`
   (name, tagline, strength tags, "~75 s each on this Mac" from `avg_seconds`, memory,
   licence note, **Installed / Missing (12.7 GB)** badge; missing models are disabled with a
   "How to install" popover showing the `download_models.py --models <id>` command with a copy
   button; `installed: null` = unknown, allow). Variations per model (1-3). A live estimate:
   "5 images ≈ 9 min, then 4 clips ≈ 26 min on your M1 Max". A summary of the brief. Primary button:
   **"Brief the director"** → `POST /api/projects` with `auto_concepts: true`, then navigate to
   the project.

### 3a. Choose the image models, then quick ones first (task 06c)
- **Before a video's first images**, the images screen shows "Choose your image models" in place of the
  empty grid (`GET /api/projects/<id>/images/choices`): one list with hairline dividers, the whole row
  clickable with a tick box, grouped "Quick models" and "Stronger models · Over 3 min per image". Each row
  has the model's style in a few words and "About N min per image · Not timed on this Mac yet" (or
  "Measured on this Mac"). A model's first picture also loads it from disk: once that was timed the row says
  "(the first one about N min more, to load the model)", and a time measured only on first pictures says
  "(timed only on first images, with loading the model)"; the footer's total counts the loading once per
  model. Models not installed sit in a collapsed "Not installed (N)" with their download
  size and the command (Copy command); the app never downloads them. The footer (`.action-bar`) says
  "4 images · About 8 min", "1 stronger model saved for later." and has **Make images** (disabled when
  nothing is ticked), which sends `POST …/shots/<sid>/images {models, remember: true}`. Nothing starts by
  itself. At 375 px the row stacks and the button is full width; from 700 px the time is right-aligned; the
  list is capped at 880 px.
- **After a round**, one notice above the grid (`GET /api/projects/<id>/images/plan`), never two:
  - *Warning* "These images could be better" when the review's best score is under 7: the main flaw in one
    line, "We can try the same models again with clearer instructions. About N min.", an optional
    "What's wrong?" input, **Try again with these fixes** (`POST …/images/fixes {comment}`), then "Or try
    Qwen-Image 2512. About 5 min per image, 20 min in total. We'll keep your earlier images." with
    **Try the stronger model** (`POST …/images/stronger {comment}`).
  - *Info* "No images approved yet" with **Try the stronger model** when nothing is approved.
  - While it runs: "Stronger images are on their way" with the time left, no button.
  - No stronger model installed: "A stronger model is available to install", its download size and command.

### 3b. Exploration round: approve several images, get example clips from all of them
Before the full shot list, the hero shot gets an **exploration round** (see "Exploration round" in
`docs/API.md`). The server owns it, so it carries on after a reload or with the page closed: the screens
only send requests and show what `project.exploration`, `project.pending` and `project.clip_rounds` say.
Never keep waiting steps in the browser.
- **Images of the idea** from several image models: `POST /api/projects/<id>/explore` (on Ben's Mac:
  Juggernaut XL and RealVisXL). Each card says which model made it.
- **Approve more than one**: Approve / Approved toggles `POST …/candidates/<cid>/approve`
  `{approved}`. **Reject** (`…/reject`, with a short Undo that sends `{rejected: false}`) hides it; the
  file is kept. Read approval from `candidate.approval` (`favorite` mirrors it for older screens).
- **Before starting clips, show the number of clips and the time**, because jobs run one at a time on
  the Mac: `GET /api/projects/<id>/clips/plan` → "4 example clips · about 7 min on this Mac, one at a
  time" (`clip_count`, `finishes_in_seconds`). Refetch it when approvals change.
- **Make example clips** → `POST /api/projects/<id>/clips`. 3-second clips from every approved image
  without clips, spread across the installed video models; with one video model (LTX-Video 2B) the
  clips of an image differ in movement: show `motion_summary` under the model name (a few words on what
  the take does, e.g. "Walks past the camera"; older clips: `motion_intensity` as "Low motion").
  A clip with `motion_check.barely_moves` shows "Barely moves" and a "Try again with more movement"
  button (`POST …/changes {more_movement: true}`); `motion_check.alike` adds "Looks like another take".
  Labels only: nothing is redone by itself. With `install.only_video_model` (GET /api/models) and every
  clip from it, a notice says "Both clips use LTX-Video 2B, the only video model installed" with its
  `add_hint`.
- While waiting: `exploration.clip_rounds[-1]` gives the round's `clip_count`, `status`
  (`planning` = the director is still writing motion prompts for `images_waiting`, `making`, `done`,
  `cancelled`) and counts; `clips_waiting` says how many approved images are still waiting for the
  director. **Cancel clips** → `POST …/clips/cancel` (finished clips are kept).
- **Clips**: group by the image they animate (`source_image_id`). Approve one or more
  (`…/approve`; the newest approval becomes the shot's picked clip), reject others (`…/reject`), and
  **ask for a change in words** per clip or for the approved images (`POST …/candidates/<cid>/changes`
  `{text}`): it waits in `project.pending` until the director is free, then a new take appears with
  `parent_id`.
- A director failure on a clip round is kept per image in `exploration.clip_rounds[].failed_images`
  (`last_error` is cleared when the next image starts). The clips screen shows the usual error notice
  for each failed image; "Try again" sends `POST …/clips {image_ids: [that id]}`. A round whose every
  image failed has `status: "failed"`. Sending the same `image_ids` again while their clips are on the
  way makes no duplicates.
  A `last_error` with `action: "video_prompts"` and an `image_id` that is on any round's failures
  (shown, dismissed or on a cancelled round) or waiting for the director again belongs to that round:
  never show it a second time as the general notice (`Logic.errorOnClipRound` in `app.js`).
- **The stronger model (task 06d).** With `install.stronger_video_model` (LTX 2.5), the clips screen shows an
  info notice after the quick clips: what it is, the time for a preview and for full quality (with the range
  while `timed` is false), the 5-second limit, that its sound is left out, and the licence in plain words with a
  link. "Try the stronger model" first fetches `clips/plan?models=ltx25_22b&quality=preview` and shows that time,
  then `POST …/clips {models: ["ltx25_22b"], quality: "preview", image_ids}`. Nothing heavy is ever started
  without a press. A preview clip has "Make it full quality" (the time in a confirm, then
  `POST …/regenerate {quality: "full", seed: "same"}`). While a heavy job runs, show its `stage` and, when
  `over_estimate`, "taking longer than expected" instead of a time (`Logic.runningText`). Built from the existing
  notice, button and clip-card styles; nothing new was designed.

### 3b2. Agree the theme (after the example clips; screens in task 09)
When the hero shot has at least one approved image **and** one approved clip, `project.stage` is
`"theme"`: the next step is agreeing the theme of the whole video. The API is ready (see "Theme" in
`docs/API.md`); the screens don't show it yet. Design decisions (layout, wording, visuals) are ChatGPT's.
- **Ask for it**: a primary button "Propose the theme" → `POST /api/projects/<id>/theme`. The server
  keeps the request (`project.pending`, `t: "theme"`), so after a reload show `theme.status: "writing"`
  ("The director is writing the theme…") and never keep a waiting step in the browser. Show the estimate
  first: `GET …/director/estimate?step=theme` (free with the offline director).
- **What to show** (`project.theme`): the look (`visual_style`, `palette`, `mood`, `setting`, `idea`),
  `lighting`, `camera_style`, the recurring people or objects (`recurring[]`: name + description), the
  image and video model for the rest (`image_model`, `video_model`, chosen from `model_choices`, which
  lists installed models only: never offer others), and the full shot list (`shots[]`, shot 1 = the hero
  shot already made), with the approved images and clips beside it. `note` is the director's one-line
  summary.
- **Edit any part** in place → `PATCH /api/projects/<id>/theme` with just the changed fields. Edits are
  allowed while the director is writing a revision and are never overwritten by it.
- **Ask for changes in words** → `POST …/theme/changes {text}`; `theme.requests[]` lists what was asked.
- **Approve** → `POST …/theme/approve {approved: true}`. Only the person approves; never send it
  automatically or as a side effect of another button. It is refused while `status` is `writing`: disable
  the button then. `approved: false` withdraws an approval.
- **Status badge** from `theme.status`: `proposed` "Waiting for your approval", `approved` "Approved",
  `needs_approval` "Changed since you approved it: approve again", `needs_proposal` "Written for another
  concept: propose a new theme" (only "Propose the theme" is offered), `failed` with `theme.error.message`
  and "Try again" (`POST …/theme`), `writing`. A budget stop has `last_error.reason: "budget"` as elsewhere.
- **A request that couldn't start**: when `theme.error.text` is set, show the message with the person's
  words and offer to send them again (`POST …/theme/changes {text}`).
- **The first shot stays first** until the theme is approved: don't offer dragging another shot above it
  (the API refuses with 400). **Never offer deleting it**, before or after approval (400): the theme and
  the rest of the video are made from its approved work. `project.hero_shot_id` names it.
- **The rest of the video is locked until the theme is approved**: starting images or clips on any shot
  after the hero shot answers 400 with a plain message. Lock those steps in the stepper while
  `stage` is `theme`, and say why. After approval the project's shots follow the theme's shot list.
- `GET /api/projects` summaries have `theme_status` for the home cards.
  Today's home-card chip (`STAGE_CHIP` in `app.js`) has no entry for the `theme` stage yet, so it
  shows the raw word: give it a label (e.g. "Theme to agree") when the theme screen is built.

### 3b3. Make the rest of the video (one action, after the theme is approved; screens in task 09)
When `theme.status` is `approved`, the next step is one action that makes every remaining shot (image,
then clip) and joins all the shots into one MP4. The API is ready (see "Build" in `docs/API.md`); the
screens don't show it yet. Design decisions (layout, wording, visuals) are ChatGPT's; these are the facts
the design has to carry.
- **Before starting, show the plan**: `GET /api/projects/<id>/build/plan`. It has the shot count
  (`shot_count`, `shots_to_make`, `shots_kept`), the models (`image_model.name`, `video_model.name`, from the
  approved theme: not chosen here), the time (`finishes_in_seconds`; a 30 s video is **over an hour** on the
  Mac, so say so plainly and that the page can be closed), the length it will come out at (`video_seconds`
  vs `requested_seconds`), the director's cost (`director.message`, `director.fits_budget`; with a CLI
  director, `director.plan: true` and `director.calls` Claude or ChatGPT calls on the plan, not money) and `message`.
  Refetch when music or the end card changes.
- **Options before starting** (all optional): music (an uploaded audio file: MP3, M4A, WAV…; references
  now accept audio, `kind: "audio"`), the end card (default `brief.end_card`), and, behind an "advanced"
  control if shown at all, how closely shots follow the approved image (`denoise` 0.3–1.0, default 0.7;
  lower = closer).
- **Start**: one primary button → `POST /api/projects/<id>/build {music_reference_id?, end_card?}`. The server
  runs everything: after a reload, a closed page or a restart, read `project.build` and show where it is.
  Never drive the steps from the browser.
- **Progress for the whole video**: `build.fraction` (0–1) and `build.counts` (made / failed / in progress /
  waiting), plus `GET …/build` → `remaining_seconds` for "about N min left". `build.shots[]` in order gives
  each shot's `state` (`waiting`, `image_prompts` = "writing the prompt", `image` = "making the image",
  `clip_prompts` = "directing the motion", `clip` = "making the clip", `done`, `failed`), its `progress` while
  an image or clip is being made, and `image_id` / `video_id` to show thumbnails as they arrive. `kept`
  shots (the hero shot, shots already made) are done from the start. `busy.message` says what the director
  is doing ("Writing the image prompt for shot 4 of 10").
- **Pause / Resume / Cancel**: `POST …/build/pause` (the job running now finishes; say so), `…/resume`,
  `…/cancel` (confirm; finished shots are kept, and starting again makes only what's missing).
- **Why it paused** (`build.status: "paused"`, `build.pause_reason`): `you`; `budget` (the monthly director
  limit: show `build.message` as is and link to Settings; Resume once the limit is raised); `plan_limit` (the
  Claude or ChatGPT plan's usage limit: show `build.message` as is, it says when the limit resets when known;
  Resume after that); `not_signed_in` / `not_installed` / `too_old` / `offline` (the CLI: show the message,
  which says what to do in Terminal; Resume when sorted); `busy` / `timeout` (the AI's servers are busy or a
  call was too slow: show the message; Resume in a minute); `model_unsupported` (the chosen ChatGPT model isn't
  available to the account: link to Settings); `theme` (the theme was changed: link to the theme
  step; Resume after approving it again, and the build follows the new theme).
- **A failed shot** (`state: "failed"`, `error`, `failed_step`): the other shots carry on; when they're done
  the build is `needs_retry` and `build.message` names the failed shots. Offer "Try again" on that shot
  (`can_retry` → `POST …/build/shots/<sid>/retry`).
- **Redo one shot**: on any finished shot (`can_redo`), "Make again" → `POST …/build/shots/<sid>/redo`
  `{from: "image"}` (new image and clip) or `{from: "clip"}` (new clip from the same image). Only that shot is
  made again, then the video is joined again; the old take stays in place until the new one is done.
- **Done**: `build.status: "done"`, `build.export_id` → the entry in `project.exports` (`file_url`,
  `duration`) for the player and Download. `failed` means the join failed (`build.message`, e.g. ffmpeg
  missing); Resume joins again.
- `GET /api/projects` summaries have `build_status` for the home cards (e.g. "Making the video · 40%").

### 3c. The planned look, the director's cost and the monthly limit (tasks 09 and 10)
The data is ready; the current screens only show the look (one muted line on the images screen).
Details in `docs/API.md` ("Look", "Director cost").
- **The look**: before a new video's first images the director plans its look from the description
  (style, palette, mood, setting, idea) in the same call as the image prompts; whatever the person
  already filled in on the concept is kept and the director only fills the gaps. Read it from the chosen
  concept: `visual_style`, `palette`, `mood`, `setting`, `idea`, with `look.stage` (`start` = first
  plan, `theme` = agreed after the clips, task 04) and `look.source`. While it is being planned,
  `busy.message` is "Planning the look and writing image prompts". The images screen shows
  "The look: <style> · <mood> · palette: … · <setting>." (`Logic.lookSummary`); a palette of colour
  names or hex values could become swatches.
- **Estimate before starting** (task 09): `GET /api/projects/<id>/director/estimate?step=images|clips|theme|video`
  (or `POST /api/director/estimate {step, brief}` before the video exists). Show `message`, or
  `cost_usd` as "about $0.17" with `total_calls`; `calls[]` has a `label`, `count` and `cost_usd` per
  kind of call for a "what's included" list. `provider: "offline"` costs nothing. `plan: true`
  (`provider: "claude_cli"` or `"codex_cli"`) means Claude or ChatGPT calls on the person's own plan: show
  `message` ("N Claude calls …" / "N ChatGPT calls … use your plan's usage limits"), never dollars, and no
  budget warning. `priced: false` means
  the chosen model has no known price (`cost_usd: null`): say so, don't show $0. Refetch when the models,
  variations or approvals change.
- **Monthly limit** (task 10): `GET /api/director/budget` or `settings.director_budget`: `spent_usd` of
  `monthly_budget_usd` this `month`, `remaining_usd` (null = no limit), `in_progress_usd`. An estimate's
  `budget.fits: false` means starting would be stopped: say it in plain words before the person
  clicks. Show the typical `cost_usd` as the estimate; each call is held at the most it can cost
  (`max_call_cost_usd`), so a step can be stopped while the typical total would still fit (`worst_case_usd` is what it needs: the typical total plus the most the last call can cost above its typical cost). The limit can be passed slightly when a dearer fallback model answers or the real input is longer than counted; say "about" rather than promising it is never passed. When a call is stopped, `last_error.reason` is `"budget"` and `last_error.message` already
  says what happened and what to do (raise the budget in Settings, use the offline director, or wait for
  next month); offer a link to Settings instead of "Try again" until the budget is raised. The budget is
  for the API director only: Claude CLI and ChatGPT (Codex CLI) calls never count against it. Their errors
  (`last_error.reason` `plan_limit` with `resets_at`, `not_signed_in`, `not_installed`, `offline`, `busy`,
  `timeout`, `bad_answer`, `model_unsupported`; `last_error.provider` says which) go in the same error notice
  with the message as is. Settings:
  `monthly_budget_usd` input (0 = no limit) and a meter; `director_model_priced: false` warns that the
  model can't be estimated or kept to a budget.

### 4. Project workspace (`#/p/<id>/<step>`)
Header: editable project name, the **stepper** (Brief · Concept · Hero image · Motion · Finish)
showing completed/current/locked steps (derived from `project.stage` and shot stages; every
unlocked step stays clickable), actions (Duplicate, Activity, Delete), and director spend
for this project. A right-hand **Director panel** (collapsible) shows the latest director
message: the busy state (`project.busy.message` with an animated "thinking" indicator and
elapsed time), review summaries, refine notes from `activity`, and `last_error` with a Retry
button for that action. An **Activity** drawer lists `project.activity`.

**Brief step**: the brief as an editable form (same fields as the wizard, `PATCH` on blur),
references manager, and "Ask the director for new concepts".

**Concept step**: concept cards side by side: title, logline, visual style, palette as
swatches (render names as neutral chips and hex values as colour dots), mood, setting,
"why it works", and the numbered shot list. Actions: **Choose this concept**, "New concepts"
(regenerate, with a confirm if one is already chosen), and "Write my own" (dialog posting to
`/concepts/custom`). The chosen concept is highlighted.

**Hero image step** (per shot, with **shot tabs** across the top: "Shot 1 · Hero", "Shot 2"…,
each tab showing a tiny thumbnail of its chosen image/clip and a status dot; "+ Add shot"):
- Shot description and camera (editable).
- **Prompt board**: one collapsible row per selected image model showing the director's
  prompt and negative prompt (editable textareas; edits are saved via `PATCH shots/<sid>`
  `image_prompts`). When empty, explain that the director will write them.
- Controls: model chips (toggle which models run), variations stepper, "Start from my photo"
  (pick a reference image → `init_reference_id`, with a "closeness" slider mapped to `denoise`
  0.35-0.85), and the primary **"Generate 5 images · ~9 min"** (`POST …/images`; send
  `reuse_prompts: true` when prompts exist so edits are used). Also "Use my own photo as the
  hero" (`…/images/from-reference`).
- **Candidate grid**: aspect-correct cards, grouped or sortable by model / score / newest, with
  a filter for favourites. Each card: the image; model name; seed; time taken; director score
  badge and crown on the director's pick; favourite star. States:
  - queued: skeleton with "Queued · #3 · starts in ~6 min" (from the queue), Cancel.
  - running: shimmer + progress bar + `stage` text + ETA, Cancel.
  - failed: error text (it may say a model is missing and show the install command; make that
    copyable) + Retry (regenerate).
  - done: hover toolbar with **Select as hero**, **Regenerate** (new seed), **Variations ×3**
    (`count: 3`), **Feedback** (popover: "Tell the director what to change…" → `feedback`),
    **Edit prompt & rerun**, **Upscale 2×**, Download, Delete.
- The chosen image gets an accent ring + "Hero" badge and a sticky CTA bar appears:
  **"Animate this image →"** (goes to Motion). On the hero shot's exploration round (3b), several
  images are approved instead and the bar reads **"Make example clips →"** with the clip count and time
  from `clips/plan`.
- **Review**: the director's summary as a card above the grid, plus "Ask the director to
  review" (`…/review {kind:"image"}`) when there are 2+ finished images.
- **Lightbox**: click opens a full-screen viewer with ←/→ navigation, zoom, details panel
  (model, prompt, negative, seed, size, time, review strengths/issues), and the same actions.
  **Compare mode**: select 2-4 candidates to view side by side; with 2, an A/B swipe slider.
- Upscaled images show "2× upscale" and link to their source.

**Motion step** (per shot): the chosen still large on the left (with "Change image" back to
the previous step). Right: video model chips with time estimates, the director's motion
prompts per model (editable; `video_prompts`), a **motion intensity** segmented control
(low/medium/high) for models like SVD, and **"Generate 4 clips · ~26 min"**. Clip cards
are muted, looping, autoplaying video players (`<video muted loop playsinline>`; if
`media_type` starts with `image/` it's a demo-mode GIF, so use `<img>`). Add a "Play all in
sync" toggle, a hover scrubber, and the same states and actions as images (select,
regenerate, variations, feedback, download, delete, director review). The chosen clip leads to
"Next shot" or "Finish". Give an honest heads-up: "Clips take a few minutes each. You can
keep working; we'll notify you." Use the Notification API (ask permission once) plus a
toast when a round finishes.

**Finish step**:
- **Storyboard timeline**: a horizontal strip of shots in order with their chosen clip
  (or still/placeholder if not done), duration labels, drag to reorder (`PATCH index`), click
  to jump to that shot, "+ Add shot". A total-length readout vs the brief's target length.
- **Preview player**: plays the chosen clips back to back in an aspect-correct frame, ending
  (only when the end card is on) with an **end-card preview** rendered in HTML/CSS (background = `end_card_color`, headline,
  CTA button, brand name). Safe-area guides toggle for 9:16 (UI overlays of TikTok/Reels).
- **Ad copy** (shown when `brief.ad_copy` is true; otherwise collapsed behind "Add titles &
  caption", where the same fields mean title, subtitle, closing line, caption and narration):
  "Write copy with the director" (`POST …/copy`), then editable fields for headline,
  tagline, CTA, caption (with character counts per platform), hashtags (chip input), voiceover
  script (with a words-per-second fit indicator against total length) and the end-card colour.
  Copy buttons on each field.
- **Export**: options (include end card, defaulting to `brief.end_card`; headline/CTA overrides, optional music from an
  uploaded audio reference; music shorter than the video is followed by silence and never shortens it) → `POST …/export`; exports list with status (rendering spinner / done
  with inline player + Download / failed with error). Also "Download all assets" (chosen
  stills and clips as individual downloads).

### 5. Queue (`#/queue`)
The running job on top with large progress, then pending jobs in order, each with project,
shot (or, for a picture of one thing the video needs, that thing's name: task 06f), model, kind, ETA and "finishes in". Cancel per job, "Cancel all" (confirm), link to the
candidate. An overall ETA. An empty state ("The GPU is idle").

### 6. Models (`#/models`)
Tabs: Image, Video, Upscale. Cards with name, tagline, strengths, licence (flag "check licence
before commercial use" when it says non-commercial), memory, average time on this Mac,
install status, missing files with sizes, and a copyable install command. "Refresh" calls
`/api/models?refresh=1`. A toggle per model for "use by default" (`PATCH /api/settings`
`default_image_models` / `default_video_models`). A note on Mac memory: with 32 GB, avoid
running the Wan 14B model.

### 7. Settings (`#/settings`)
Sections: **Connect your AI** (the panel of §8, in place), **ComfyUI** (URL with "Test connection" using `/api/health`, device and memory info,
**Demo mode** toggle explaining placeholder outputs), **Director** (provider, with the labels in
`presets.director_provider_labels`: Auto (Claude on your plan when signed in, else ChatGPT on your plan when
signed in, else offline; Claude first when both are) / Claude on your plan (`claude_cli`) / ChatGPT on your plan
(`codex_cli`) / Claude API with a key (`claude`, an optional extra) / Offline. A video keeps the AI it started
with under Auto; a project-level "use ChatGPT / use Claude for this video" control can call
`POST /api/projects/<id>/director` (see API.md "A video keeps its director"). For ChatGPT: its status line
(`health.director.codex_cli`), model (`director_codex_model`: empty = the CLI's own default, recommended; a
free-text model name otherwise), effort (`director_codex_effort`: default / minimal … xhigh), the program path
(`codex_cli_path`, optional); ChatGPT calls and tokens this month. There is no OpenAI API key field. For the Claude CLI: its status line (`health.director.claude_cli`), model select `opus`
(default), `sonnet`, `haiku` (uses the plan's limits most slowly), `fable`, the program path
(`claude_cli_path`, optional) and the time limit; Claude calls and tokens this month. For the API only: model
select with `claude-opus-5` (default), `claude-opus-5-6` (newest Opus, cheaper),
`claude-sonnet-5-6` (cheaper), `claude-haiku-5-5` (cheapest) and the others in `PRICING`, API key password
field with "Saved (…abcd)" state and a Replace button, spend this month vs budget meter, budget input. The
Claude effort select is shared by both Claude directors; ChatGPT has its own. An API key is never needed to
use Claude or ChatGPT), **Generation defaults** (clip length,
variations, concepts count, auto-review toggle, free memory between stages
toggle), **Appearance** (theme). Save each setting optimistically with a subtle "Saved" tick.

### 8. Connect your AI (task 06b; a panel, shown in a dialog now and on Settings in task 10)
Signing in to Claude or ChatGPT from the app, instead of Terminal. Routes: `GET /api/ai`,
`POST /api/ai/sign-in`, `POST /api/ai/sign-in/cancel`, `POST /api/ai/terminal` (API.md "Connect your AI");
the director choice is `PATCH /api/settings {director_provider}`. Design by ChatGPT on the task 07 look;
built in `studio/static` as `AiPanel` (app.js) and `.ai-*` (styles.css).
- **Opened from** the top bar button (every screen, so the start screen too): a yellow dot and "Connect your AI"
  until an AI that plans the videos is ready, then a mint dot and "Claude · Pro" / "ChatGPT" (the plan when the
  program gives it). Between 761 and 1023 px it is the dot and "AI" (the full words are its label and tooltip),
  so the top bar keeps one row; on a phone "Connect AI" or the AI's name. And from every director notice that says the director isn't
  installed, is signed out or can't be reached (`last_error.reason` `not_installed`, `not_signed_in`, `offline`,
  or those words in the message): a "Connect your AI" button next to "Try again", which opens the panel on that
  AI's card.
- **Container**: a centred dialog 600 px wide (max 90 % of the height, the body scrolls, Esc or × closes); full
  screen on a phone (≤ 600 px), with safe-area padding. The panel (`AiPanel.panel()`) doesn't depend on the
  dialog: task 10 puts the same panel on the Settings screen.
- **Who plans your videos?** A three-way choice: Auto (Claude first, then ChatGPT) / Claude / ChatGPT, yellow
  outline and check on the chosen one, saved at once. A line under it says who plans now ("Claude plans your
  videos. Videos you've started keep the AI they began with.") or what's wrong ("No AI is connected yet, so the
  free templates plan your videos. Sign in below."). With the API director or the templates chosen in Settings,
  none is ticked and the line says so.
- **A card each for Claude and ChatGPT** (names in plain text, no logos; the program name, "Claude Code" /
  "Codex", under it) with a chip on the right: Checking (spinner) · Not installed · Signed out (yellow) ·
  Signing in (spinner) · Ready (mint check) · Can't use this login (coral: signed in with a pay-per-use key).
  - Not installed: "Install Claude Code to use Claude: run this command in Terminal.", the official command
    (`program.install.command`) with Copy, "Installation guide" (the official page, a new tab), "Watching for the
    install…" (the panel checks every 2 s and the card changes by itself), and the other official way. The studio
    never downloads or runs an installer.
  - Signed out: "Sign in through your browser with your Claude account." and **Sign in** (solid yellow only on
    the first AI not ready when none is ready; otherwise an outline button).
  - Signing in: "Finish signing in in your browser." and that the card turns ready by itself; Cancel. Below,
    "Browser showing a code, or no page opened?" with **Open Terminal** (on a Mac; elsewhere the command to run):
    a code is pasted into Terminal, never into the studio. After Open Terminal the card says it is waiting for
    Terminal and turns ready by itself.
    While a sign-in runs or Terminal is being watched, the page checks every 2 s even with the panel closed,
    so the top bar and the notices turn ready by themselves too.
  - Ready: "Connected with your Pro plan." (or "with your plan").
  - A sign-in that failed or timed out says so on the card (coral) with the Terminal help; a cancelled one says
    "Sign-in cancelled. Nothing was changed."
- **Footer**: "This uses your own Claude or ChatGPT plan. No API key is needed. Video Studio never sees your email,
  password, sign-in codes or tokens: you sign in on the company's own page." and "How to sign out":
  `claude auth logout` / `codex logout` in Terminal (signing out stays in the official programs).
- The top bar keeps one row at every width (it tightens a little under 1024 px and 420 px). Toasts show inside
  the dialog while it is open.

## Interaction details that matter
- Optimistic UI where safe (favourite, select), but re-sync from the server response.
- Each async action disables its button and shows inline progress until the project updates.
- Keyboard: `N` new video, `G` generate (in a step), `←/→` in lightbox, `Enter` select, `F`
  favourite, `C` compare, `Esc` close, `?` shortcut help.
- Friendly time formatting ("~4 min", "1 h 10 min"), relative timestamps, costs as "$0.04".
- Empty/loading/error states for every view. No blank screens.
- Don't block the UI during long jobs. Users should be able to edit copy or start another
  project while the queue runs.
- Confirm destructive actions (delete project/candidate/shot, cancel all).
- Use the project's `aspect_ratio` for every frame, skeleton and placeholder so the layout
  never jumps.
- The backend runs jobs one at a time. Show queue position on waiting cards.

## Deliverable format
Return the three files in full, each wrapped exactly like this (no other text between files):

```
=== FILE: index.html ===
...contents...
=== END FILE ===
=== FILE: styles.css ===
...contents...
=== END FILE ===
=== FILE: app.js ===
...contents...
=== END FILE ===
```
Write complete, working, production-quality code. No placeholders and no "TODO: implement".
If you must cut something, keep the core flow (wizard → concepts → images → pick → motion →
pick → finish/export, with live updates) rock solid and polished.

## Idea and Images pages (task 06f)

Page one is "What’s the video?": "Your idea" (required; empty says "Tell us what the video is about."),
"Who or what must be shown?" (comma between each), "Setting", and "More details" with "What happens?",
"Mood or style", "Anything to avoid?", "Product", "Brand" and "Closing message". The button is "Continue
to images". Uploads, links and style or motion references stay on the form as before.

Page two (Images, still step 1 of the bar). The idea is read once, straight after "Continue to images";
opening the page never calls the director. If reading failed or the director was busy, a notice offers "Try
again" (and "Make images of the whole idea"). While reading: "<ChatGPT|Claude|The director> is reading your
idea…" (Claude for the Claude CLI and the Claude API director, ChatGPT for the Codex CLI). The bottom bar
then says "Reading your idea…" or "We couldn’t read your idea yet." with no button; it says "Every thing
has a picture." only when the list has things and each one is approved.

Plan (states 03–06): "Check what’s in the video before you make any pictures." A table at 1440 px (icon,
Name, Description, "Your photo · Optional", bin), stacked rows at 1023 px and under. Rows keep their inputs
across live updates, so typing and focus survive; every edit sends the whole list as it is on screen, so a
second edit never undoes the first. The bin removes with Undo in a toast. "Add another" adds a blank row, up
to 6 ("The list is full: up to 6 things. Remove one to add another."). The model choice is open under the
list, headed "Image models for these pictures" ("Each ticked model makes one picture of each thing."): the
quick models, then "Stronger models" (marked "Stronger, slower"), each with its time per picture, and a line
naming the chosen models with the count and time, e.g. "With Z-Image Turbo and FLUX.2 klein (two quick
models; tick others to change): 4 pictures · about 6 min on this Mac". Every ticked model is used. Without a
choice of the person's own it is two quick ones (or the choice remembered for this video, leaving out models no
longer installed; none left: two quick ones). A ticked model that isn't installed is named "(missing)" in the
line, and "Make pictures" then says plainly which to untick. The bottom bar has
the one "Make pictures" button with "N pictures · about X min on this Mac" and "Upload a photo and we’ll use
it instead." The count and time come from the server (`GET things/pictures?models=`); until it answers the
bar says "Working out the time…". If the server can't answer, the bar says "Couldn’t work out the time
(<reason>). Trying again…", the button stays usable, and it asks again after 2 s, 4 s, 8 s… (at most a
minute apart), never on every update. The old "Make images" chooser and its button are hidden while the list
is shown.

Choose (07–11): summary cards link to each group ("Choose one", "Approved", "Your photo"), "N of M chosen".
Each group: title, description, state, then picture cards (model name, "Reject" with Undo, "Approve" /
"Approved", "Ask for a change" opening a field with "Send": a new picture with the change, the original
kept; the words go to the director as feedback, the prompt isn't lengthened by them) and an "Upload your own" drop tile (wrong type: "That file type can’t be used. Choose a JPG, PNG, GIF,
WebP, HEIC or AVIF photo."; over 25 MB: "Choose a photo up to 25 MB."; any earlier approval stays). A failed
picture says "Picture failed" with the reason in plain words, "Remove" (with Undo, as scene and whole-idea
pictures have) and "Try again" for that picture alone. A missing model's Terminal command is not in the
card's words: it is behind "How to get this model" (the command with Copy). "Make more" (a thing with no
picture approved and none on its way) opens the same model choice for that thing, stronger models
(Qwen-Image) included with their time, the line with its count and time, "Make N pictures" and "Cancel";
the choice is remembered for this video, so the next "Make more" starts from it. A thing whose words changed after
approval says "You changed the words after approving this picture, so it may no longer match." with "Make
new pictures". Three columns at 1440, two with the upload tile first at 768, one at 375.

Finish (12–17): the bar's button becomes "Make scenes" once every thing is chosen. Scenes appear in the
usual image grid; above it, a chip per approved thing ("Change") goes back to its group. A scene's card
lists each thing that doesn't match its approved picture, one plain line each. No combining model: a notice
with the size and command, "View download" (when the model has a page), "Check again" and "Carry on with
one picture of the whole scene", and "We’ll use your words alone. The picture may look different." One
thing (the red fox): no list and no scenes.

Page one still has uploads, links and style or motion references on the form, so nothing that exists today
became unreachable; moving the upload box to page two as the design shows is not done yet.

Light theme: yellow is kept for fills (the primary button, chips, the progress fill in dark) and for text
only in the dark theme. In the light theme every yellow text, link ("Add another", "Choose one", "Ask for a
change"), selection border and the step bar's current step use `--primary-text`, a dark amber (#7A5C00,
5.8:1 on the canvas, 6.3:1 on white: WCAG AA). The things panel uses the theme's own tokens, so the thing
icons are dark on a light square in the light theme and light on a dark square in the dark one.

## ComfyUI off (task 06g)

While ComfyUI can't be reached nothing starts. The images page (list and groups included) and the clips
page show a warning notice above the work: "ComfyUI isn’t running. Open it, and this carries on by itself."
with "N pictures or clips of this video are waiting. Nothing has started yet." and "Check again".
Each waiting card says "Waiting for ComfyUI" ("Starts once ComfyUI is open" on image and clip cards). When
ComfyUI answers, the notice goes and the work starts by itself. A picture that had to use another model says
so in its note ("FLUX.1 schnell isn't installed in your ComfyUI, so this was made with Z-Image Turbo
instead.").
