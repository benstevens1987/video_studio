"""Registry of the open-source models the studio drives through ComfyUI.

Everything here is chosen to run locally on an Apple-silicon Mac (planned
around a MacBook Pro M1 Max, 32-64 GB unified memory, PyTorch MPS backend):

* No fp8 weights. MPS can't run float8, so every file is fp16/bf16 or GGUF.
* Big models (FLUX, Wan 14B) use GGUF quantisations via the ComfyUI-GGUF
  custom node, which keeps them inside unified memory.
* ``est_seconds`` are M1 Max timings at the default settings, used for ETAs
  in the UI until the studio has measured its own runs (``Settings.record_time``;
  measured times always win). Measured on a real run, one job at a time:
  Juggernaut XL 119 s for a 1344x768 image, LTX-Video 2B 384 s for a 3 s
  768x448 clip. The other models are scaled from those (about 1.6x the old
  guesses for images, 2x or more for video) and are still rough.

Extra models can be added without code by writing ``<data_dir>/models.json``
(a list of entries in the same shape as below; an entry with an existing
``id`` overrides it). ``family`` picks the workflow builder in
``workflows.py``.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

HF = "https://huggingface.co"

# Shared files (several models use the same text encoders / VAEs).
T5XXL = {"folder": "text_encoders", "name": "t5xxl_fp16.safetensors", "size_gb": 9.8,
         "url": f"{HF}/comfyanonymous/flux_text_encoders/resolve/main/t5xxl_fp16.safetensors"}
CLIP_L = {"folder": "text_encoders", "name": "clip_l.safetensors", "size_gb": 0.25,
          "url": f"{HF}/comfyanonymous/flux_text_encoders/resolve/main/clip_l.safetensors"}
FLUX_VAE = {"folder": "vae", "name": "ae.safetensors", "size_gb": 0.33,
            "url": f"{HF}/Comfy-Org/Lumina_Image_2.0_Repackaged/resolve/main/split_files/vae/ae.safetensors"}
UMT5 = {"folder": "text_encoders", "name": "umt5_xxl_fp16.safetensors", "size_gb": 11.4,
        "url": f"{HF}/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files/text_encoders/umt5_xxl_fp16.safetensors"}

GGUF_NODE = {"name": "ComfyUI-GGUF", "repo": "https://github.com/city96/ComfyUI-GGUF",
             "provides": ["UnetLoaderGGUF"]}

IMAGE_MODELS = [
    {
        "id": "juggernaut_xl",
        "name": "Juggernaut XL v9",
        "family": "sdxl",
        "tagline": "Photoreal product & lifestyle shots",
        "strengths": ["photorealism", "skin and materials", "studio lighting"],
        "prompt_style": "sdxl",
        "default": True,
        "est_seconds": 120,
        "memory_gb": 9,
        "license": "CreativeML Open RAIL++-M (commercial use allowed)",
        "params": {"steps": 30, "cfg": 4.5, "sampler": "dpmpp_2m_sde", "scheduler": "karras"},
        "files": [{"folder": "checkpoints", "name": "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors", "size_gb": 7.1,
                   "url": f"{HF}/RunDiffusion/Juggernaut-XL-v9/resolve/main/Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors"}],
    },
    {
        "id": "realvis_xl",
        "name": "RealVisXL V5",
        "family": "sdxl",
        "tagline": "Natural, cinematic realism",
        "strengths": ["people", "natural light", "cinematic colour"],
        "prompt_style": "sdxl",
        "default": True,
        "est_seconds": 120,
        "memory_gb": 9,
        "license": "CreativeML Open RAIL++-M (commercial use allowed)",
        "params": {"steps": 30, "cfg": 5.0, "sampler": "dpmpp_2m", "scheduler": "karras"},
        "files": [{"folder": "checkpoints", "name": "RealVisXL_V5.0_fp16.safetensors", "size_gb": 6.9,
                   "url": f"{HF}/SG161222/RealVisXL_V5.0/resolve/main/RealVisXL_V5.0_fp16.safetensors"}],
    },
    {
        "id": "dreamshaper_xl_lightning",
        "name": "DreamShaper XL Lightning",
        "family": "sdxl",
        "tagline": "Fast, stylised and illustrative",
        "strengths": ["speed", "stylised looks", "bold colour"],
        "prompt_style": "sdxl",
        "default": True,
        "est_seconds": 40,
        "memory_gb": 9,
        "license": "CreativeML Open RAIL++-M (commercial use allowed)",
        "params": {"steps": 6, "cfg": 2.0, "sampler": "dpmpp_sde", "scheduler": "karras"},
        "files": [{"folder": "checkpoints", "name": "DreamShaperXL_Lightning.safetensors", "size_gb": 6.9,
                   "url": f"{HF}/Lykon/dreamshaper-xl-lightning/resolve/main/DreamShaperXL_Lightning.safetensors"}],
    },
    {
        "id": "flux_schnell",
        "name": "FLUX.1 schnell (Q8)",
        "family": "flux",
        "tagline": "Strong prompt-following, can render text",
        "strengths": ["prompt adherence", "typography", "clean compositions"],
        "prompt_style": "natural",
        "default": True,
        "est_seconds": 180,
        "memory_gb": 24,
        "license": "Apache 2.0",
        "params": {"steps": 4, "cfg": 1.0, "guidance": None, "sampler": "euler", "scheduler": "simple"},
        "custom_nodes": [GGUF_NODE],
        "files": [{"folder": "unet", "name": "flux1-schnell-Q8_0.gguf", "size_gb": 12.7, "gguf": True,
                   "url": f"{HF}/city96/FLUX.1-schnell-gguf/resolve/main/flux1-schnell-Q8_0.gguf"},
                  T5XXL, CLIP_L, FLUX_VAE],
    },
    {
        "id": "flux_dev",
        "name": "FLUX.1 dev (Q8)",
        "family": "flux",
        "tagline": "Highest detail; slowest",
        "strengths": ["fine detail", "lighting", "premium look"],
        "prompt_style": "natural",
        "default": True,
        "est_seconds": 680,
        "memory_gb": 24,
        "license": "FLUX.1 [dev] Non-Commercial License: check terms before commercial use",
        "params": {"steps": 20, "cfg": 1.0, "guidance": 3.5, "sampler": "euler", "scheduler": "simple"},
        "custom_nodes": [GGUF_NODE],
        "files": [{"folder": "unet", "name": "flux1-dev-Q8_0.gguf", "size_gb": 12.7, "gguf": True,
                   "url": f"{HF}/city96/FLUX.1-dev-gguf/resolve/main/flux1-dev-Q8_0.gguf"},
                  T5XXL, CLIP_L, FLUX_VAE],
    },
]

VIDEO_MODELS = [
    {
        "id": "ltxv_2b_distilled",
        "name": "LTX-Video 2B distilled",
        "family": "ltxv",
        "tagline": "Fast previews with smooth camera moves",
        "strengths": ["speed", "camera moves", "smooth motion"],
        "prompt_style": "natural",
        "default": True,
        "est_seconds": 390,
        "memory_gb": 16,
        "license": "LTX-Video Open Weights License",
        "fps": 24, "frame_step": 8,
        # strength / img_compression: see workflows.TUNABLE (tuned per model with the setting model_params).
        "params": {"steps": 8, "cfg": 1.0, "sampler": "euler", "strength": 1.0, "img_compression": 0},
        "files": [{"folder": "checkpoints", "name": "ltxv-2b-0.9.8-distilled.safetensors", "size_gb": 6.3,
                   "url": f"{HF}/Lightricks/LTX-Video/resolve/main/ltxv-2b-0.9.8-distilled.safetensors"},
                  T5XXL],
    },
    {
        "id": "ltxv_2b",
        "name": "LTX-Video 2B (full)",
        "family": "ltxv",
        "tagline": "More steps, more detail than distilled",
        "strengths": ["detail", "prompt-driven motion"],
        "prompt_style": "natural",
        "default": True,
        "est_seconds": 1200,
        "memory_gb": 16,
        "license": "LTX-Video Open Weights License",
        "fps": 24, "frame_step": 8,
        "params": {"steps": 30, "cfg": 3.0, "sampler": "euler", "strength": 1.0, "img_compression": 0},
        "files": [{"folder": "checkpoints", "name": "ltx-video-2b-v0.9.5.safetensors", "size_gb": 6.3,
                   "url": f"{HF}/Lightricks/LTX-Video/resolve/main/ltx-video-2b-v0.9.5.safetensors"},
                  T5XXL],
    },
    {
        "id": "wan22_ti2v_5b",
        "name": "Wan 2.2 TI2V 5B",
        "family": "wan22_5b",
        "tagline": "Best motion realism that fits comfortably on a Mac",
        "strengths": ["realistic motion", "people", "physics"],
        "prompt_style": "natural",
        "default": True,
        "est_seconds": 1500,
        "memory_gb": 26,
        "license": "Apache 2.0",
        "fps": 24, "frame_step": 4,
        "params": {"steps": 20, "cfg": 5.0, "shift": 8.0, "sampler": "uni_pc", "scheduler": "simple"},
        "files": [{"folder": "diffusion_models", "name": "wan2.2_ti2v_5B_fp16.safetensors", "size_gb": 10.0,
                   "url": f"{HF}/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors"},
                  UMT5,
                  {"folder": "vae", "name": "wan2.2_vae.safetensors", "size_gb": 1.4,
                   "url": f"{HF}/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/vae/wan2.2_vae.safetensors"}],
    },
    {
        "id": "svd_xt",
        "name": "Stable Video Diffusion XT",
        "family": "svd",
        "tagline": "Subtle, faithful motion; ignores the text prompt",
        "strengths": ["keeps the image faithful", "subtle parallax"],
        "prompt_style": "none",
        "default": True,
        "est_seconds": 500,
        "memory_gb": 14,
        "license": "Stability AI Community License (free under $1M revenue)",
        "fps": 8, "frame_step": 1,
        "params": {"steps": 20, "cfg": 2.5, "min_cfg": 1.0, "motion_bucket_id": 127,
                   "augmentation_level": 0.0, "sampler": "euler", "scheduler": "karras"},
        "files": [{"folder": "checkpoints", "name": "svd_xt.safetensors", "size_gb": 9.6, "gated": True,
                   "url": f"{HF}/stabilityai/stable-video-diffusion-img2vid-xt/resolve/main/svd_xt.safetensors"}],
    },
    {
        "id": "wan21_i2v_14b",
        "name": "Wan 2.1 I2V 14B (Q4, heavy)",
        "family": "wan21_i2v",
        "tagline": "Top quality, but 20-40 min per clip on an M1 Max",
        "strengths": ["cinematic motion", "complex scenes"],
        "prompt_style": "natural",
        "default": False,
        "est_seconds": 3600,
        "memory_gb": 30,
        "license": "Apache 2.0",
        "fps": 16, "frame_step": 4,
        "params": {"steps": 20, "cfg": 6.0, "shift": 8.0, "sampler": "uni_pc", "scheduler": "simple"},
        "custom_nodes": [GGUF_NODE],
        "files": [{"folder": "unet", "name": "wan2.1-i2v-14b-480p-Q4_K_M.gguf", "size_gb": 11.3, "gguf": True,
                   "url": f"{HF}/city96/Wan2.1-I2V-14B-480P-gguf/resolve/main/wan2.1-i2v-14b-480p-Q4_K_M.gguf"},
                  UMT5,
                  {"folder": "clip_vision", "name": "clip_vision_h.safetensors", "size_gb": 1.3,
                   "url": f"{HF}/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files/clip_vision/clip_vision_h.safetensors"},
                  {"folder": "vae", "name": "wan_2.1_vae.safetensors", "size_gb": 0.25,
                   "url": f"{HF}/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files/vae/wan_2.1_vae.safetensors"}],
    },
]

UPSCALE_MODELS = [
    {
        "id": "ultrasharp_4x",
        "name": "4x-UltraSharp",
        "family": "upscale",
        "tagline": "Sharp 2x upscale of the chosen hero image",
        "default": True,
        "est_seconds": 40,
        "memory_gb": 2,
        "license": "CC BY-NC-SA 4.0",
        "params": {"scale": 2.0},
        "files": [{"folder": "upscale_models", "name": "4x-UltraSharp.pth", "size_gb": 0.07,
                   "url": f"{HF}/Kim2091/UltraSharp/resolve/main/4x-UltraSharp.pth"}],
    },
]

# Other names the same weights are often saved under. When the exact file above isn't installed,
# the first installed file matching one of these (shell-style, case-insensitive, file name only)
# is used instead, e.g. an LTX-Video 2B checkpoint downloaded under a newer version's name.
# ``avoid`` words rule out look-alikes with different settings (Lightning, distilled...); "[-_]2b[-_.]"
# keeps LTX-Video 2B from matching LTX 2.x 22B/19B files. fp8 files never stand in for diffusion
# weights (Apple's Metal backend can't run float8); ``allow_fp8`` text encoders may use an fp8 copy
# as a last resort, since ComfyUI casts those. When several files match, the newest version is
# used; ``made_for`` is the version a workflow was tuned for, and any other version is used with a
# warning rather than ruled out. A file can also be pinned by hand
# with the ``file_overrides`` setting ({"wanted name": "installed name"}).
ALT_NAMES = {
    "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors": {
        "match": ["juggernaut*xl*.safetensors", "juggernautxl*.safetensors"],
        "avoid": ["lightning", "hyper", "turbo", "lcm", "inpaint"]},
    "RealVisXL_V5.0_fp16.safetensors": {
        "match": ["realvisxl*v5*.safetensors", "realvisxl*.safetensors"],
        "avoid": ["lightning", "hyper", "turbo", "lcm", "inpaint"]},
    "DreamShaperXL_Lightning.safetensors": {
        "match": ["dreamshaper*xl*lightning*.safetensors"], "avoid": ["inpaint"]},
    "flux1-schnell-Q8_0.gguf": {"match": ["flux1-schnell*.gguf", "flux1-schnell*.safetensors"]},
    "flux1-dev-Q8_0.gguf": {
        "match": ["flux1-dev*.gguf", "flux1-dev*.safetensors"],
        "avoid": ["kontext", "fill", "canny", "depth", "redux", "lora"]},
    "t5xxl_fp16.safetensors": {"match": ["t5xxl*.safetensors", "t5*xxl*.safetensors"], "allow_fp8": True},
    "clip_l.safetensors": {"match": ["clip_l*.safetensors"], "allow_fp8": True},
    "ae.safetensors": {"match": ["ae.sft", "flux*ae*.safetensors", "flux*vae*.safetensors"]},
    "umt5_xxl_fp16.safetensors": {"match": ["umt5*xxl*.safetensors"], "allow_fp8": True},
    "ltxv-2b-0.9.8-distilled.safetensors": {
        "match": ["ltx*[-_]2b[-_.]*distilled*.safetensors"],
        "avoid": ["upscaler", "lora"], "made_for": "0.9.8"},
    "ltx-video-2b-v0.9.5.safetensors": {
        "match": ["ltx*[-_]2b[-_.]*.safetensors"],
        "avoid": ["distilled", "upscaler", "lora"], "made_for": "0.9.5"},
    "wan2.2_ti2v_5B_fp16.safetensors": {"match": ["wan2.2_ti2v_5b*.safetensors", "wan2.2*ti2v*5b*.safetensors"]},
    "wan2.2_vae.safetensors": {"match": ["wan2.2_vae*.safetensors", "wan2_2_vae*.safetensors"]},
    "svd_xt.safetensors": {"match": ["svd_xt*.safetensors"]},
    "wan2.1-i2v-14b-480p-Q4_K_M.gguf": {"match": ["wan2.1-i2v-14b-480p*.gguf"]},
    "clip_vision_h.safetensors": {"match": ["clip_vision_h*.safetensors"]},
    "wan_2.1_vae.safetensors": {"match": ["wan_2.1_vae*.safetensors", "wan2.1_vae*.safetensors"]},
    "4x-UltraSharp.pth": {"match": ["4x*ultrasharp*"]},
}

KINDS = {"image": IMAGE_MODELS, "video": VIDEO_MODELS, "upscale": UPSCALE_MODELS}
FAMILIES = {"sdxl": "image", "flux": "image", "ltxv": "video", "wan22_5b": "video",
            "svd": "video", "wan21_i2v": "video", "upscale": "upscale"}


class ModelRegistry:
    """Built-in models plus optional user overrides from ``models.json``."""

    def __init__(self, data_dir=None):
        self._models: dict[str, dict] = {}
        for kind, items in KINDS.items():
            for m in items:
                self._models[m["id"]] = {**copy.deepcopy(m), "kind": kind}
                for f in self._models[m["id"]]["files"]:
                    for k, v in ALT_NAMES.get(f["name"], {}).items():
                        f.setdefault(k, list(v) if isinstance(v, list) else v)
        if data_dir:
            extra = Path(data_dir) / "models.json"
            if extra.exists():
                for m in json.loads(extra.read_text() or "[]"):
                    if not isinstance(m, dict) or not m.get("id"):
                        continue
                    base = self._models.get(m["id"], {})
                    merged = {**base, **m}  # partial override of a built-in is fine
                    if isinstance(m.get("params"), dict) and isinstance(base.get("params"), dict):
                        merged["params"] = {**base["params"], **m["params"]}   # e.g. {"params": {"strength": 0.6}}
                    if merged.get("family") not in FAMILIES or not merged.get("files"):
                        continue
                    merged["kind"] = FAMILIES[merged["family"]]
                    self._models[m["id"]] = merged

    def get(self, model_id: str) -> dict | None:
        m = self._models.get(model_id)
        return copy.deepcopy(m) if m else None

    def list(self, kind: str | None = None) -> list[dict]:
        return [copy.deepcopy(m) for m in self._models.values() if kind in (None, m["kind"])]

    def defaults(self, kind: str) -> list[str]:
        return [m["id"] for m in self._models.values() if m["kind"] == kind and m.get("default")]

    def all_files(self, ids=None) -> list[dict]:
        """Unique files needed by the given models (all models if ``ids`` is None)."""
        seen, out = set(), []
        for m in self._models.values():
            if ids is not None and m["id"] not in ids:
                continue
            for f in m.get("files", []):
                key = (f["folder"], f["name"])
                if key not in seen:
                    seen.add(key)
                    out.append(f)
        return out
