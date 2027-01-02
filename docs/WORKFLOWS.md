# Video workflows against ComfyUI's official examples

The studio builds its ComfyUI graphs in `studio/workflows.py`. Each video workflow was checked against
ComfyUI's own example for the same model, from the official templates repository
(`Comfy-Org/workflow_templates`, folder `templates/`, read on 2 January 2027). Where they differ,
the table says why.

## LTX-Video 2B 0.9.5 (`ltxv_2b`) vs `ltxv_image_to_video.json`

| | ComfyUI example | Studio | Why |
|---|---|---|---|
| Nodes | LoadImage → LTXVImgToVideo → LTXVConditioning → LTXVScheduler + KSamplerSelect → SamplerCustom → VAEDecode → CreateVideo → SaveVideo | the same | |
| Start-image strength (LTXVImgToVideo) | **0.15** | **1.0** (setting `model_params`) | The clip must match the picture the person approved. On a real test (same picture, seed and prompt) 0.15 moved slightly more smoothly (53 of 255 against 48) but changed the fox's coat and the background. |
| LTXVPreprocess | not used | off (`img_compression` 0); used only when ComfyUI has the node | ComfyUI's LTX 2.x examples use it (compression 18-35). On 0.9.5, compression 35 gave no clear gain (47 of 255 against 48). |
| Size / length | 768×512, 97 frames | 768×448 (16:9), frames for the clip length (73 for 3 s at 24 fps) | Shorter clips and a 16:9 size keep an M1 Max run near 6 minutes. |
| Steps / cfg / sampler | 30 / 3 / euler | 30 / 3 / euler | |
| Scheduler | LTXVScheduler 2.05, 0.95, stretch, terminal 0.1 | the same | |
| LTXVConditioning frame rate | 25 | 24 (the clip's frame rate) | The studio conditions on the rate it saves at; small difference. |
| Output fps | 24 | 24 | |
| Text encoder | t5xxl_fp16, type ltxv | the same | |
| Negative prompt | "low quality, worst quality, deformed, distorted, disfigured, motion smear, motion artifacts, fused fingers, bad anatomy, weird hand, ugly" | the director's, or by default "low quality, worst quality, deformed, distorted, disfigured, motion smear, motion artifacts, morphing, extra legs, extra limbs, extra tail, flicker, cartoon, text, watermark, logo" | Both list only artefacts. Words that ban movement ("fast motion", "camera shake") are taken out of the director's negative prompts. |
| Positive prompt | one long paragraph describing the subject moving ("A red fox moving gracefully…") | the director's motion prompt: the main action under way from the first second, in order, with a camera move | The real clips barely moved when the prompt said "stands" and "holds still". |

## LTX-Video 2B 0.9.8 distilled (`ltxv_2b_distilled`)

ComfyUI's core templates have no example for the distilled 2B model (Lightricks' own workflows use
their ComfyUI-LTXVideo add-on nodes). The studio uses the same graph as the full model with 8 steps
and cfg 1, which is what distilled LTX models expect. Start-image strength and compression work as
for the full model. Not checked against an official example.

## Wan 2.2 TI2V 5B (`wan22_ti2v_5b`) vs `video_wan2_2_5B_ti2v.json`

| | ComfyUI example | Studio | Why |
|---|---|---|---|
| Nodes | UNETLoader, CLIPLoader (wan), VAELoader, ModelSamplingSD3, Wan22ImageToVideoLatent, KSampler, VAEDecode, CreateVideo, SaveVideo | the same | |
| Size / length | **1280×704, 121 frames** | 832×480, frames for the clip length (73 for 3 s) | The model is trained at 720p; the smaller size keeps it usable on an M1 Max but may cost detail. |
| Text encoder | umt5_xxl_fp8_e4m3fn_scaled | umt5_xxl_fp16 | Apple's Metal backend can't run fp8. |
| Shift / steps / cfg / sampler / scheduler | 8 / 20 / 5 / uni_pc / simple | the same | |
| Negative prompt | Wan's standard Chinese negative, which includes 静态 / 静止 / 静止不动的画面 (static, still, a motionless picture) | the director's, or the studio's default (artefacts only) | Wan's own negative asks for movement by banning stillness; the studio doesn't add those words yet. Worth trying if Wan clips come out still. |
| Output fps | 24 | 24 | |

## Wan 2.1 I2V 14B (`wan21_i2v_14b`) vs `image_to_video_wan.json`

| | ComfyUI example | Studio | Why |
|---|---|---|---|
| Nodes | UNETLoader, CLIPLoader, VAELoader, CLIPVisionLoader, CLIPVisionEncode (crop none), WanImageToVideo, ModelSamplingSD3, KSampler, VAEDecode, CreateVideo, SaveVideo | the same, with UnetLoaderGGUF | |
| Model file | wan2.1_i2v_480p_14B_fp16 | Q4_K_M GGUF | Fits in unified memory on a Mac. |
| Size / length | 512×512, 33 frames | 832×480 (16:9), frames for the clip length (49 for 3 s at 16 fps) | 832×480 is the 480p model's native 16:9 size. |
| Text encoder | umt5_xxl_fp8_e4m3fn_scaled | umt5_xxl_fp16 | No fp8 on Metal. |
| Shift / steps / cfg / sampler / scheduler | 8 / 20 / 6 / uni_pc / simple | the same | |
| Negative prompt | Wan's Chinese negative (bans stillness, as above) | the director's, or the default | As for Wan 2.2. |
| Output fps | 16 | 16 | |

## Stable Video Diffusion XT (`svd_xt`) vs `txt_to_image_to_video.json` (its SVD half)

| | ComfyUI example | Studio | Why |
|---|---|---|---|
| Nodes | ImageOnlyCheckpointLoader, VideoLinearCFGGuidance (min_cfg 1), SVD_img2vid_Conditioning, KSampler, VAEDecode, CreateVideo | the same | |
| Size / frames | 1024×576, 25 frames | 1024×576 (16:9), 24 frames for 3 s | SVD XT is trained on 25 frames; 24 is one short. |
| Conditioning fps | **6** | **8** | The example conditions on 6 fps and saves at 10. |
| Output fps | **10** | **8** | A 3-second clip at 8 fps; the example's 25 frames at 10 fps is 2.5 s. |
| Motion bucket | 127 | 60 / 127 / 200 from the take's motion intensity | SVD has no text prompt: the intensity is the only way to ask for more movement. Takes of one image get different intensities. |
| Steps / cfg / sampler / scheduler | 20 / 2.5 / euler / karras | the same | |
| Augmentation | 0 | 0 | |

## LTX 2.5 22B distilled (`ltx25_22b`) vs `video_ltx2_5_i2v.json` (ComfyUI 0.42.5)

The template as ComfyUI 0.42.5 ships it is kept in `tests/fixtures/video_ltx2_5_i2v.json` (its subgraph's nodes,
widget values and links). `tests/test_ltx25_06d.py` checks the studio's graph against it node by node and link by
link, and checks every node's inputs against ComfyUI 0.42.5. The settings that differ are the ones that worked on
the Mac.

| | ComfyUI template | Studio | Why |
|---|---|---|---|
| Nodes | UNETLoader, CLIPLoader (Gemma 3 12B int8 + projection, type ltxv), two VAELoaders (video, audio), ResizeImageMaskNode, LTXVPreprocess, CLIPTextEncode ×2, LTXVConditioning; stage 1: EmptyLTXVLatentVideo, LTXVImgToVideoInplace, LTXVEmptyLatentAudio, LTXVConcatAVLatent, LTXVDualCFGGuider, RandomNoise, KSamplerSelect, ManualSigmas, SamplerCustomAdvanced, LTXVSeparateAVLatent; LatentUpscaleModelLoader + LTXVLatentUpsampler; stage 2 the same with its own sigmas; VAEDecodeTiled, LTXVAudioVAEDecode, CreateVideo | the same, wired the same | |
| Prompt enhancer | TextGenerateLTX2Prompt with Gemma 4 E2B, a switch and a preview | left out | The director writes the prompt (with the LTX 2.5 guide). It would also load a second language model. |
| Resize | ResizeImageMaskNode, longer side 1536 | ImageScale (lanczos, centre crop) to the clip's size | Exactly the latent's size, so the start frame isn't stretched. |
| LTXVPreprocess | img_compression **18** | **35**, the same picture into both stages | Worked on the Mac; less compression gave more still clips. |
| Size | 1280×720, stage 1 at half size | **1024×576** (16:9), stage 1 at **512×288** | Fits the M1 Max's memory; 576×1024, 768×768 and 576×704 for the other shapes. |
| Length | 5 s × 24 fps + 1 = 121 | frames for the clip (73 for 3 s), 8n+1, **at most 121 (5 s)** | 6 s ran out of memory. |
| Start-image strength | 0.7 then 1.0 | the same | |
| Sampler | euler_ancestral | the same | |
| Sigmas | 1.0, 0.99375, 0.9875, 0.98125, 0.975, 0.909375, 0.725, 0.421875, 0.0 / 0.85, 0.725, 0.4219, 0.0 | the same | |
| Guider | LTXVDualCFGGuider, video 1, audio 1 | the same | |
| Stage 2 seed | 42, fixed | the same | |
| Decode | VAEDecodeTiled 512 / 64 / temporal 64 / 16 | **192 / 48**, temporal size = the whole clip (one time piece), overlap 8 | Smaller tiles fit memory on the Mac; one time piece avoids a seam in the middle of the clip. |
| Sound | decoded and muxed into the video | the audio latent is made (the model needs it) but **not decoded**; CreateVideo without audio | Left out of the exported video for now. |
| Frame rate | 24 | 24 | |

**Preview** (`quality: "preview"`) stops after stage 1 and decodes the 512×288 latent: no upscaler, no second
stage. It is the quality the example clips use; "Make it full quality" makes the same take (same seed and
prompt) with both stages.

## Tuning LTX-Video on the Mac

`strength` and `img_compression` are in each LTX model's `params` (`studio/models.py`) and can be
changed without code:

* in Settings (`PATCH /api/settings`): `{"model_params": {"ltxv_2b": {"strength": 1.0, "img_compression": 0}}}`,
* or in `data/models.json`: `[{"id": "ltxv_2b", "params": {"strength": 0.6}}]` (only the values given change).

To compare settings on a real Mac, make several clips from one image with the same seed and prompt,
one per setting, and read the time and measured movement of each (nothing runs until you start it):

```bash
.venv/bin/python scripts/real_test.py --use-photo --photo "/path/to/the approved image.png" \
    --video-model ltxv_2b --seed 1234 --sweep 1.0:0,1.0:35,0.6:0,0.15:0 \
    --motion "A red fox walks steadily forward through fresh snow on a quiet old-town street at night, lifting each paw high and placing it down, its shoulders rolling and its bushy tail swaying behind it. It keeps walking past the camera, its head turning to follow a sound as it goes, leaving a trail of paw prints. The camera tracks sideways alongside the fox at eye level, and the stone walls slide past in the blurred background. Snowflakes fall through the cold blue light. Realistic wildlife footage, natural speed."
```

Each `--sweep` item is `strength:compression` (compression 0 = off). About 6 minutes per clip on an
M1 Max. Watch the clips side by side before choosing: the most movement isn't always the best.

What was measured on Ben's Mac (same picture, size, steps and seed, 3 s each): the old "holds still"
prompt, 1.5 of 255 from the first to the last frame; a walking prompt with strength 1.0, 48; plus
LTXVPreprocess 35, 47; strength 0.15, 53 but the coat and background drifted from the picture. With
strength 1.0 the fox's body bent unnaturally in the last second in both clips. That is one picture and
one seed, so it isn't final.
