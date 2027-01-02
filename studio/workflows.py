"""Builds ComfyUI API-format graphs ("prompts") for each model family.

Each builder returns ``{node_id: {"class_type": ..., "inputs": {...}}}``.
Links are ``[node_id, output_index]``. Only core ComfyUI nodes are used, plus
``UnetLoaderGGUF`` from ComfyUI-GGUF for the quantised FLUX / Wan 14B models.

Input images must already be uploaded to ComfyUI (``comfy.upload_image``);
pass the returned name as ``init_image`` / ``start_image``.
"""
from __future__ import annotations

import math

# Sizes are picked for quality on each family while keeping M1 Max run times sane.
IMAGE_SIZES = {  # SDXL / FLUX native ~1 MP buckets
    "16:9": (1344, 768), "9:16": (768, 1344), "1:1": (1024, 1024), "4:5": (896, 1120),
}
VIDEO_SIZES = {
    "ltxv": {"16:9": (768, 448), "9:16": (448, 768), "1:1": (576, 576), "4:5": (512, 640)},
    "wan22_5b": {"16:9": (832, 480), "9:16": (480, 832), "1:1": (640, 640), "4:5": (576, 704)},
    "wan21_i2v": {"16:9": (832, 480), "9:16": (480, 832), "1:1": (624, 624), "4:5": (544, 672)},
    "svd": {"16:9": (1024, 576), "9:16": (576, 1024), "1:1": (768, 768), "4:5": (640, 768)},
}
VIDEO_PREFIX = "video_studio/clip"
# Used when a motion prompt comes without a negative prompt. Only artefacts: nothing here bans movement
# (a negative with "fast motion" or "camera shake" kept real LTX-Video clips nearly still).
DEFAULT_VIDEO_NEGATIVE = ("low quality, worst quality, deformed, distorted, disfigured, motion smear, motion artifacts, "
                          "morphing, extra legs, extra limbs, extra tail, flicker, cartoon, text, watermark, logo")
# Per-model values that can be tuned without code (the setting ``model_params``, or a clip's own
# ``params``): name -> (lowest, highest, type). For LTX-Video:
#   strength         how strongly the start image is kept (LTXVImgToVideo). 1.0 (the default) keeps the
#                    clip on the picture the person approved; ComfyUI's own example uses 0.15, which
#                    moved a little more smoothly on a real test but changed the fox's coat and the
#                    background, so it isn't the default.
#   img_compression  LTXVPreprocess compression of the start image (0 = off, the default). ComfyUI's LTX
#                    2.x examples use 18-35; on LTX-Video 2B 0.9.5 35 gave no clear gain in a real test.
#                    Used only when the running ComfyUI has the LTXVPreprocess node.
TUNABLE = {"strength": (0.0, 1.0, float), "img_compression": (0, 100, int)}
PREPROCESS_NODE = "LTXVPreprocess"
IMAGE_PREFIX = "video_studio/image"


def image_size(aspect: str) -> tuple[int, int]:
    return IMAGE_SIZES.get(aspect, IMAGE_SIZES["16:9"])


def video_size(family: str, aspect: str) -> tuple[int, int]:
    sizes = VIDEO_SIZES.get(family, VIDEO_SIZES["ltxv"])
    return sizes.get(aspect, sizes["16:9"])


def frame_count(seconds: float, fps: int, step: int) -> int:
    """Frames for ``seconds`` of video, snapped to the model's ``step*n + 1`` rule."""
    raw = max(1, round(seconds * fps))
    if step <= 1:
        return raw
    return max(step + 1, math.ceil((raw - 1) / step) * step + 1)


class Graph:
    def __init__(self):
        self.nodes: dict[str, dict] = {}

    def add(self, class_type: str, **inputs) -> str:
        nid = str(len(self.nodes) + 1)
        self.nodes[nid] = {"class_type": class_type, "inputs": inputs}
        return nid


def out(nid: str, idx: int = 0) -> list:
    return [nid, idx]


def _save_video(g: Graph, images, fps: float, legacy: bool = False) -> str:
    video = g.add("CreateVideo", images=images, fps=float(fps))
    if legacy:  # ComfyUI builds before SaveVideo's format became a dynamic combo
        return g.add("SaveVideo", video=out(video), filename_prefix=VIDEO_PREFIX, format="mp4", codec="h264")
    return g.add("SaveVideo", video=out(video), filename_prefix=VIDEO_PREFIX, format="mp4")


# -- images ---------------------------------------------------------------

def build_image(model: dict, prompt: str, negative: str, seed: int, aspect: str,
                init_image: str | None = None, denoise: float = 1.0,
                overrides: dict | None = None) -> dict:
    p = {**model.get("params", {}), **(overrides or {})}
    w, h = image_size(aspect)
    g = Graph()
    files = {f["folder"]: f["name"] for f in model["files"]}
    if model["family"] == "sdxl":
        ckpt = g.add("CheckpointLoaderSimple", ckpt_name=files["checkpoints"])
        m, clip, vae = out(ckpt, 0), out(ckpt, 1), out(ckpt, 2)
        pos = g.add("CLIPTextEncode", text=prompt, clip=clip)
        neg = g.add("CLIPTextEncode", text=negative or "", clip=clip)
        pos_o, neg_o = out(pos), out(neg)
    elif model["family"] == "flux":
        unet_file = next(f for f in model["files"] if f["folder"] in ("unet", "diffusion_models"))
        if unet_file.get("gguf") or unet_file["name"].endswith(".gguf"):
            unet = g.add("UnetLoaderGGUF", unet_name=unet_file["name"])
        else:
            unet = g.add("UNETLoader", unet_name=unet_file["name"], weight_dtype="default")
        encoders = [f["name"] for f in model["files"] if f["folder"] == "text_encoders"]
        clip_n = g.add("DualCLIPLoader", clip_name1=encoders[0], clip_name2=encoders[1], type="flux")
        vae_n = g.add("VAELoader", vae_name=files["vae"])
        m, clip, vae = out(unet), out(clip_n), out(vae_n)
        pos = g.add("CLIPTextEncode", text=prompt, clip=clip)
        pos_o = out(pos)
        if p.get("guidance") is not None:
            pos_o = out(g.add("FluxGuidance", conditioning=pos_o, guidance=float(p["guidance"])))
        # FLUX runs at cfg 1, so the negative is ignored; feed zeroed conditioning.
        neg_o = out(g.add("ConditioningZeroOut", conditioning=out(pos)))
    else:
        raise ValueError(f"Not an image model family: {model['family']}")

    if init_image:
        img = g.add("LoadImage", image=init_image)
        scaled = g.add("ImageScale", image=out(img), upscale_method="lanczos", width=w, height=h, crop="center")
        latent = g.add("VAEEncode", pixels=out(scaled), vae=vae)
    elif model["family"] == "flux":
        latent = g.add("EmptySD3LatentImage", width=w, height=h, batch_size=1)
    else:
        latent = g.add("EmptyLatentImage", width=w, height=h, batch_size=1)
    ks = g.add("KSampler", model=m, seed=int(seed), steps=int(p["steps"]), cfg=float(p["cfg"]),
               sampler_name=p["sampler"], scheduler=p["scheduler"], positive=pos_o, negative=neg_o,
               latent_image=out(latent), denoise=float(denoise if init_image else 1.0))
    dec = g.add("VAEDecode", samples=out(ks), vae=vae)
    g.add("SaveImage", images=out(dec), filename_prefix=IMAGE_PREFIX)
    return g.nodes


def build_upscale(model: dict, image: str, overrides: dict | None = None) -> dict:
    p = {**model.get("params", {}), **(overrides or {})}
    g = Graph()
    loader = g.add("UpscaleModelLoader", model_name=model["files"][0]["name"])
    img = g.add("LoadImage", image=image)
    up = g.add("ImageUpscaleWithModel", upscale_model=out(loader), image=out(img))
    # The model upscales 4x; scale back down to the requested factor for a crisp result.
    scaled = g.add("ImageScaleBy", image=out(up), upscale_method="lanczos", scale_by=float(p["scale"]) / 4.0)
    g.add("SaveImage", images=out(scaled), filename_prefix=IMAGE_PREFIX + "_upscaled")
    return g.nodes


# -- video ----------------------------------------------------------------

def clean_params(values: dict | None) -> dict:
    """Only the ``TUNABLE`` values, each in range (out-of-range numbers are clamped; others dropped)."""
    out = {}
    for k, v in (values or {}).items():
        if k not in TUNABLE or isinstance(v, bool):
            continue
        lo, hi, kind = TUNABLE[k]
        try:
            out[k] = max(lo, min(hi, kind(v)))
        except (TypeError, ValueError):
            continue
    return out


def build_video(model: dict, prompt: str, negative: str, seed: int, aspect: str,
                start_image: str, seconds: float = 3.0, overrides: dict | None = None,
                legacy_save: bool = False, nodes: set | None = None) -> dict:
    """``nodes``: node types the running ComfyUI has, when known. Optional nodes (LTXVPreprocess) are
    only used when it is known to have them."""
    p = {**model.get("params", {}), **(overrides or {})}
    fam = model["family"]
    fps = int(model.get("fps", 24))
    length = frame_count(seconds, fps, int(model.get("frame_step", 1)))
    w, h = video_size(fam, aspect)
    files = {f["folder"]: f["name"] for f in model["files"]}
    g = Graph()
    img = g.add("LoadImage", image=start_image)
    negative = negative or DEFAULT_VIDEO_NEGATIVE

    if fam == "ltxv":
        ckpt = g.add("CheckpointLoaderSimple", ckpt_name=files["checkpoints"])
        clip = g.add("CLIPLoader", clip_name=files["text_encoders"], type="ltxv")
        pos = g.add("CLIPTextEncode", text=prompt, clip=out(clip))
        neg = g.add("CLIPTextEncode", text=negative, clip=out(clip))
        tuned = clean_params(p)
        start = out(img)
        compression = tuned.get("img_compression", 0)
        if compression and PREPROCESS_NODE in (nodes or ()):
            start = out(g.add(PREPROCESS_NODE, image=start, img_compression=int(compression)))
        i2v = g.add("LTXVImgToVideo", positive=out(pos), negative=out(neg), vae=out(ckpt, 2), image=start,
                    width=w, height=h, length=length, batch_size=1, strength=float(tuned.get("strength", 1.0)))
        cond = g.add("LTXVConditioning", positive=out(i2v, 0), negative=out(i2v, 1), frame_rate=float(fps))
        sched = g.add("LTXVScheduler", steps=int(p["steps"]), max_shift=2.05, base_shift=0.95,
                      stretch=True, terminal=0.1, latent=out(i2v, 2))
        sampler = g.add("KSamplerSelect", sampler_name=p["sampler"])
        samp = g.add("SamplerCustom", model=out(ckpt, 0), add_noise=True, noise_seed=int(seed),
                     cfg=float(p["cfg"]), positive=out(cond, 0), negative=out(cond, 1),
                     sampler=out(sampler), sigmas=out(sched), latent_image=out(i2v, 2))
        dec = g.add("VAEDecode", samples=out(samp, 0), vae=out(ckpt, 2))
    elif fam == "wan22_5b":
        unet = g.add("UNETLoader", unet_name=files["diffusion_models"], weight_dtype="default")
        ms = g.add("ModelSamplingSD3", model=out(unet), shift=float(p["shift"]))
        clip = g.add("CLIPLoader", clip_name=files["text_encoders"], type="wan")
        vae = g.add("VAELoader", vae_name=files["vae"])
        pos = g.add("CLIPTextEncode", text=prompt, clip=out(clip))
        neg = g.add("CLIPTextEncode", text=negative, clip=out(clip))
        lat = g.add("Wan22ImageToVideoLatent", vae=out(vae), width=w, height=h, length=length,
                    batch_size=1, start_image=out(img))
        ks = g.add("KSampler", model=out(ms), seed=int(seed), steps=int(p["steps"]), cfg=float(p["cfg"]),
                   sampler_name=p["sampler"], scheduler=p["scheduler"], positive=out(pos),
                   negative=out(neg), latent_image=out(lat), denoise=1.0)
        dec = g.add("VAEDecode", samples=out(ks), vae=out(vae))
    elif fam == "wan21_i2v":
        unet_file = next(f for f in model["files"] if f["folder"] in ("unet", "diffusion_models"))
        if unet_file["name"].endswith(".gguf"):
            unet = g.add("UnetLoaderGGUF", unet_name=unet_file["name"])
        else:
            unet = g.add("UNETLoader", unet_name=unet_file["name"], weight_dtype="default")
        ms = g.add("ModelSamplingSD3", model=out(unet), shift=float(p["shift"]))
        clip = g.add("CLIPLoader", clip_name=files["text_encoders"], type="wan")
        vae = g.add("VAELoader", vae_name=files["vae"])
        cv = g.add("CLIPVisionLoader", clip_name=files["clip_vision"])
        cve = g.add("CLIPVisionEncode", clip_vision=out(cv), image=out(img), crop="none")
        pos = g.add("CLIPTextEncode", text=prompt, clip=out(clip))
        neg = g.add("CLIPTextEncode", text=negative, clip=out(clip))
        i2v = g.add("WanImageToVideo", positive=out(pos), negative=out(neg), vae=out(vae), width=w, height=h,
                    length=length, batch_size=1, clip_vision_output=out(cve), start_image=out(img))
        ks = g.add("KSampler", model=out(ms), seed=int(seed), steps=int(p["steps"]), cfg=float(p["cfg"]),
                   sampler_name=p["sampler"], scheduler=p["scheduler"], positive=out(i2v, 0),
                   negative=out(i2v, 1), latent_image=out(i2v, 2), denoise=1.0)
        dec = g.add("VAEDecode", samples=out(ks), vae=out(vae))
    elif fam == "svd":
        ckpt = g.add("ImageOnlyCheckpointLoader", ckpt_name=files["checkpoints"])
        guided = g.add("VideoLinearCFGGuidance", model=out(ckpt, 0), min_cfg=float(p["min_cfg"]))
        cond = g.add("SVD_img2vid_Conditioning", clip_vision=out(ckpt, 1), init_image=out(img), vae=out(ckpt, 2),
                     width=w, height=h, video_frames=length, motion_bucket_id=int(p["motion_bucket_id"]),
                     fps=fps, augmentation_level=float(p["augmentation_level"]))
        ks = g.add("KSampler", model=out(guided), seed=int(seed), steps=int(p["steps"]), cfg=float(p["cfg"]),
                   sampler_name=p["sampler"], scheduler=p["scheduler"], positive=out(cond, 0),
                   negative=out(cond, 1), latent_image=out(cond, 2), denoise=1.0)
        dec = g.add("VAEDecode", samples=out(ks), vae=out(ckpt, 2))
    else:
        raise ValueError(f"Not a video model family: {fam}")

    _save_video(g, out(dec), fps, legacy=legacy_save)
    return g.nodes


def describe_video(model: dict, aspect: str, seconds: float) -> dict:
    fps = int(model.get("fps", 24))
    w, h = video_size(model["family"], aspect)
    frames = frame_count(seconds, fps, int(model.get("frame_step", 1)))
    return {"width": w, "height": h, "fps": fps, "frames": frames, "duration": round(frames / fps, 2)}
