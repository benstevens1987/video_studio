# video_studio

A small web app for requesting **images** or **video clips** from the studio. You can attach
**reference material** that shows what you want:

- **Upload a photo**: JPG, PNG, GIF, WebP, HEIC or AVIF, up to 25 MB
- **Upload a video**: MP4, MOV, WebM, MKV or AVI, up to 500 MB
- **Paste a link**: direct image or video URLs, YouTube, Vimeo, TikTok or Loom, or any web page

To add files, drag them onto the drop zone, click it to browse, or paste an image straight from
your clipboard. Each reference can be tagged with how it should be used (subject/product,
style/look, composition/framing, motion/camera move, or general) and given a short note,
such as "match this lighting".

No third-party dependencies are needed (Python 3.10+ standard library only).

## Run

```bash
python3 -m studio.server            # http://127.0.0.1:8000
python3 -m studio.server --port 9000 --data-dir /path/to/data
```

## Tests

```bash
python3 -m unittest -v
```

## Where things are stored (for the generation pipeline)

Everything lives under `--data-dir` (default `./data`):

| Path | Contents |
| --- | --- |
| `references/<id>.<ext>` | Uploaded reference files. Each file's type is checked from its bytes, not just its name. |
| `references.json` | A manifest of every reference: kind, source, role, notes, URL and file name. |
| `jobs.json` | Requests: `output_type` (`image` / `video_clip`), `prompt`, `aspect_ratio`, `duration_seconds`, and a snapshot of each attached reference. Uploads include an absolute `path`. |

New requests are created with `status: "queued"`. Whatever does the actual generation can pick up
queued jobs from `jobs.json` and use each reference's `path` or `url` as its input.

## API

| Method | Path | Notes |
| --- | --- | --- |
| `POST` | `/api/references/upload?filename=…&role=…&notes=…` | The raw file bytes are the request body, and `Content-Type` is the file's type. |
| `POST` | `/api/references/link` | JSON `{url, role?, notes?, title?}` |
| `PATCH` | `/api/references/<id>` | JSON `{role?, notes?}` |
| `DELETE` | `/api/references/<id>` | Removes the reference and its file. |
| `GET` | `/api/references`, `/references/<id>/file` | The file endpoint supports `Range` requests for video scrubbing. |
| `GET` / `POST` | `/api/jobs` | Creating a job takes `{output_type, prompt, aspect_ratio, duration_seconds, reference_ids}`. |
