# Video Studio

A local video studio for your Mac. You describe a video in plain words (an advert, a short
film, a music video, an explainer, a documentary piece, a social clip...) and it plans it and
makes professional-looking **stills and short video shots**, keeping costs down:

- **A frontier AI (Claude or ChatGPT, whichever you have) is the creative director.** Sign in with your own
  Claude or ChatGPT plan and no API key is needed. It reads your brief and references,
  pitches concepts with shot lists, writes a tailored prompt for every model, reviews the
  results with vision, writes motion direction and (for adverts) ad copy, all worded
  for the kind of video you asked for. A 15 s video is a handful of small API calls (typically **$0.20–0.60** with Claude Opus 5, less with Sonnet).
  Most calls are per shot (image prompts, review, motion prompts), so the cost grows with the length:
  a 60 s video at 3 s clips is about 20 shots and can cost roughly four times as much (about $1–2.50 with Opus).
- **Open-source models in ComfyUI do the rendering**, free and on your own machine.

```
 Brief + references ──► Director: 3 concepts ──► pick one
        │
        ▼  (per shot)
 Director writes 5 prompts ──► 5 image models render ──► Director reviews ──► you pick the hero image
        │
        ▼
 Director writes motion prompts ──► 4 video models animate it (~3 s each) ──► you pick a clip
        │
        ▼
 Optional copy (headline, CTA, caption, voiceover) ──► export: clips (+ end card) as one MP4
```

Concepts get enough shots to fill the length you ask for at the clip length setting: a 30 s
short film at 3 s clips is planned as 10 shots. Adverts also get an end card and ad copy by
default; for other kinds of video both are optional and off by default.

Everything is planned around a **MacBook Pro M1 Max** (Apple silicon, Metal/MPS, unified memory).

## What's included

- **Creative flow**: brief wizard (a plain description and the kind of video, length, tone,
  platform presets that set the aspect ratio; for adverts also product, message, audience and a
  brand kit with colours/tagline/CTA/logo) → director concepts (or
  write your own) → multi-shot storyboard → image round → video round → copy → export.
- **Reference uploads** (from the first version): drag-and-drop, paste or browse images/videos,
  or paste links (YouTube, Vimeo, TikTok, Loom, web pages). Tag each one (product, style,
  composition, motion) and add notes. The director **sees** image references (and a frame from
  video references) when writing concepts and prompts. You can also:
  - start generation **from your own product photo** (img2img, adjustable closeness), or
  - drop your own photo straight in as the hero image and go straight to animation.
- **Image round**: 5 models side by side (Juggernaut XL, RealVisXL, DreamShaper XL Lightning,
  FLUX.1 schnell, FLUX.1 dev), each with a prompt written for that model's style. Variations,
  re-roll, "tell the director what to change" (it rewrites the prompt after looking at the
  result), prompt editing, favourites, 2× upscale, and automatic director scoring plus a pick.
- **Video round**: 3-second image-to-video clips from LTX-Video (distilled + full),
  Wan 2.2 5B and Stable Video Diffusion (Wan 2.1 14B optional), each with its own motion prompt.
  **LTX 2.5 (22B distilled)** is there as the stronger model for when the quick clips aren't enough: it never
  runs by itself, only when you choose it or press "Try the stronger model", and the time is shown first.
  Motion prompts describe the idea's main action, already moving in the first second, with a camera
  move that fits; several takes from one image get clearly different movements ("Walks past the
  camera", "Turns and heads away"). After each clip the studio measures how much it moves (ffmpeg): a
  nearly still clip is marked "Barely moves" with a "Try again with more movement" button, and two
  takes that look alike are marked (labels only; nothing is redone by itself). The review sees four
  frames of each clip in order. LTX-Video's start-image strength and LTXVPreprocess compression can be
  tuned per model (`model_params`); `scripts/real_test.py --sweep` compares settings on your Mac. See
  [docs/WORKFLOWS.md](docs/WORKFLOWS.md) for how each workflow compares with ComfyUI's official examples.
- **The rest of the video in one action**: once the theme is approved, one button makes every remaining
  shot (image, then clip) and joins them into one MP4 of the requested length, with optional music.
  Pause, resume, cancel, retry a failed shot, redo any single shot; it carries on after a restart
  (see "Making the rest of the video" below).
- **Finish**: optional ad copy (or titles and narration), optional end card, and ffmpeg export that stitches the chosen shots into one MP4
  (music shorter than the video is followed by silence; it never cuts the video short).
- **Queue** with live progress (from ComfyUI's websocket), ETAs learnt from your Mac's real run
  times, cancel, and automatic recovery after a restart.
- **Models page data**: install status per model (read from your existing ComfyUI), files used under other
  names, missing files with sizes and licences, and a one-line download command. Nothing downloads by itself.
- **Demo mode**: placeholder outputs with no ComfyUI, for trying the flow or working on the UI.
- **Claude on your own plan**: the director runs through the Claude CLI (Claude Code) you already have signed in
  on your Mac, on your Claude Pro or Max plan. No API key, nothing billed per use (see "Director settings").
- **Offline director**: template prompts with no Claude at all, so it works for free too.
- Live updates to the browser over Server-Sent Events.

## The UI is built by ChatGPT

As requested, the browser UI is designed and written by **ChatGPT**. This repo holds the
finished backend, the API contract ([docs/API.md](docs/API.md)), and a detailed design brief
([docs/UI_BRIEF.md](docs/UI_BRIEF.md)) covering every screen, state and interaction. To
generate the UI:

```bash
# Option A: OpenAI API
export OPENAI_API_KEY=sk-...
python3 tools/generate_ui.py                       # OPENAI_MODEL=... to choose the model (default gpt-5)
python3 tools/generate_ui.py --revise "make the queue a slide-over panel"   # iterate

# Option B: the ChatGPT app
python3 tools/generate_ui.py --print-prompt | pbcopy     # paste into ChatGPT
pbpaste > reply.txt && python3 tools/generate_ui.py --from-file reply.txt
```

The files are written to `studio/static/` (the old UI is backed up to `data/ui_backups/`).
Until you run it, `studio/static/` still holds the original simple request form from the
first version.

## First real run on the Mac (one command)

Start your ComfyUI the way you usually do, then from this folder run:

```bash
./scripts/setup_mac.sh && .venv/bin/python scripts/real_test.py --photo "/path/to/any/photo.jpg"
```

- `setup_mac.sh` finds the ComfyUI **already on the Mac** (the running one wins), saves its folder in
  `data/settings.json`, sets up the studio's own Python, and lists which models are installed and which are missing.
  It doesn't pull, reinstall or change your ComfyUI, and it downloads no models.
- `real_test.py` makes one image and one 3-second clip through the studio's own pipeline, then prints how long each
  took, where the files are, and any error in plain words. If no image model is installed, it uses your
  `--photo` as the image instead (so on a Mac with only LTX-Video 2B it still tests the whole clip step).
  It runs in `data/real_test/`, so it never touches your projects, and it uses the free offline director
  (add `--director` to use your Claude director: the Claude CLI on your plan, or the API key if you chose
  that; a key stays in `data/settings.json` and is never copied into `data/real_test/`). A report is saved to `data/real_test/last_report.json`. Each step has a time limit
  (`--timeout`, default 45 min), including waiting for the job to be picked up.

> **Status:** this has only been tested against a fake ComfyUI (see `tests/test_local_comfy.py`).
> The first real run on the M1 Max still has to be done.

**One real 3-second LTX 2.5 clip** (the heavy model; expect 20–60 min for full quality, 6–25 min with
`--quality preview`; nothing else should be running in ComfyUI):

```bash
.venv/bin/python scripts/real_test.py --use-photo --photo "/path/to/photo.jpg" --video-model ltx25_22b --quality full
```

It checks the free memory ComfyUI reports first, asks ComfyUI to free memory, and stops with a plain message if
there still isn't about 32 GB free. The time limit for this model is 3 hours (`--timeout` changes it).

## Using the ComfyUI you already have

```bash
./scripts/setup_mac.sh                                    # find it (running one first), record it, set up the studio
./scripts/setup_mac.sh --comfy-dir "/path/with spaces/ComfyUI"   # say which one (quotes keep spaces safe)
./scripts/setup_mac.sh --models-dir "/Volumes/AI Drive/models"   # models live somewhere ComfyUI doesn't look yet
./scripts/setup_mac.sh --install-comfyui                  # only if you have none: installs a fresh one in ~/ComfyUI
./scripts/setup_mac.sh --with-gguf                        # add the ComfyUI-GGUF node (needed by FLUX / Wan 14B)
./scripts/setup_mac.sh --update-comfyui                   # git-pull your ComfyUI (off by default)
python3 -m studio.local_comfy                             # just show what it finds (read-only)
```

How it picks: a folder you name (`--comfy-dir`, or `comfy_dir` in Settings) → the ComfyUI that's **running**
(matched by its command line or the folder it runs from, then its version against each install's
`comfyui_version.py`) → the only one found. A folder you named only takes the running ComfyUI's model-folder options
when it is matched by its command line or the folder it runs from; a matching version alone isn't enough. It looks in `~/ComfyUI`, `~/Documents/ComfyUI`, the ComfyUI desktop app, Pinokio, and searches three levels
into your home folder (so `~/Some-Folder/<name>/` installs are found). **If it finds several and none is running,
it uses the one last seen running** (`data/comfy_launch.json` keeps when each install was last seen, however it was
started: from Terminal, e.g. with `--models-directory`, or by the ComfyUI desktop app with
`--extra-model-paths-config` and a relative `main.py`). If that can't be told (none of them seen yet), it lists
them, says so, and prints the exact command for each, e.g.
`COMFY_DIR="/Users/ben/ComfyUI-Installs/Personal Video" ./scripts/start.sh`; it never guesses. Paths with spaces
work everywhere.

Models are read from that install's `models/` folder **plus every folder in its `extra_model_paths.yaml`** (for
example a models folder shared by several installs). Like ComfyUI, the studio reads that file only from the code
folder (next to `main.py`), never from a `--base-directory` folder. If you point ComfyUI at a shared folder on its command line
instead (`--extra-model-paths-config …` or `--base-directory …`), the studio reads that from the running ComfyUI
(`/system_stats`) and remembers it in `data/comfy_launch.json`, so it still knows when ComfyUI is off. When ComfyUI
is running, the studio asks ComfyUI itself which files it can load; when it's off, it scans those folders, so the
status is still shown. A ComfyUI answering on port 8188 (a git checkout) or 8000 (the desktop app) is found either way.

`./scripts/start.sh` then starts the studio against that ComfyUI: it uses a running ComfyUI as is (and remembers
how it was started), otherwise starts the recorded install with its own venv and the options it was last seen
with (or opens the desktop app, called "ComfyUI" or "Comfy Desktop"; if neither is there it starts the install
from Terminal). The desktop app may answer on 8188 (as "Personal Video" does on Ben's Mac) or 8000: `start.sh` waits
for `COMFY_PORT` if you pass one, else for the port that install answered on last time (`data/comfy_launch.json`) or
whichever of 8188 and 8000 answers as ComfyUI first, and points the studio at that one (on 8000 the studio moves to
8010). If none answers within two minutes it says what to do, and if the ComfyUI that answered is a different
install from the one chosen it says so. **If it has never seen your
ComfyUI running, it won't start it without your shared models folder:** it asks you to start ComfyUI the way you
usually do once, then run `./scripts/start.sh` again. (`COMFY_START=plain ./scripts/start.sh` starts it with no
extra options.) A ComfyUI installed by `setup_mac.sh --install-comfyui` is recorded as started with no extra
options, so `start.sh` starts it straight away. With two installs (say `~/ComfyUI-Installs/ComfyUI` and
`~/ComfyUI-Installs/Personal Video`) and none running, `start.sh` starts the one last seen running, with the options
it had then (or opens the desktop app if that is what started it last time); when it can't tell which, it says so
with the `COMFY_DIR="…" ./scripts/start.sh` command for each and stops, rather than open the studio without ComfyUI.
Both scripts run with the bash 3.2 that comes with macOS.

**When ComfyUI is off** (closed, or still starting), the studio starts no pictures or clips. What you ask for is
kept waiting, each card says "Waiting for ComfyUI", and the page says "ComfyUI isn't running. Open it, and this
carries on by itself." with a "Check again" button. The studio asks every few seconds; once ComfyUI answers it
looks again at which models are installed, and nothing runs with a model whose files are missing: work chosen
while ComfyUI was off gets an installed model of the same kind instead (the card says which, e.g. "FLUX.1 schnell
isn't installed in your ComfyUI, so this was made with Z-Image Turbo instead."); a model you ticked while ComfyUI
answered fails with a plain message naming the missing files. A job ComfyUI drops because it was closed goes back
in the queue instead of failing. (In demo mode, `VIDEO_STUDIO_DEMO_COMFY_OFF=/path/to/flag` pretends ComfyUI is off
while that file exists.)

### Which models are installed (nothing is downloaded for you)

```bash
.venv/bin/python scripts/models_status.py        # installed / missing, with size and licence for each
```

- **Rounds use installed models only.** A round with no models chosen uses the installed default models, so
  one missing model doesn't fail the round. (Setting `only_installed_models: false` turns this off.)
- **Files under other names are used.** If your file name differs from the one in `studio/models.py` (e.g. an
  LTX-Video 2B checkpoint saved as `ltx-video-2b-v0.9.1.safetensors`, in a subfolder), the studio matches it by
  pattern and says so ("using your … for …"). With several versions, the newest is used; an older one is still
  used if it's all you have, with a note that the studio's LTX-Video 2B workflow was made for 0.9.5 (0.9.8 for
  the distilled one). Look-alikes with different settings are not used: LTX 2.x files are never taken for
  LTX-Video 2B (LTX 2.5 has its own entry), nor LTXV 13B, Lightning/Hyper SDXL variants, or fp8 diffusion weights
  (Metal can't run float8). The **int8-convrot** builds (ComfyUI's own int8 format) are fine: LTX 2.5's int8-convrot
  transformer and Gemma text encoder have run on the Mac. An fp8 text encoder is used only if there's no fp16 one.
- **Pin a file by hand** in `data/settings.json`:
  `"file_overrides": {"ltx-video-2b-v0.9.5.safetensors": "my-ltx-2b.safetensors"}`.
- **No image model installed?** The app says so plainly ("there's no image step on this Mac yet"), names the five
  image models to choose from with size and licence (FLUX also needs the ComfyUI-GGUF add-on), and you can add your
  own photo as each shot's image and go straight to the clips.
- When you decide to fetch something: `.venv/bin/python scripts/download_models.py --models <id>` (into your
  existing models folder; files you already have, even under another name, are skipped. So are files that are
  already in the folder but that ComfyUI hasn't loaded yet; it tells you to restart ComfyUI instead).
  Stable Video Diffusion is a gated download: accept its licence on Hugging Face and `export HF_TOKEN=hf_...` first.

### Other commands

```bash
claude                                      # once: sign in to Claude Code with your Claude plan (then /exit)
./scripts/start.sh                          # the studio against your ComfyUI, opens http://127.0.0.1:8000
./scripts/start.sh --mock                   # demo mode, no ComfyUI needed
.venv/bin/python scripts/download_models.py --preset starter   # only when you decide to (~30 GB)
.venv/bin/python scripts/download_models.py --preset recommended   # the default models (~130 GB; leaves out
                                            # Qwen-Image 2512, 40 GB and untested on a Mac: --models qwen_image_2512)
```

### Why these models (Apple-silicon planning)

| | Model | Why | ~Time on M1 Max |
| --- | --- | --- | --- |
| Image | Juggernaut XL v9 | photoreal products & people | ~2 min (measured: 1 min 59 s at 1344×768) |
| Image | RealVisXL V5 | natural, cinematic realism | ~2 min |
| Image | DreamShaper XL Lightning | fast, stylised | ~40 s |
| Image | FLUX.1 schnell Q8 (GGUF) | best prompt-following, renders text | ~3 min |
| Image | FLUX.1 dev Q8 (GGUF) | finest detail (non-commercial licence: check terms) | ~11 min |
| Image | Z-Image Turbo (bf16 file, run in fp16) | best quick model for people, hands and things they hold or eat | ~2–3 min (not timed yet) |
| Image | FLUX.2 klein 4B distilled | quick, follows the prompt closely; can use the approved picture as a reference | ~1–2 min (not timed yet) |
| Image | Qwen-Image 2512 Q8 (GGUF) + 8-step Lightning LoRA (stronger, slow) | the strongest at people, hands, eating and text | ~10–30 min (not timed yet) |
| Image | Animagine XL 4.0 (SDXL, off by default) | anime and illustration | ~2 min (not timed yet) |
| Video | LTX-Video 2B distilled | smooth camera moves | ~6.5 min per 3 s clip (measured: 6 min 24 s at 768×448) |
| Video | LTX-Video 2B full | more detail | ~20 min |
| Video | Wan 2.2 TI2V 5B | most realistic motion that fits comfortably | ~25 min |
| Video | Stable Video Diffusion XT | subtle, faithful motion | ~8 min |
| Video | Wan 2.1 I2V 14B Q4 (off by default) | top quality, heavy | ~1 hour |
| Video | LTX 2.5 22B distilled int8 (heavy, only when chosen) | the strongest motion and detail; 3–5 s | preview ~12 min, full ~40 min (not yet timed: 20–60 min) |

The two measured times come from a real run on an M1 Max, one job at a time; the others are scaled
from them and still rough. As soon as a model has run on your Mac, its own average is used instead.

- **Image models: quick ones first (task 06c).** An image model is *quick* when one picture takes under
  `heavy_image_seconds` (Settings, default 180 s = 3 min), measured on this Mac once it has run
  (`data/model_stats.json`), else from its starting estimate (shown as "not timed on this Mac yet"). A model's
  first picture after the studio starts, after another model or after memory is freed also loads it from disk,
  so that time is kept apart: it never makes a quick model heavy (only pictures with the model already loaded
  decide), and the screens say how much longer a first picture takes. FLUX.1 dev (~11 min a picture) is heavy
  by this rule, so it is kept out of first rounds and offered as the stronger model when Qwen-Image 2512 isn't
  installed (its licence is non-commercial, so it is never suggested as a download). Before a
  video's first images you tick the models (remembered for the next video); only the quick ticked ones run
  first. When no picture is approved, "Try the stronger model" (Qwen-Image 2512) is offered with its time; it
  never starts by itself and keeps the earlier pictures. When the director's review finds no picture good
  enough (best score under `review_good_enough`, default 7), the screen says the main flaw and offers "Try
  again with these fixes". For ideas with people eating, drinking or holding things, the older SDXL models
  aren't ticked once a better model is installed.
- **Time every image model on this Mac:** `.venv/bin/python scripts/real_test.py --time-images` makes two
  pictures per installed image model (the burger idea by default, `--prompt` to change it, `--models a,b` to
  pick): the first loads the model and is saved as a first (cold) time, the second is its time per picture and
  decides quick or stronger. `--one-picture` makes only the first (which then doesn't decide). It saves the
  times for the app and writes a side-by-side `compare.html`.
- **Image model licences** (all allow commercial use, none is gated):
  Z-Image Turbo [Apache 2.0](https://huggingface.co/Tongyi-MAI/Z-Image-Turbo);
  FLUX.2 klein 4B [Apache 2.0](https://huggingface.co/black-forest-labs/FLUX.2-klein-4B);
  Qwen-Image 2512 [Apache 2.0](https://huggingface.co/Qwen/Qwen-Image-2512);
  Animagine XL 4.0 [CreativeML OpenRAIL++-M](https://huggingface.co/cagliostrolab/animagine-xl-4.0) (use
  restrictions apply). Left out: FLUX.3 klein (commercial use only under conditions, gated, no fp16 path in
  ComfyUI) and Qwen-Image 2.1 (research licence).
- **Downloads:** `python3 scripts/download_models.py --models z_image_turbo,flux2_klein_4b` lists each file
  and its size, the total (shared files counted once: 28.8 GB for these two) and the free disk space, and asks
  before starting (`--yes` to skip the question). It stops if the disk is too full.
- **No fp8 weights anywhere.** The MPS backend can't run float8, so everything is fp16/bf16,
  GGUF-quantised (FLUX and Wan 14B through the ComfyUI-GGUF node) or ComfyUI's int8-convrot (LTX 2.5).
- **Quick before heavy** (`studio/tiers.py`, shared by images and clips). Quick models make the example clips;
  heavy ones (LTX 2.5, Wan 2.1 14B) are never in a round you didn't pick them for, not even from the default
  list. LTX 2.5 first makes a **preview** (the first stage only, 512×288 for 16:9, enough to judge the movement);
  "Make it full quality" on a preview makes the same take at 1024×576. Each quality keeps its own measured time.
  Clips are at most 5 s (6 s ran out of memory), and its sound is left out of the exported video for now.
- **Long jobs.** A heavy job can take over an hour. Progress follows the workflow's phases (the decode at the
  end sends no progress, so the bar holds there and the time left comes from the time spent); the queue says
  when a job runs past its estimate; cancel works throughout; ComfyUI not answering for up to 10 minutes is
  waited out; each job's time limit (3 h for LTX 2.5) counts from when ComfyUI starts it. Before a heavy job
  the studio reads ComfyUI's free memory, asks it to free memory, and stops with a plain message if there's too
  little. It never restarts ComfyUI itself.
- **LTX 2.5 licence** ([LTX-2.x Community License](https://github.com/Lightricks/LTX-2/blob/main/LICENSE-2_x)):
  free, commercial use included, for people and companies under $10 million annual revenue (counting affiliates).
  Over that, commercial use needs a paid licence from Lightricks. The use restrictions in its Attachment A apply,
  and AI-generated marks in the output must be kept. The Hugging Face download is gated (accept the licence first).
- **One job at a time.** All models share unified memory, so running two at once only slows
  both down. Image models are unloaded (`/free`) before the video round starts.
- Resolutions are chosen per model family and aspect ratio (e.g. LTX 768×448, Wan 832×480),
  and frame counts snap to each model's rule (LTX 8n+1, Wan 4n+1) to give ~3 s clips.
- With 32 GB of memory, skip the Wan 14B model. With 64 GB everything fits.
- ComfyUI runs with `PYTORCH_ENABLE_MPS_FALLBACK=1`. Extra flags go in `COMFY_ARGS`
  (e.g. `COMFY_ARGS="--force-fp16" ./scripts/start.sh`).

You can add or tweak models without code in `data/models.json` (same fields as
`studio/models.py`, e.g. `[{"id": "flux_dev", "default": false}]` or a new SDXL checkpoint
with `"family": "sdxl"`).

## Making the rest of the video

Once you approve the theme, **Make the rest of the video** (`POST /api/projects/<id>/build`) makes every
shot that has no clip yet, in order, with the theme's image and video model, then joins all the shots into
one MP4. Before it starts, `GET …/build/plan` gives the number of shots and a time estimate (from your
Mac's measured times once there are any). A 30 s video is 10 shots of 3 s: with Juggernaut XL and LTX-Video
2B that is about **77 minutes** of GPU work, so the server does it by itself: it keeps going with the page
closed, carries on after a restart, and can be paused, resumed or cancelled (finished shots are always
kept). If a shot fails, the others are finished and that one can be retried; any single shot can be
redone without redoing the rest. If the monthly director limit is reached, or your Claude plan's usage
limit (with the Claude CLI director; it says when the limit resets when the CLI tells it), it pauses and
says so; finished shots are kept and Resume carries on. Each shot needs two director calls, one after the
other (its image prompt, then its motion prompt), so the plan says how many Claude calls the whole build
makes. Being signed out or offline pauses it the same way instead of failing every shot.

**How the shots are kept consistent.** Each new shot's image is made **image-to-image from the approved
image** of the first shot (the one whose clip you approved): ComfyUI starts from that picture, adds noise
and redraws it following the new shot's prompt. `denoise` (setting `shot_denoise`, default 0.7) is how much
is redrawn: lower keeps more of the approved image, 1.0 ignores it. The prompt itself is written by the
director from the **approved theme** (look, palette, lighting, camera style, the recurring people and
objects) and the shot's description, and the director sees up to four approved images while it writes it.
Each clip is then made image-to-video from its own new image with the theme's video model. This uses only
core ComfyUI nodes, so it works with the installed Juggernaut XL, RealVisXL and LTX-Video 2B and no add-ons.

**Its limits.** Image-to-image passes on colours, light, overall composition and texture, not identity:
- A recurring person or product is kept by its description in every prompt, not by the pixels, so faces,
  logos and small details can change from shot to shot. Keeping a face or a product exactly the same needs
  add-ons that aren't assumed to be installed (IP-Adapter or a trained LoRA); without them, keep recurring
  people described in detail in the theme, or use your own photo for a shot.
- The approved image's layout shows through. At 0.7 most shots look like variations of the first shot's
  framing; a very different shot (a wide landscape after a close-up) may need a higher `denoise` (0.8–0.9)
  or a redo. Lower values (0.5) keep the look tighter but the shots become alike.
- Every shot starts from the same approved image rather than from the shot before it, so errors don't
  build up along the video, but it also means there's no continuity of action from shot to shot.
- The clip follows its own image only; motion and camera style come from the theme's words.

**The joined video** has every shot in order, each held to exactly the clip length (3 s), plus the end card
when it is on, so it comes out at the length you asked for. Music is optional (upload an MP3, M4A, WAV...);
if it is shorter than the video, the rest is silent (it no longer cuts the video short), and if it is longer
it is cut at the end. Joining needs ffmpeg (`brew install ffmpeg`).

## Director settings

`director_provider` picks who plans the video:

| Setting | Director | Paid how |
| --- | --- | --- |
| `auto` (default) | The Claude CLI when it is installed and signed in with a Claude plan; else ChatGPT through the Codex CLI when it is signed in with ChatGPT; else the offline templates. Claude first when both are ready | Your Claude or ChatGPT plan, or free |
| `claude_cli` | Claude through the Claude CLI (Claude Code) on this Mac | Your Claude plan's usage limits, no API key |
| `codex_cli` | ChatGPT through the Codex CLI on this Mac | Your ChatGPT plan's usage limits, no API key |
| `claude` | The Anthropic API with the key in Settings (`anthropic_api_key` or `ANTHROPIC_API_KEY`), an optional extra | Per use, in dollars |
| `offline` | Free template prompts | Free |

**Each person signs in with their own plan.** The studio runs the Claude or Codex program installed on the
Mac it runs on, signed in with that person's own Claude or ChatGPT account; it never shares, reads, copies
or stores anyone's sign-in. Someone else using the app on their own Mac signs in with their own plan.

The API key is used **only** when you choose `claude`: `auto` never falls back to it (with `auto` and a key
set, the start-up line and `/api/health` say the key isn't used). There is no OpenAI API key setting at all.
When a director was chosen (or `auto` found a CLI ready), a failed call shows in the error notice and is
never quietly redone with the templates or with the other AI.

**A video keeps its director.** With `auto`, a video's first answer records which CLI director it uses
(`director_provider` on the project: `claude_cli` or `codex_cli`) and later calls for that video keep it:
it never switches from Claude to ChatGPT (or back) part way by itself. If that one stops working (signed
out, its plan's limit reached), its calls fail with a plain message and a whole-video build pauses. To
switch, choose the other one for that video (`POST /api/projects/<id>/director {"provider": "codex_cli"}`,
or `"auto"` to let auto choose again) or pick a director other than `auto` in Settings.

### Connect your AI from the app

Click **Connect your AI** in the top bar (or the button on a director notice that says it isn't installed or
signed in). The panel has a card each for Claude and ChatGPT and a choice of which one plans your videos:

- **Not installed**: the official install command (from code.claude.com/docs/en/setup and
  learn.chatgpt.com/docs/cli) with Copy and a link to the official page. Run it in Terminal; the card notices
  the program by itself. The studio never downloads or runs an installer.
- **Signed out**: **Sign in** runs the program's own sign-in (`claude auth login --claudeai`, `codex login`),
  which opens the company's sign-in page in your browser. Finish there; the card turns ready by itself, no
  restart. Cancel stops it; it also stops after 10 minutes and when the studio closes. If the browser shows a
  code to paste back, use **Open Terminal**: the same command runs in Terminal and you paste the code there.
  The studio never sees your email, password, codes or tokens.
- **Sign out** in Terminal: `claude auth logout`, `codex logout`.

It uses your own plan; no API key is needed. Those routes only answer the studio's own page (API.md,
"Connect your AI"), so another website open in your browser can't start a sign-in.

### Claude through the Claude CLI (no API key)

1. Install Claude Code (`curl -fsSL https://claude.ai/install.sh | bash`, see https://code.claude.com/docs/en/setup)
   and sign in with your Claude account (Pro or Max plan): from **Connect your AI** in the studio, or in
   Terminal with `claude auth login`. That sign-in is Anthropic's own; the studio never reads, copies or stores it.
2. Start the studio. The start-up line and `GET /api/health` say which director is in use and whether the
   CLI is ready, e.g. `Director: Claude CLI on your Claude plan (opus, effort high): ready`.

Settings: `director_cli_model` (`opus` by default; `sonnet`, `haiku`, `fable` or a full model name such as
`claude-sonnet-5`), `director_effort` (`low` … `max`, shared with the API director), `claude_cli_path` (the
`claude` program, when it isn't on PATH or in a usual place such as `~/.local/bin`, `~/.claude/local`,
`/opt/homebrew/bin`, `/usr/local/bin`, npm/bun/volta/nvm folders) and `director_cli_timeout_seconds` (300).

How each call is kept small and safe (`studio/cli_director.py`): the unmodified `claude` runs once per call
in non-interactive mode (`-p`), with the director's own system prompt, the request (the brief, references
and pictures) on stdin and never through a shell, `--json-schema` for the answer, no tools (`--tools ""`; the
pictures go in the message itself, so no file access is needed), no MCP servers, hooks, plugins, skills,
settings files, CLAUDE.md or memory, no saved session, in an empty temporary folder, with a time limit. It is
stopped when the work is cancelled (cancel the build or the clips, delete the video) or the app closes.
Text in a brief or a reference can't make it do anything but answer. It gets a short list of environment
variables only: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and other keys, tokens and cloud switches are
left out, and if the CLI still reports it would use a key instead of your plan, it is stopped before it asks
anything. (`--bare` isn't used: it ignores the plan sign-in.)

Plain messages when something is wrong: not installed, not signed in (run `claude` in Terminal and sign in),
the plan's usage limit reached (with the time it resets, when known), no internet connection, too slow
(stopped at the time limit), or an answer that doesn't fit the expected form. These show in the app's error
notice.

**Money.** Claude CLI calls are covered by your plan: they never count against `monthly_budget_usd` and are
never stopped by it. The studio counts their calls and tokens (`director_plan_usage` in Settings, and per
project), and the estimate (`…/director/estimate`, `…/build/plan`) says how many Claude calls a step needs
and that they use your plan's usage limits. The CLI reports what a call *would* cost at API prices; that is
only an estimate and is never shown as money spent.

### ChatGPT through the Codex CLI (no API key)

1. Install OpenAI's Codex CLI (`curl -fsSL https://chatgpt.com/codex/install.sh | sh`, or
   `npm install -g @openai/codex`; see https://learn.chatgpt.com/docs/cli) and sign in with ChatGPT: from
   **Connect your AI** in the studio, or in Terminal with `codex login` and choose **Sign in with ChatGPT**
   (with a ChatGPT plan that includes Codex). That
   sign-in is OpenAI's own; the studio never reads, copies or stores it (`~/.codex/auth.json`).
2. Start the studio. The start-up line and `GET /api/health` say which director is in use and whether each CLI
   is ready, e.g. `Director: ChatGPT through the Codex CLI on your ChatGPT plan (model default, effort default): ready`.
   `codex login status` tells you the same in Terminal.

Settings: `director_codex_model` (empty by default: **the CLI's own default model**; no model name is
fixed, because an account may not have it), `director_codex_effort` (empty = the model's default, or
`minimal`, `low`, `medium`, `high`, `xhigh`), `codex_cli_path` (the `codex` program, when it isn't on PATH or
in a usual place such as `/opt/homebrew/bin`, `/usr/local/bin`, `~/.local/bin`, npm/bun/volta/nvm/cargo
folders) and `director_cli_timeout_seconds` (300, shared with the Claude CLI). If you pick a model your
account can't use (for example `gpt-5.6-sol` fails at once with "not supported when using Codex with a ChatGPT
account"), the studio says so and tells you to clear the setting to use the default, or to pick a model
`codex` lists under `/model`.

How each call is kept small and safe (`studio/codex_director.py`, with the same process handling as the Claude
CLI): the unmodified `codex exec` runs once per call with `--json --ephemeral --ignore-user-config
--ignore-rules --skip-git-repo-check --sandbox read-only --web-search disabled`, the request on stdin (`-`)
and never through a shell, the answer's schema as a file (`--output-schema`) and the answer written to a file
(`-o`), pictures as files (`--image`, in a private temporary folder removed afterwards), in an empty
temporary folder, with the same time limit. Your `config.toml` (MCP servers, profiles, other providers) and
`.rules` files are not loaded, and no session is saved. Codex is an agent: the studio tells it not to run
commands or use tools, and if it starts one anyway (or a web search, a file change), the studio stops it at
once. It is stopped when the work is cancelled or the app closes, like the Claude CLI.

**It never charges an API key by accident.** `OPENAI_API_KEY`, `CODEX_API_KEY`, `CODEX_ACCESS_TOKEN`,
`OPENAI_*` and every other key or token are removed from its environment. Before every call the studio runs
`codex login status` (local, uses none of your plan): if the CLI is signed in with an API key (or anything
other than ChatGPT), the studio says so and doesn't use it. Run `codex logout`, then `codex login` and choose
Sign in with ChatGPT.

Plain messages when something is wrong: not installed, not signed in (run `codex login`), signed in with an
API key, a model the account doesn't have, the plan's usage limit reached (with when to try again, when the
CLI says), busy servers, no internet connection, too slow (stopped at the time limit), or an answer that
doesn't fit the expected form. A whole-video build pauses (keeping finished shots) on all of these except
an answer that doesn't fit; a shot that times out twice in a row fails on its own.

**Money.** ChatGPT calls are covered by your plan, like Claude CLI calls: they never count against
`monthly_budget_usd` and are never stopped by it. Their calls and tokens are counted
(`director_plan_usage.by_provider.codex_cli` in Settings, and per project), and the estimate says how many
ChatGPT calls a step needs.

### Claude through the API (per use)

Default: `claude-opus-5` at `high` effort, with adaptive thinking, structured JSON outputs
and server-side refusal fallbacks. Switch to `claude-sonnet-5` for cheaper runs. Spend is tracked per
project and per month; `monthly_budget_usd` (default $20,
0 = no limit) is a real limit: before each call the studio holds the most it can cost (its
input plus the 16000-token answer cap), and a call that could go over the budget is stopped
before it is sent.
`GET /api/projects/<id>/director/estimate` says what a round or the whole video should cost
first. Prices come from Anthropic's pricing page (`PRICING` in `studio/director.py`); a model
not listed there is never priced as another one.

With every director: before a new video's first images the director plans its look (style, palette, mood,
setting, idea) in the same call as the image prompts, so planning costs no extra call. What the person
already chose for the look (palette, mood…) is kept; the director only fills the gaps. Auto-review after
each round can be turned off to save a call.

## Run without the scripts

```bash
python3 -m studio.server                          # http://127.0.0.1:8000
python3 -m studio.server --mock                   # demo mode
python3 -m studio.server --comfy-url http://127.0.0.1:8188 --port 9000 --data-dir /path/to/data
```

## Tests

```bash
python3 -m unittest -v
```

The tests cover the workflow graphs for every model and aspect ratio, the full pipeline in
demo mode (adverts and non-advert videos such as a 30 s short film), a fake ComfyUI server,
a stubbed Anthropic client, a stand-in `claude` program for the Claude CLI director and a stand-in `codex`
program for the ChatGPT director (every call, pictures, each error, the cleaned environment, the login check,
cancelling, the budget left alone, choosing between Claude and ChatGPT), finding an existing ComfyUI (several installs, spaces in paths, a shared
models folder), file-name matching, installed-only rounds, and `real_test.py` end to end against a fake
ComfyUI. No GPU, API key, Claude or ChatGPT sign-in is needed: the tests never run the real `claude` or
`codex` (`tests/__init__.py` sets `VIDEO_STUDIO_CLAUDE_CLI=none` and `VIDEO_STUDIO_CODEX_CLI=none`).

`python3 scripts/demo_http_check.py` starts `studio.server --mock` and takes the beer idea ("someone drinking a
bottle of beer at the bar") to a finished MP4 (list, a picture of each thing, reject and Undo, Ask for a
change, approve, scenes, clips, theme, build) and the red fox (one thing, no list) at the same time, over
HTTP, while a poller asks for the queue and both plans on one kept-alive connection. It fails on any 404,
500 or 501 answer or a traceback in the server's log. Nothing is downloaded and ComfyUI isn't used. If
your ffmpeg has no `drawtext` filter (some builds can't write text), the end card is drawn by the studio in a
simple block font and the export's note says so.

## Code map

| Path | What |
| --- | --- |
| `studio/pipeline.py` | The orchestrator: director calls, GPU queue, candidate lifecycle, export |
| `studio/build.py` | Making the rest of the video from the approved theme with one action (the whole-video build) |
| `studio/director.py` | The shared prompts and JSON schemas (`PromptDirector`), the API director, the offline director |
| `studio/cli_director.py` | The director through the Claude CLI on your Claude plan, and the process handling shared by the CLI directors: finding the program, the safe call, status, errors |
| `studio/codex_director.py` | ChatGPT as the director through the Codex CLI on your ChatGPT plan: the call, the login check, errors |
| `studio/comfy.py` | ComfyUI HTTP/websocket client and the demo-mode backend |
| `studio/workflows.py` | ComfyUI graph builders per model family (LTX 2.5's two-stage graph is checked against ComfyUI's template in `tests/fixtures/`) |
| `studio/tiers.py` | Quick and heavy models: the one place that says which run by themselves |
| `studio/models.py` | Model registry (files, URLs, settings, timings, other names files are saved under) |
| `studio/local_comfy.py` | Finds the ComfyUI on this Mac, its model folders (incl. `extra_model_paths.yaml`), file-name matching |
| `scripts/real_test.py` | One image + one 3 s clip through the real pipeline, with timings and plain-words errors; `--sweep` compares LTX-Video settings (same image, seed, prompt) with the time and measured movement of each |
| `studio/motion.py` | How much a clip moves (ffmpeg), takes that look alike, still scenes, negative prompts without motion bans |
| `scripts/models_status.py` | Installed / missing models with size and licence (read-only) |
| `studio/projects.py` | Project/shot/candidate storage and stages |
| `studio/references.py` | Reference uploads & links |
| `studio/media.py` | Placeholders, image sniffing, `sips` conversion, ffmpeg export |
| `studio/server.py` | HTTP API + static UI + Server-Sent Events |
| `docs/API.md`, `docs/UI_BRIEF.md` | The contract and brief for the ChatGPT-built UI |

## Where things are stored

Everything lives under `--data-dir` (default `./data`): `references/` and `references.json`
(uploads), `projects/<id>/project.json` and `projects/<id>/assets/` (generated images, clips,
exports), `settings.json` (incl. `comfy_dir`, `models_dir`, `file_overrides`; `COMFY_DIR` /
`COMFY_MODELS_DIR` from the environment apply to one run and are never saved there), `comfy_launch.json`
(the model-folder options your ComfyUI was last seen running with), `model_stats.json`
(learnt timings), `jobs.json` (the legacy simple request queue) and `real_test/` (the test run's own
project and `last_report.json`).

## Every picture an idea needs (task 06f)

"An advert showing someone drinking a bottle of beer" needs two pictures: the drinker and the bottle. The
first page only asks about the video (just the idea is required). The images page then lists what the
video needs (one director call, or simple word rules offline), lets you rename, edit, remove or add a
thing, or upload your own photo of it, makes a picture of each thing alone on a plain background with
the quick image models, one approved per thing, and then combines them into scene pictures with a
combining model. The approved pictures stay with the theme and go to every later shot of the whole-video
build that shows that thing. A one-subject idea ("a red fox exploring a snowy town") skips all this.

Combining models: FLUX.2 klein 4B (Apache 2.0, commercial and UK use allowed; bf16, about 16 GB with its
text encoder and VAE; runs on PyTorch MPS; its edit template takes 2 pictures) is used when installed.
Qwen-Image-Edit-2511 has been taken out of the list: its files were checked at the source (docs.comfy.org
and the Hugging Face file lists, 2 January 2027; Apache 2.0), but ComfyUI's template uses fp8 files
(qwen_image_edit_2511_fp8mixed, 20.53 GB, and the qwen_2.5_vl_7b_fp8_scaled text encoder, 9.38 GB), fp8
doesn't run on this Mac, and its workflow isn't built in the app yet. With more things
than a model takes, the place is left to the words first. No combining model installed: the app says so
before any picture is made and offers to carry on with one whole-scene prompt. Nothing downloads by itself.

Combining has not been tried for real. To try it with two pictures on the Mac, with FLUX.2 klein 4B
installed and ComfyUI running:

    python3 -m studio.server --port 8765 &  sleep 3; P=$(curl -s -XPOST localhost:8765/api/projects -H 'Content-Type: application/json' -d '{"brief":{"description":"An advert showing someone drinking a bottle of beer","video_type":"advert"}}' | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])'); curl -s -XPOST localhost:8765/api/projects/$P/things/plan >/dev/null; sleep 5; curl -s -XPOST localhost:8765/api/projects/$P/things/pictures -d '{"models":["flux2_klein_4b"]}' >/dev/null; echo "Approve one picture per thing at http://localhost:8765/v/$P/images, then press Make scenes."
