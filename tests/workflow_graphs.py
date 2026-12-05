"""ComfyUI graphs for the workflow tests.

``make_graph`` builds the txt2img graph the identity rules were written
against; the ``CORE_V*_TWINS`` tables hold, per core rule, the pairs of
extras that rule must treat as one core.
"""


def make_node(class_type: str, **inputs) -> dict:
    return {"class_type": class_type, "inputs": inputs}


def make_graph(
    *,
    ckpt: str = "base.safetensors",
    loras: tuple[str, ...] = (),
    preview: bool = False,
    upscale: bool = False,
    face_detailer: bool = False,
    hires: bool = False,
    img2img: bool = False,
    input_picture: str = "in.png",
    extra: dict | None = None,
) -> dict:
    """A txt2img graph with optional plumbing, post-processing and LoRAs."""
    g = {"1": make_node("CheckpointLoaderSimple", ckpt_name=ckpt)}
    model, clip = ["1", 0], ["1", 1]
    for i, lora in enumerate(loras):
        node_id = f"L{i}"
        g[node_id] = make_node(
            "LoraLoader",
            lora_name=lora,
            strength_model=1.0,
            strength_clip=1.0,
            model=model,
            clip=clip,
        )
        model, clip = [node_id, 0], [node_id, 1]
    g["2"] = make_node("CLIPTextEncode", text="a cat", clip=clip)
    g["3"] = make_node("CLIPTextEncode", text="blurry", clip=clip)
    if img2img:
        g["10"] = make_node("LoadImage", image=input_picture)
        g["11"] = make_node("ImageScale", image=["10", 0], width=512, height=512)
        g["12"] = make_node("VAEEncode", pixels=["11", 0], vae=["1", 2])
        latent = ["12", 0]
    else:
        g["4"] = make_node("EmptyLatentImage", width=512, height=512, batch_size=1)
        latent = ["4", 0]
    g["5"] = make_node(
        "KSampler",
        model=model,
        positive=["2", 0],
        negative=["3", 0],
        latent_image=latent,
        seed=1,
        steps=20,
    )
    samples = ["5", 0]
    if hires:
        g["20"] = make_node("LatentUpscaleBy", samples=samples, scale_by=1.5)
        g["21"] = make_node(
            "KSampler",
            model=model,
            positive=["2", 0],
            negative=["3", 0],
            latent_image=["20", 0],
            seed=1,
            steps=10,
        )
        samples = ["21", 0]
    g["6"] = make_node("VAEDecode", samples=samples, vae=["1", 2])
    image = ["6", 0]
    if face_detailer:
        g["30"] = make_node("UltralyticsDetectorProvider", model_name="face_yolo.pt")
        g["31"] = make_node(
            "FaceDetailer",
            image=image,
            model=model,
            clip=clip,
            vae=["1", 2],
            positive=["2", 0],
            negative=["3", 0],
            bbox_detector=["30", 0],
        )
        image = ["31", 0]
    if upscale:
        g["40"] = make_node("UpscaleModelLoader", model_name="4x_ultra.pth")
        g["41"] = make_node(
            "ImageUpscaleWithModel", upscale_model=["40", 0], image=image
        )
        image = ["41", 0]
    if preview:
        g["50"] = make_node("PreviewImage", images=["6", 0])
    g["7"] = make_node("SaveImage", images=image, filename_prefix="out")
    g.update(extra or {})
    return g


def positive_through(node_id: str, node: dict) -> dict:
    """``extra`` putting *node* between the positive prompt and the sampler."""
    sampler = make_graph()["5"]
    sampler["inputs"]["positive"] = [node_id, 0]
    return {node_id: node, "5": sampler}


# name: (the clean graph's extra, its twin's extra)
CORE_V2_TWINS = {
    "orphan-encoder": (
        None,
        {"97": make_node("CLIPTextEncode", text="left", clip=["1", 1])},
    ),
    "orphan-chain": (
        None,
        {
            "96": make_node("Textbox", text="left"),
            "97": make_node("CLIPTextEncode", text=["96", 0], clip=["1", 1]),
        },
    ),
    "textbox": (
        None,
        {
            "96": make_node("Textbox", text="a cat"),
            "2": make_node("CLIPTextEncode", text=["96", 0], clip=["1", 1]),
        },
    ),
    "text-multiline": (
        None,
        {
            "96": make_node("Text Multiline", text="a cat"),
            "2": make_node("CLIPTextEncode", text=["96", 0], clip=["1", 1]),
        },
    ),
    # Not a sink by name: `Combine` matched it before #1696.
    "orphan-combine": (
        None,
        {
            "97": make_node(
                "ConditioningCombine", conditioning_1=["2", 0], conditioning_2=["2", 0]
            )
        },
    ),
    "film-grain": (
        None,
        {
            "95": make_node("PhotoFilmGrain", images=["6", 0], grain_intensity=0.1),
            "7": make_node("SaveImage", images=["95", 0], filename_prefix="out"),
        },
    ),
    "gguf-unet": (
        {"1": make_node("UNETLoader", unet_name="base.gguf")},
        {"1": make_node("UnetLoaderGGUF", unet_name="base.gguf")},
    ),
    "multigpu-unet": (
        {"1": make_node("UNETLoader", unet_name="base.gguf")},
        {"1": make_node("UNETLoaderDisTorch2MultiGPU", unet_name="base.gguf")},
    ),
    "shelf-checkpoint": (
        None,
        {"1": make_node("PixlStashCheckpointLoader", checkpoint_id="7")},
    ),
    "seed-variance": (
        None,
        positive_through(
            "94", make_node("SeedVarianceEnhancer", conditioning=["2", 0], strength=0.5)
        ),
    ),
}


def sampler_fed(input_name: str, node_id: str, node: dict, sampler=None) -> dict:
    """``extra`` feeding the sampler's *input_name* from *node*."""
    sampler = sampler or make_graph()["5"]
    sampler["inputs"][input_name] = [node_id, 0]
    return {node_id: node, "5": sampler}


def advanced_sampler(**inputs) -> dict:
    """KSamplerAdvanced with its own widget names, wired as the KSampler is."""
    wired = {
        k: v for k, v in make_graph()["5"]["inputs"].items() if isinstance(v, list)
    }
    widgets = dict(add_noise="enable", noise_seed=1, steps=20, start_at_step=0)
    return make_node("KSamplerAdvanced", **{**wired, **widgets, **inputs})


SAVER = make_node("PixlStashPictureSaver", images=["6", 0])


# name: (the clean graph's extra, its twin's extra)
CORE_V3_TWINS = {
    "seed": (None, sampler_fed("seed", "90", make_node("Seed", seed=5))),
    "jw-integer": (None, sampler_fed("steps", "90", make_node("JWInteger", value=8))),
    "primitive-int": (
        None,
        sampler_fed("steps", "90", make_node("PrimitiveInt", value=8)),
    ),
    "preview-any": (None, {"90": make_node("PreviewAny", source=["6", 0])}),
    "prompt-builder": (
        None,
        {
            "90": make_node("LoRACharacterPromptBuilder", prompt="a cat"),
            "2": make_node("CLIPTextEncode", text=["90", 0], clip=["1", 1]),
        },
    ),
    "project-loader": (
        {"7": SAVER},
        {
            "90": make_node("PixlStashProjectLoader", pixlstash_project="p"),
            "7": make_node("PixlStashPictureSaver", images=["6", 0], project=["90", 0]),
        },
    ),
    "aura-flow": (
        None,
        sampler_fed(
            "model", "90", make_node("ModelSamplingAuraFlow", model=["1", 0], shift=3.0)
        ),
    ),
    "sage-attention": (
        None,
        sampler_fed(
            "model",
            "90",
            make_node("PathchSageAttentionKJ", model=["1", 0], sage_attention="auto"),
        ),
    ),
    "ksampler-advanced": (None, {"5": advanced_sampler()}),
    "picture-saver": (None, {"7": SAVER}),
}


GATED = {
    "90": make_node(
        "PixlStashPictureLikenessGate", image=["6", 0], pixlstash_set=["91", 1]
    ),
    "91": make_node("PixlStashSetLoader", set_id=1),
    "7": make_node("SaveImage", images=["90", 1], filename_prefix="out"),
}


FIRST_PASS_SAVE = {
    "70": make_node("VAEDecode", samples=["5", 0], vae=["1", 2]),
    "71": make_node("SaveImage", images=["70", 0], filename_prefix="first"),
}


PATCH_CHAIN = {
    "90": make_node("TeaCache", model=["1", 0], rel_l1_thresh=0.4),
    "91": make_node("CompileModel", model=["90", 0]),
}


# name: (the clean graph's extra, its twin's extra)
CORE_V4_TWINS = {
    "seed-generator": (
        None,
        sampler_fed("seed", "90", make_node("SeedGenerator", seed=5)),
    ),
    "rgthree-seed": (
        None,
        sampler_fed("seed", "90", make_node("Seed (rgthree)", seed=5)),
    ),
    "model-patch": (
        None,
        sampler_fed(
            "model", "90", make_node("TeaCache", model=["1", 0], threshold=0.4)
        ),
    ),
    "model-patch-chain": (
        None,
        {**PATCH_CHAIN, **sampler_fed("model", "91", PATCH_CHAIN["91"])},
    ),
    "filing-wires": (
        None,
        {
            "90": make_node("PixlStashSetLoader", set_id=1),
            "91": make_node("PixlStashCharacterLoader", character_id=2),
            "7": make_node(
                "SaveImage",
                images=["6", 0],
                filename_prefix="out",
                pixlstash_project=["90", 0],
                pixlstash_set=["90", 1],
                pixlstash_character=["91", 1],
            ),
        },
    ),
    "likeness-gate": (None, GATED),
}


def split_loaders(model_loader: dict, vae=("61", 0)) -> dict:
    """The graph with its model, text encoder and VAE each from a loader."""
    return make_graph(
        extra={
            "1": model_loader,
            "60": make_node("CLIPLoader", clip_name="te.safetensors"),
            "61": make_node("VAELoader", vae_name="vae.safetensors"),
            "2": make_node("CLIPTextEncode", text="a cat", clip=["60", 0]),
            "3": make_node("CLIPTextEncode", text="blurry", clip=["60", 0]),
            "6": make_node("VAEDecode", samples=["5", 0], vae=list(vae)),
        }
    )


def second_pass(latent, *, model=("1", 0)) -> dict:
    """Nodes that sample *latent* again and save that, replacing the save."""
    return {
        "21": make_node(
            "KSamplerAdvanced",
            model=list(model),
            positive=["2", 0],
            negative=["3", 0],
            latent_image=list(latent),
            noise_seed=1,
            start_at_step=10,
        ),
        "6": make_node("VAEDecode", samples=["21", 0], vae=["1", 2]),
    }


def seedvr2_upscale(load: str = "S1", model: str = "S2") -> dict:
    """ComfyUI's own SeedVR2 upscale, as its template wires it."""
    return {
        load: make_node("LoadImage", image="in.png"),
        model: make_node("UNETLoader", unet_name="seedvr2_7b.safetensors"),
        "S3": make_node("VAELoader", vae_name="seedvr2_ema_vae.safetensors"),
        "S4": make_node("SeedVR2Preprocess", resized_images=[load, 0]),
        "S5": make_node("VAEEncodeTiled", pixels=["S4", 0], vae=["S3", 0]),
        "S6": make_node(
            "SeedVR2Conditioning", model=[model, 0], vae_conditioning=["S5", 0]
        ),
        "S7": make_node(
            "KSampler",
            model=[model, 0],
            positive=["S6", 0],
            negative=["S6", 1],
            latent_image=["S5", 0],
            seed=1,
            steps=1,
        ),
        "S8": make_node("VAEDecodeTiled", samples=["S7", 0], vae=["S3", 0]),
        "S9": make_node("SaveImage", images=["S8", 0], filename_prefix="up"),
    }
