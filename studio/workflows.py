"""Builds ComfyUI API-format graphs ("prompts") for each model family.

Each builder returns ``{node_id: {"class_type": ..., "inputs": {...}}}``.
Links are ``[node_id, output_index]``. Only core ComfyUI nodes are used, plus
``UnetLoaderGGUF`` from ComfyUI-GGUF for the quantised FLUX / Wan 14B / Qwen-Image models.

The image families of task 06c follow ComfyUI 0.42.5's own templates (workflow templates 0.11.96), node
for node apart from the files and the fp16 node (``NEW_IMAGE_NODES`` lists what each needs; all are in
ComfyUI 0.42.5's core, checked in its code):

* ``zimage``      image_z_image_turbo
* ``flux2``       image_flux2_klein_text_to_image (distilled), references as in
                  image_flux2_klein_image_edit_4b_distilled
* ``qwen_image``  image_qwen_Image_2512 with its Lightning LoRA on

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
    # LTX 2.5: the full size after the x2 upscaler. Every side is a multiple of 64, so the first stage at
    # half size is still on LTX's 32-pixel grid (16:9: 512x288 first, then 1024x576).
    "ltx25": {"16:9": (1024, 576), "9:16": (576, 1024), "1:1": (768, 768), "4:5": (576, 704)},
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
# Qwen-Image's own sizes (its model card and the template's note), about 1.6 megapixels.
QWEN_IMAGE_SIZES = {"16:9": (1664, 928), "9:16": (928, 1664), "1:1": (1328, 1328), "4:5": (1184, 1472)}
# Nodes each newer image family needs beyond the ones every ComfyUI has had for years. The studio asks the
# running ComfyUI for them before a job (``missing_nodes``), so an older ComfyUI gets a plain message.
NEW_IMAGE_NODES = {
    "zimage": ["ModelSamplingAuraFlow", "ModelComputeDtype"],
    "flux2": ["EmptyFlux2LatentImage", "Flux2Scheduler", "CFGGuider", "SamplerCustomAdvanced", "KSamplerSelect",
              "RandomNoise", "ModelComputeDtype", "ReferenceLatent", "ImageScaleToTotalPixels"],
    "qwen_image": ["ModelSamplingAuraFlow", "LoraLoaderModelOnly"],
}
# ModelComputeDtype's choices (comfy_extras/nodes_model_advanced.py).
COMPUTE_DTYPES = ("default", "fp32", "fp16", "bf16")


def image_size(aspect: str, family: str | None = None) -> tuple[int, int]:
    sizes = QWEN_IMAGE_SIZES if family == "qwen_image" else IMAGE_SIZES
    return sizes.get(aspect, sizes["16:9"])


def image_nodes(model: dict, references: bool = False) -> list[str]:
    """The newer nodes a job of this image model uses (see ``NEW_IMAGE_NODES``)."""
    fam = model.get("family")
    need = list(NEW_IMAGE_NODES.get(fam, []))
    if fam == "flux2" and not references:
        need = [n for n in need if n not in ("ReferenceLatent", "ImageScaleToTotalPixels")]
    if not _compute_dtype(model):
        need = [n for n in need if n != "ModelComputeDtype"]
    if fam == "qwen_image" and not (model.get("params") or {}).get("lora"):
        need = [n for n in need if n != "LoraLoaderModelOnly"]
    return need


def _compute_dtype(model: dict) -> str | None:
    d = model.get("compute_dtype")
    return d if d in COMPUTE_DTYPES and d != "default" else None


def _diffusion_loader(g: "Graph", model: dict) -> str:
    """UNETLoader, or UnetLoaderGGUF for a .gguf file, then ModelComputeDtype when the model asks for one
    (fp16 on a Mac where ComfyUI would pick emulated bf16; see models.py)."""
    f = next(f for f in model["files"] if f["folder"] in ("unet", "diffusion_models"))
    if f.get("gguf") or f["name"].lower().endswith(".gguf"):
        m = g.add("UnetLoaderGGUF", unet_name=f["name"])
    else:
        m = g.add("UNETLoader", unet_name=f["name"], weight_dtype="default")
    dtype = _compute_dtype(model)
    if dtype:
        m = g.add("ModelComputeDtype", model=out(m), dtype=dtype)
    return m


def video_size(family: str, aspect: str) -> tuple[int, int]:
    sizes = VIDEO_SIZES.get(family, VIDEO_SIZES["ltxv"])
    return sizes.get(aspect, sizes["16:9"])


def frame_count(seconds: float, fps: int, step: int, max_seconds: float | None = None) -> int:
    """Frames for ``seconds`` of video, snapped to the model's ``step*n + 1`` rule (LTX: 8n+1, so 3 s at
    24 fps is 73 frames). With ``max_seconds`` (LTX 2.5: 5 s, since 6 s ran out of memory on a 64 GB Mac)
    the count never goes over that length: it snaps down instead."""
    raw = max(1, round(seconds * fps))
    if step <= 1:
        count = raw
    else:
        count = max(step + 1, math.ceil((raw - 1) / step) * step + 1)
    if max_seconds:
        count = min(count, frame_count(max_seconds, fps, step))   # 5 s at 24 fps: 121 frames (8 x 15 + 1)
    return count


def clip_seconds_for(model: dict, seconds: float) -> float:
    """The clip length a model can make: ``seconds``, or its ``max_seconds`` when that is shorter."""
    top = model.get("max_seconds")
    return min(float(seconds), float(top)) if top else float(seconds)


def model_frames(model: dict, seconds: float) -> int:
    return frame_count(seconds, int(model.get("fps", 24)), int(model.get("frame_step", 1)), model.get("max_seconds"))


class Graph:
    def __init__(self):
        self.nodes: dict[str, dict] = {}

    def add(self, class_type: str, _phase: tuple[str, float] | None = None, **inputs) -> str:
        """``_phase``: (what the job is doing while this node runs, its share of the whole job). It goes in
        the node's ``_meta`` (which ComfyUI ignores), so the progress reader can say "Decoding" and keep
        the bar moving in step across several samplers (``comfy._WsProgress``)."""
        nid = str(len(self.nodes) + 1)
        self.nodes[nid] = {"class_type": class_type, "inputs": inputs}
        if _phase:
            self.nodes[nid]["_meta"] = {"title": _phase[0], "phase": _phase[0], "weight": float(_phase[1])}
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
                overrides: dict | None = None, reference_images: list[str] | None = None) -> dict:
    """``init_image``: start from this picture (image to image, ``denoise`` of it redrawn). FLUX.2 klein
    takes it as a reference picture instead, the way the model is made to use pictures (denoise doesn't
    apply). ``reference_images``: more reference pictures for models with ``references`` (FLUX.2 klein,
    up to ``max_references``); other models ignore them."""
    fam = model["family"]
    if fam == "flux2":
        refs = ([init_image] if init_image else []) + list(reference_images or [])
        return build_flux2(model, prompt, seed, aspect, refs[:int(model.get("max_references") or 4)], overrides)
    p = {**model.get("params", {}), **(overrides or {})}
    w, h = image_size(aspect, fam)
    g = Graph()
    files = {f["folder"]: f["name"] for f in model["files"]}
    if fam == "sdxl":
        ckpt = g.add("CheckpointLoaderSimple", ckpt_name=files["checkpoints"])
        m, clip, vae = out(ckpt, 0), out(ckpt, 1), out(ckpt, 2)
        pos = g.add("CLIPTextEncode", text=prompt, clip=clip)
        neg = g.add("CLIPTextEncode", text=negative or model.get("negative") or "", clip=clip)
        pos_o, neg_o = out(pos), out(neg)
    elif fam == "flux":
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
    elif fam in ("zimage", "qwen_image"):
        unet = _diffusion_loader(g, model)
        if fam == "qwen_image" and p.get("lora"):
            unet = g.add("LoraLoaderModelOnly", model=out(unet), lora_name=str(p["lora"]),
                         strength_model=float(p.get("lora_strength", 1.0)))
        sampling = g.add("ModelSamplingAuraFlow", model=out(unet), shift=float(p.get("shift", 3.0)))
        clip_n = g.add("CLIPLoader", clip_name=files["text_encoders"],
                       type="lumina2" if fam == "zimage" else "qwen_image", device="default")
        vae_n = g.add("VAELoader", vae_name=files["vae"])
        m, clip, vae = out(sampling), out(clip_n), out(vae_n)
        pos = g.add("CLIPTextEncode", text=prompt, clip=clip)
        pos_o = out(pos)
        if (fam == "zimage") or (float(p["cfg"]) <= 1.0):
            # At cfg 1 or less the sampler ignores the negative (Z-Image Turbo's template and Qwen-Image with
            # its Lightning LoRA), so it is zeroed as the templates do; a negative counts only above cfg 1.
            neg_o = out(g.add("ConditioningZeroOut", conditioning=out(pos)))
        else:
            neg_o = out(g.add("CLIPTextEncode", text=negative or model.get("negative") or "", clip=clip))
    else:
        raise ValueError(f"Not an image model family: {fam}")

    if init_image:
        img = g.add("LoadImage", image=init_image)
        scaled = g.add("ImageScale", image=out(img), upscale_method="lanczos", width=w, height=h, crop="center")
        latent = g.add("VAEEncode", pixels=out(scaled), vae=vae)
    elif fam in ("flux", "zimage", "qwen_image"):
        latent = g.add("EmptySD3LatentImage", width=w, height=h, batch_size=1)
    else:
        latent = g.add("EmptyLatentImage", width=w, height=h, batch_size=1)
    ks = g.add("KSampler", model=m, seed=int(seed), steps=int(p["steps"]), cfg=float(p["cfg"]),
               sampler_name=p["sampler"], scheduler=p["scheduler"], positive=pos_o, negative=neg_o,
               latent_image=out(latent), denoise=float(denoise if init_image else 1.0))
    dec = g.add("VAEDecode", samples=out(ks), vae=vae)
    g.add("SaveImage", images=out(dec), filename_prefix=IMAGE_PREFIX)
    return g.nodes


def build_flux2(model: dict, prompt: str, seed: int, aspect: str, references: list[str],
                overrides: dict | None = None) -> dict:
    """FLUX.2 klein (distilled): the template's sampler chain, with each reference picture scaled to about
    one megapixel, encoded and set on both the prompt and the zeroed negative (ReferenceLatent, chained)."""
    p = {**model.get("params", {}), **(overrides or {})}
    w, h = image_size(aspect)
    files = {f["folder"]: f["name"] for f in model["files"]}
    g = Graph()
    unet = _diffusion_loader(g, model)
    clip = g.add("CLIPLoader", clip_name=files["text_encoders"], type="flux2", device="default")
    vae = g.add("VAELoader", vae_name=files["vae"])
    pos = g.add("CLIPTextEncode", text=prompt, clip=out(clip))
    neg = g.add("ConditioningZeroOut", conditioning=out(pos))
    pos_o, neg_o = out(pos), out(neg)
    for name in references:
        img = g.add("LoadImage", image=name)
        scaled = g.add("ImageScaleToTotalPixels", image=out(img), upscale_method="nearest-exact", megapixels=1.0,
                       resolution_steps=1)
        lat = g.add("VAEEncode", pixels=out(scaled), vae=out(vae))
        pos_o = out(g.add("ReferenceLatent", conditioning=pos_o, latent=out(lat)))
        neg_o = out(g.add("ReferenceLatent", conditioning=neg_o, latent=out(lat)))
    empty = g.add("EmptyFlux2LatentImage", width=w, height=h, batch_size=1)
    sched = g.add("Flux2Scheduler", steps=int(p["steps"]), width=w, height=h)
    sampler = g.add("KSamplerSelect", sampler_name=p.get("sampler", "euler"))
    noise = g.add("RandomNoise", noise_seed=int(seed))
    guider = g.add("CFGGuider", model=out(unet), positive=pos_o, negative=neg_o, cfg=float(p.get("cfg", 1.0)))
    run = g.add("SamplerCustomAdvanced", noise=out(noise), guider=out(guider), sampler=out(sampler),
                sigmas=out(sched), latent_image=out(empty))
    dec = g.add("VAEDecode", samples=out(run, 0), vae=out(vae))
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
                legacy_save: bool = False, nodes: set | None = None, quality: str | None = None) -> dict:
    """``nodes``: node types the running ComfyUI has, when known. Optional nodes (LTXVPreprocess) are
    only used when it is known to have them. ``quality``: "full" or "preview" for models that have
    both (LTX 2.5); others ignore it."""
    p = {**model.get("params", {}), **(overrides or {})}
    fam = model["family"]
    if fam == "ltx25":
        return build_ltx25(model, prompt, negative, seed, aspect, start_image, seconds, p, quality, legacy_save)
    fps = int(model.get("fps", 24))
    length = model_frames(model, seconds)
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


def describe_video(model: dict, aspect: str, seconds: float, quality: str | None = None) -> dict:
    fps = int(model.get("fps", 24))
    w, h = video_size(model["family"], aspect)
    if model["family"] == "ltx25" and clip_quality(model, quality) == "preview":
        w, h = w // 2, h // 2
    frames = model_frames(model, seconds)
    return {"width": w, "height": h, "fps": fps, "frames": frames, "duration": round(frames / fps, 2)}


# -- LTX 2.5 ----------------------------------------------------------------------------------------
# Built from ComfyUI 0.42.5's template video_ltx2_5_i2v (its "Image to Video (LTX-2.5)" subgraph), without
# the prompt enhancer (TextGenerateLTX2Prompt and its Gemma 4 E2B loader), with what has worked on Ben's
# M1 Max (64 GB): half size first, the x2 latent upscaler, LTXVPreprocess 35 on the start picture in both
# stages, the template's sigmas and sampler, LTXVDualCFGGuider at 1 and 1, and VAEDecodeTiled with 192
# pixel tiles, an overlap of 48 and the whole clip in one time piece (smaller time pieces left visible
# jumps). The model makes sound as well; the audio latent is kept because the model denoises video and
# audio together, but the sound isn't decoded or saved (model "audio": False). docs/WORKFLOWS.md has the
# node-by-node comparison; tests/fixtures/video_ltx2_5_i2v.json is the template it is tested against.
QUALITIES = ("full", "preview")
# Shares of the whole job per phase (for the progress bar between samplers and through the decode, which
# sends no progress of its own). From the Mac runs: the decode took up to 40 of 25-80 minutes.
LTX25_PHASES = {
    "full": {"Loading the models": 0.08, "Stage 1 of 2 (half size)": 0.22, "Upscaling": 0.04,
             "Stage 2 of 2 (full size)": 0.26, "Decoding": 0.40},
    "preview": {"Loading the models": 0.15, "Stage 1 (half size)": 0.55, "Decoding": 0.30},
}


def clip_quality(model: dict, quality: str | None) -> str | None:
    """The quality a clip of ``model`` is made at: ``quality`` when the model has it, else its default.
    None for models without qualities."""
    qs = model.get("qualities")
    if not qs:
        return None
    if quality in qs:
        return quality
    return model.get("default_quality") or next(iter(qs))


def _decode_time_piece(frames: int) -> int:
    """VAEDecodeTiled's temporal_size that holds the whole clip in one piece: at least the clip's latent
    frames (8 video frames each, plus the first), in video frames, on the node's step of 4."""
    latent = (frames - 1) // 8 + 1
    return 8 * (latent + 1)


def build_ltx25(model: dict, prompt: str, negative: str, seed: int, aspect: str, start_image: str,
                seconds: float, p: dict, quality: str | None = None, legacy_save: bool = False) -> dict:
    quality = clip_quality(model, quality) or "full"
    phases = LTX25_PHASES[quality]
    names = list(phases)
    ph = lambda i: (names[i], phases[names[i]])  # noqa: E731
    fps = int(model.get("fps", 24))
    length = model_frames(model, seconds)
    w, h = video_size("ltx25", aspect)
    hw, hh = w // 2, h // 2
    files = {f["folder"]: f["name"] for f in model["files"]}
    vaes = [f["name"] for f in model["files"] if f["folder"] == "vae"]
    video_vae = next((n for n in vaes if "audio" not in n.lower()), vaes[0])
    audio_vae = next((n for n in vaes if "audio" in n.lower()), vaes[-1])
    tuned = clean_params(p)
    g = Graph()
    load = ph(0)
    unet = g.add("UNETLoader", _phase=load, unet_name=files["diffusion_models"], weight_dtype="default")
    clip = g.add("CLIPLoader", _phase=load, clip_name=files["text_encoders"], type="ltxv", device="default")
    vae = g.add("VAELoader", _phase=load, vae_name=video_vae)
    avae = g.add("VAELoader", _phase=load, vae_name=audio_vae)
    img = g.add("LoadImage", _phase=load, image=start_image)
    # The template scales the picture with ResizeImageMaskNode (longer side 1536); ImageScale to the
    # clip's own size does the same job with a core node whose inputs never changed.
    scaled = g.add("ImageScale", _phase=load, image=out(img), upscale_method="lanczos", width=w, height=h,
                   crop="center")
    pre = g.add("LTXVPreprocess", _phase=load, image=out(scaled),
                img_compression=int(tuned.get("img_compression", 35)))
    pos = g.add("CLIPTextEncode", _phase=load, text=prompt, clip=out(clip))
    neg = g.add("CLIPTextEncode", _phase=load, text=negative or model.get("negative") or DEFAULT_VIDEO_NEGATIVE,
                clip=out(clip))
    cond = g.add("LTXVConditioning", _phase=load, positive=out(pos), negative=out(neg), frame_rate=float(fps))
    # Stage 1: half size. Only the nodes that do the work carry the later phases (the samplers, the
    # upsampler, the decode): ComfyUI may run light nodes with no inputs from the stages early (RandomNoise,
    # KSamplerSelect, ManualSigmas, LatentUpscaleModelLoader, the empty latents), and the bar must not jump.
    s1 = ph(1)
    empty = g.add("EmptyLTXVLatentVideo", width=hw, height=hh, length=length, batch_size=1)
    i2v1 = g.add("LTXVImgToVideoInplace", vae=out(vae), image=out(pre), latent=out(empty),
                 strength=float(tuned.get("strength", 0.7)), bypass=False)
    audio = g.add("LTXVEmptyLatentAudio", frames_number=length, frame_rate=fps, batch_size=1,
                  audio_vae=out(avae))
    av1 = g.add("LTXVConcatAVLatent", video_latent=out(i2v1), audio_latent=out(audio))
    guide1 = g.add("LTXVDualCFGGuider", model=out(unet), positive=out(cond, 0), negative=out(cond, 1),
                   video_cfg=float(p.get("video_cfg", 1.0)), audio_cfg=float(p.get("audio_cfg", 1.0)))
    noise1 = g.add("RandomNoise", noise_seed=int(seed))
    sampler1 = g.add("KSamplerSelect", sampler_name=p.get("sampler", "euler_ancestral"))
    sig1 = g.add("ManualSigmas", sigmas=str(p["sigmas_1"]))
    run1 = g.add("SamplerCustomAdvanced", _phase=s1, noise=out(noise1), guider=out(guide1), sampler=out(sampler1),
                 sigmas=out(sig1), latent_image=out(av1))
    sep1 = g.add("LTXVSeparateAVLatent", _phase=s1, av_latent=out(run1, 0))
    video_latent = out(sep1, 0)
    if quality == "full":
        up = ph(2)
        upm = g.add("LatentUpscaleModelLoader", model_name=files["latent_upscale_models"])
        big = g.add("LTXVLatentUpsampler", _phase=up, samples=out(sep1, 0), upscale_model=out(upm), vae=out(vae))
        s2 = ph(3)
        i2v2 = g.add("LTXVImgToVideoInplace", vae=out(vae), image=out(pre), latent=out(big),
                     strength=float(p.get("strength_2", 1.0)), bypass=False)
        av2 = g.add("LTXVConcatAVLatent", video_latent=out(i2v2), audio_latent=out(sep1, 1))
        guide2 = g.add("LTXVDualCFGGuider", model=out(unet), positive=out(cond, 0),
                       negative=out(cond, 1), video_cfg=float(p.get("video_cfg", 1.0)),
                       audio_cfg=float(p.get("audio_cfg", 1.0)))
        noise2 = g.add("RandomNoise", noise_seed=int(p.get("stage2_seed", 42)))
        sampler2 = g.add("KSamplerSelect", sampler_name=p.get("sampler", "euler_ancestral"))
        sig2 = g.add("ManualSigmas", sigmas=str(p["sigmas_2"]))
        run2 = g.add("SamplerCustomAdvanced", _phase=s2, noise=out(noise2), guider=out(guide2),
                     sampler=out(sampler2), sigmas=out(sig2), latent_image=out(av2))
        sep2 = g.add("LTXVSeparateAVLatent", _phase=s2, av_latent=out(run2, 0))
        video_latent = out(sep2, 0)
    dec_phase = ph(len(names) - 1)
    dec = g.add("VAEDecodeTiled", _phase=dec_phase, samples=video_latent, vae=out(vae),
                tile_size=int(p.get("decode_tile", 192)), overlap=int(p.get("decode_overlap", 48)),
                temporal_size=_decode_time_piece(length), temporal_overlap=8)
    # No audio input: the sound is left out of the clip (and so of the exported video) for now.
    video = g.add("CreateVideo", _phase=dec_phase, images=out(dec), fps=float(fps))
    if legacy_save:
        g.add("SaveVideo", _phase=dec_phase, video=out(video), filename_prefix=VIDEO_PREFIX, format="mp4", codec="h264")
    else:
        g.add("SaveVideo", _phase=dec_phase, video=out(video), filename_prefix=VIDEO_PREFIX, format="mp4")
    return g.nodes
