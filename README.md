# Video Studio

A local video studio for your Mac. You describe a video in plain words (an advert, a short
film, a music video, an explainer, a documentary piece, a social clip...) and it plans it and
makes professional-looking **stills and short video shots**, keeping costs down:

- **A frontier AI (Claude) is the creative director.** It reads your brief and references,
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
- **Finish**: optional ad copy (or titles and narration), optional end card, and ffmpeg export that stitches the chosen shots into one MP4.
- **Queue** with live progress (from ComfyUI's websocket), ETAs learnt from your Mac's real run
  times, cancel, and automatic recovery after a restart.
- **Models page data**: install status per model, missing files and sizes, and a one-line download command.
- **Demo mode**: placeholder outputs with no ComfyUI, for trying the flow or working on the UI.
- **Offline director**: template prompts with no API key, so it works for free too.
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

## Setup (MacBook Pro M1 Max)

```bash
./scripts/setup_mac.sh                      # Homebrew python/ffmpeg, ComfyUI + ComfyUI-GGUF in ~/ComfyUI, studio venv
./scripts/setup_mac.sh --models starter     # ...and download the starter models (~30 GB)
.venv/bin/python scripts/download_models.py --list
.venv/bin/python scripts/download_models.py --preset recommended   # all default models (~110 GB)
export ANTHROPIC_API_KEY=sk-ant-...         # or paste it into Settings in the app
./scripts/start.sh                          # starts ComfyUI + the studio, opens http://127.0.0.1:8000
./scripts/start.sh --mock                   # demo mode, no ComfyUI needed
```

Stable Video Diffusion is a gated download: accept its licence on Hugging Face and
`export HF_TOKEN=hf_...` before downloading.

### Why these models (Apple-silicon planning)

| | Model | Why | ~Time on M1 Max |
| --- | --- | --- | --- |
| Image | Juggernaut XL v9 | photoreal products & people | ~75 s |
| Image | RealVisXL V5 | natural, cinematic realism | ~75 s |
| Image | DreamShaper XL Lightning | fast, stylised | ~25 s |
| Image | FLUX.1 schnell Q8 (GGUF) | best prompt-following, renders text | ~2 min |
| Image | FLUX.1 dev Q8 (GGUF) | finest detail (non-commercial licence: check terms) | ~7 min |
| Video | LTX-Video 2B distilled | fast previews, smooth camera moves | ~1.5 min |
| Video | LTX-Video 2B full | more detail | ~5 min |
| Video | Wan 2.2 TI2V 5B | most realistic motion that fits comfortably | ~12 min |
| Video | Stable Video Diffusion XT | subtle, faithful motion | ~4 min |
| Video | Wan 2.1 I2V 14B Q4 (off by default) | top quality, heavy | 30+ min |

- **No fp8 weights anywhere.** The MPS backend can't run float8, so everything is fp16 or
  GGUF-quantised (FLUX and Wan 14B through the ComfyUI-GGUF node).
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

## Director settings

Default: `claude-opus-5` at `high` effort, with adaptive thinking, structured JSON outputs
and server-side refusal fallbacks. Switch to `claude-sonnet-5` for cheaper runs, or `offline`
for free template prompts. Spend is tracked per project and in total (Settings shows it
against a monthly budget). Auto-review after each round can be turned off to save a call.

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
and a stubbed Anthropic client. No GPU or API key is needed.

## Code map

| Path | What |
| --- | --- |
| `studio/pipeline.py` | The orchestrator: director calls, GPU queue, candidate lifecycle, export |
| `studio/director.py` | Claude director + offline director, prompt style guides, JSON schemas |
| `studio/comfy.py` | ComfyUI HTTP/websocket client and the demo-mode backend |
| `studio/workflows.py` | ComfyUI graph builders per model family |
| `studio/models.py` | Model registry (files, URLs, settings, timings) |
| `studio/projects.py` | Project/shot/candidate storage and stages |
| `studio/references.py` | Reference uploads & links |
| `studio/media.py` | Placeholders, image sniffing, `sips` conversion, ffmpeg export |
| `studio/server.py` | HTTP API + static UI + Server-Sent Events |
| `docs/API.md`, `docs/UI_BRIEF.md` | The contract and brief for the ChatGPT-built UI |

## Where things are stored

Everything lives under `--data-dir` (default `./data`): `references/` and `references.json`
(uploads), `projects/<id>/project.json` and `projects/<id>/assets/` (generated images, clips,
exports), `settings.json`, `model_stats.json` (learnt timings) and `jobs.json` (the legacy
simple request queue).
