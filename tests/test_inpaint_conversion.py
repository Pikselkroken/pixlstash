"""Convert to Inpainting workflow: the Crop & Stitch graph transform (#2446)."""

from __future__ import annotations

import copy
import json
import math
import re
from collections import Counter
from pathlib import Path

import pytest

from pixlstash.routes.workflow_operations import OPERATIONS
from pixlstash.services.character_sheet import (
    SheetConversionRefused,
    convert_to_sheet,
)
from pixlstash.services.comfyui_recipe_service import plan_lora_insertion
from pixlstash.services.edit_selection import Extension
from pixlstash.services.face_detailer_conversion import convert_to_face_detailer
from pixlstash.services.inpaint_conversion import (
    InpaintConversionRefused,
    convert_to_inpaint,
)
from pixlstash.services.operation_guide import (
    GUIDE_CONCEPT,
    GUIDE_TASKS,
    REFERENCE_FAMILIES,
    SAVE_STEP,
    SHEET_FAMILIES,
    operation_guide,
)
from pixlstash.services.outpaint_conversion import (
    EDIT_PROMPT,
    FILL_MODEL,
    QWEN_IMAGE_21,
    convert_to_outpaint,
    edit_outpaint_graph,
    fill_outpaint_graph,
)
from pixlstash.services.workflow_hash import reduce_api_graph
from pixlstash.services.workflow_identity import (
    reduced_workflow_type,
    reference_input_count,
)
from pixlstash.services.workflow_io import detect_workflow_io
from pixlstash.utils.known_base_models import family_of, identify

BUILT_IN = (
    Path(__file__).resolve().parent.parent
    / "pixlstash"
    / "data"
    / "comfyui-workflows"
    / "built-in"
)

# The built-ins load through PixlStash's digest loaders; an edit graph names
# its files. The same node to the sampler.
_SAME_LOADER = {"PixlStashCLIPLoader": "CLIPLoader", "PixlStashVAELoader": "VAELoader"}


def _built_in(name: str) -> dict:
    return json.loads((BUILT_IN / name).read_text())


def _edges(graph: dict) -> Counter:
    """Every edge as ``(source class, slot, target class, input)``, ids dropped."""

    def cls(node_id):
        name = graph[node_id]["class_type"]
        return _SAME_LOADER.get(name, name)

    return Counter(
        (cls(value[0]), value[1], cls(node_id), name)
        for node_id, node in graph.items()
        for name, value in node["inputs"].items()
        if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)
    )


def _of(graph: dict, class_type: str) -> list[str]:
    return [i for i, n in graph.items() if n["class_type"] == class_type]


def _one(graph: dict, class_type: str) -> str:
    [node_id] = _of(graph, class_type)
    return node_id


def test_the_klein_edit_graph_converts_to_the_klein_inpaint_built_in():
    """Golden: the edit graph becomes the inpaint built-in's structure.

    Three differences are the edit graph's own and stay, because nothing else
    in the graph changes: its negative goes through a second
    ``ReferenceLatent``, its scheduler is sized by ``GetImageSize`` (now of the
    crop) rather than a literal, and ``DifferentialDiffusion`` sits on the
    model, which the built-in omits.
    """
    converted = _edges(convert_to_inpaint(_built_in("FLUX.2 Klein 9B Edit.json")))
    expected = _edges(_built_in("FLUX.2 Klein 9B Inpaint.json"))
    expected -= Counter(
        {
            ("UNETLoader", 0, "CFGGuider", "model"): 1,
            ("ConditioningZeroOut", 0, "CFGGuider", "negative"): 1,
        }
    )
    expected += Counter(
        {
            ("UNETLoader", 0, "DifferentialDiffusion", "model"): 1,
            ("DifferentialDiffusion", 0, "CFGGuider", "model"): 1,
            ("ConditioningZeroOut", 0, "ReferenceLatent", "conditioning"): 1,
            ("VAEEncode", 0, "ReferenceLatent", "latent"): 1,
            ("ReferenceLatent", 0, "CFGGuider", "negative"): 1,
            ("InpaintCropImproved", 1, "GetImageSize", "image"): 1,
            ("GetImageSize", 0, "Flux2Scheduler", "width"): 1,
            ("GetImageSize", 1, "Flux2Scheduler", "height"): 1,
        }
    )
    assert converted == expected


def test_the_klein_crop_node_takes_the_built_ins_settings():
    converted = convert_to_inpaint(_built_in("FLUX.2 Klein 9B Edit.json"))
    reference = _built_in("FLUX.2 Klein 9B Inpaint.json")
    crop = converted[_one(converted, "InpaintCropImproved")]["inputs"]
    want = reference[_one(reference, "InpaintCropImproved")]["inputs"]
    assert {k: v for k, v in crop.items() if k not in ("image", "mask")} == {
        k: v for k, v in want.items() if k not in ("image", "mask")
    }
    # The empty latent is gone and the edit graph's own encode is reused.
    assert not _of(converted, "EmptyFlux2LatentImage")
    assert len(_of(converted, "VAEEncode")) == 1
    assert converted["9"]["inputs"]["filename_prefix"] == "Inpaint-Flux2-Klein"


def _moss_edit() -> dict:
    """MOSS-Image edit with an edit LoRA and skip-layer guidance."""
    return {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": "moss.safetensors", "weight_dtype": "default"},
        },
        "2": {
            "class_type": "PixlStashAdapterLoader",
            "inputs": {"model": ["1", 0], "lora_sha256": "0" * 64, "strength": 1.0},
        },
        "3": {
            "class_type": "SkipLayerGuidanceDiTSimple",
            "inputs": {"model": ["2", 0], "double_layers": "7", "scale": 3.0},
        },
        "4": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": "te.safetensors", "type": "moss"},
        },
        "5": {"class_type": "VAELoader", "inputs": {"vae_name": "vae.safetensors"}},
        "6": {"class_type": "LoadImage", "inputs": {"image": "subject.png"}},
        "7": {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {
                "image": ["6", 0],
                "upscale_method": "lanczos",
                "megapixels": 1.0,
                "resolution_steps": 16,
            },
        },
        "8": {
            "class_type": "TextEncodeMOSSImageEdit",
            "inputs": {
                "clip": ["4", 0],
                "vae": ["5", 0],
                "prompt": "make the jacket red",
                "images.image_0": ["7", 0],
            },
        },
        "9": {
            "class_type": "TextEncodeMOSSImageEdit",
            "inputs": {
                "clip": ["4", 0],
                "vae": ["5", 0],
                "prompt": "",
                "images.image_0": ["7", 0],
            },
        },
        "10": {"class_type": "GetImageSize", "inputs": {"image": ["7", 0]}},
        "11": {
            "class_type": "EmptyFlux2LatentImage",
            "inputs": {"width": ["10", 0], "height": ["10", 1], "batch_size": 1},
        },
        "12": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["3", 0],
                "positive": ["8", 0],
                "negative": ["9", 0],
                "latent_image": ["11", 0],
                "seed": 7,
                "steps": 20,
                "cfg": 4.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 0.9,
            },
        },
        "13": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["12", 0], "vae": ["5", 0]},
        },
        "14": {
            "class_type": "SaveImage",
            "inputs": {"images": ["13", 0], "filename_prefix": "MOSS"},
        },
    }


def test_a_moss_edit_graph_reads_the_crop_and_starts_from_its_latent():
    converted = convert_to_inpaint(_moss_edit())
    crop = _one(converted, "InpaintCropImproved")
    assert converted[crop]["inputs"]["image"] == ["6", 0]
    assert converted[crop]["inputs"]["mask"] == ["6", 1]
    # √1 MP x 1024 on a 16 grid.
    assert converted[crop]["inputs"]["output_target_width"] == 1024
    assert converted[crop]["inputs"]["output_target_height"] == 1024
    for encoder in ("8", "9"):
        assert converted[encoder]["inputs"]["images.image_0"] == [crop, 1]
    for gone in ("7", "10", "11"):
        assert gone not in converted, f"{gone} should have been removed"

    sampler = converted["12"]["inputs"]
    masked = converted[sampler["latent_image"][0]]
    assert masked["class_type"] == "SetLatentNoiseMask"
    assert masked["inputs"]["mask"] == [crop, 2]
    encode = converted[masked["inputs"]["samples"][0]]
    assert encode == {
        "class_type": "VAEEncode",
        "inputs": {"pixels": [crop, 1], "vae": ["5", 0]},
        "_meta": {"title": "VAE Encode"},
    }
    assert sampler["denoise"] == 1.0

    differential = converted[sampler["model"][0]]
    assert differential["class_type"] == "DifferentialDiffusion"
    assert differential["inputs"]["model"] == ["3", 0]

    save = converted["14"]["inputs"]
    stitch = converted[save["images"][0]]
    assert stitch["class_type"] == "InpaintStitchImproved"
    assert stitch["inputs"] == {"stitcher": [crop, 0], "inpainted_image": ["13", 0]}
    assert save["filename_prefix"] == "Inpaint-MOSS"
    # Nothing else changed: prompts, seed, the LoRA and the guidance patch.
    assert converted["8"]["inputs"]["prompt"] == "make the jacket red"
    assert sampler["seed"] == 7
    assert converted["2"] == _moss_edit()["2"]
    assert converted["3"] == _moss_edit()["3"]
    # New ids go above the largest numeric one.
    assert min(int(i) for i in set(converted) - set(_moss_edit())) == 15


def _sdxl_img2img() -> dict:
    return {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "sdxl.safetensors"},
        },
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["1", 1], "text": "a"},
        },
        "3": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["1", 1], "text": ""}},
        "4": {"class_type": "LoadImage", "inputs": {"image": "subject.png"}},
        "5": {
            "class_type": "VAEEncode",
            "inputs": {"pixels": ["4", 0], "vae": ["1", 2]},
        },
        "6": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "positive": ["2", 0],
                "negative": ["3", 0],
                "latent_image": ["5", 0],
                "seed": 1,
                "steps": 25,
                "cfg": 6.0,
                "sampler_name": "dpmpp_2m",
                "scheduler": "karras",
                "denoise": 0.6,
            },
        },
        "7": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["6", 0], "vae": ["1", 2]},
        },
        "8": {
            "class_type": "SaveImage",
            "inputs": {"images": ["7", 0], "filename_prefix": "Inpaint-sdxl"},
        },
    }


def test_an_sdxl_img2img_graph_keeps_its_denoise_and_only_masks_the_latent():
    converted = convert_to_inpaint(_sdxl_img2img())
    crop = _one(converted, "InpaintCropImproved")
    sampler = converted["6"]["inputs"]
    assert sampler["denoise"] == 0.6
    masked = converted[sampler["latent_image"][0]]
    assert masked["class_type"] == "SetLatentNoiseMask"
    assert masked["inputs"]["samples"] == ["5", 0]
    assert converted["5"]["inputs"]["pixels"] == [crop, 1]
    assert len(_of(converted, "VAEEncode")) == 1
    # No resolution in the graph: the default target.
    assert converted[crop]["inputs"]["output_target_width"] == 1024
    # Already prefixed: not prefixed twice.
    assert converted["8"]["inputs"]["filename_prefix"] == "Inpaint-sdxl"
    added = Counter(
        n["class_type"] for i, n in converted.items() if i not in _sdxl_img2img()
    )
    assert added == Counter(
        [
            "InpaintCropImproved",
            "SetLatentNoiseMask",
            "DifferentialDiffusion",
            "InpaintStitchImproved",
        ]
    )


def test_an_empty_latents_own_size_sets_the_target_when_nothing_scales():
    graph = _moss_edit()
    graph["8"]["inputs"]["images.image_0"] = ["6", 0]
    graph["9"]["inputs"]["images.image_0"] = ["6", 0]
    del graph["7"], graph["10"]
    graph["11"]["inputs"].update(width=832, height=1216)
    converted = convert_to_inpaint(graph)
    crop = converted[_one(converted, "InpaintCropImproved")]["inputs"]
    assert (crop["output_target_width"], crop["output_target_height"]) == (832, 1216)


def test_an_image_scales_own_size_sets_the_target():
    graph = _sdxl_img2img()
    graph["9"] = {
        "class_type": "ImageScale",
        "inputs": {
            "image": ["4", 0],
            "upscale_method": "lanczos",
            "width": 512,
            "height": 768,
            "crop": "disabled",
        },
    }
    graph["5"]["inputs"]["pixels"] = ["9", 0]
    converted = convert_to_inpaint(graph)
    crop = _one(converted, "InpaintCropImproved")
    assert "9" not in converted
    assert converted["5"]["inputs"]["pixels"] == [crop, 1]
    inputs = converted[crop]["inputs"]
    assert (inputs["output_target_width"], inputs["output_target_height"]) == (512, 768)


@pytest.mark.parametrize(
    ("resize", "target"),
    [
        ({"class_type": "FluxKontextImageScale", "inputs": {"image": ["4", 0]}}, 1024),
        (
            {
                "class_type": "ResizeImageMaskNode",
                "inputs": {
                    "input": ["4", 0],
                    "resize_type": "scale total pixels",
                    "resize_type.megapixels": 2.25,
                    "scale_method": "lanczos",
                },
            },
            1536,
        ),
        (
            {
                "class_type": "ResizeImageMaskNode",
                "inputs": {
                    "input": ["4", 0],
                    "resize_type": "scale dimensions",
                    "resize_type.width": 768,
                    "resize_type.height": 768,
                    "resize_type.crop": "center",
                    "scale_method": "lanczos",
                },
            },
            768,
        ),
    ],
)
def test_the_resize_nodes_of_comfyuis_edit_workflows_are_resizes(resize, target):
    """Its Qwen Image Edit and FireRed templates encode the picture after one."""
    graph = _sdxl_img2img()
    graph["9"] = resize
    graph["5"]["inputs"]["pixels"] = ["9", 0]
    converted = convert_to_inpaint(graph)
    crop = _one(converted, "InpaintCropImproved")
    assert "9" not in converted
    assert converted["5"]["inputs"]["pixels"] == [crop, 1]
    inputs = converted[crop]["inputs"]
    assert (inputs["output_target_width"], inputs["output_target_height"]) == (
        target,
        target,
    )


def test_the_last_resize_in_a_chain_sets_the_target():
    """Ids chosen so the intermediate resize sorts first as a string."""
    graph = _sdxl_img2img()
    graph["10"] = {
        "class_type": "ImageScale",
        "inputs": {"image": ["4", 0], "width": 512, "height": 768},
    }
    graph["9"] = {
        "class_type": "ImageScale",
        "inputs": {"image": ["10", 0], "width": 2048, "height": 2048},
    }
    graph["5"]["inputs"]["pixels"] = ["9", 0]
    converted = convert_to_inpaint(graph)
    crop = _one(converted, "InpaintCropImproved")
    assert "9" not in converted and "10" not in converted
    inputs = converted[crop]["inputs"]
    assert (inputs["output_target_width"], inputs["output_target_height"]) == (
        2048,
        2048,
    )


def test_the_input_is_untouched_and_the_output_is_the_same_every_time():
    graph = _built_in("FLUX.2 Klein 9B Edit.json")
    before = copy.deepcopy(graph)
    first = convert_to_inpaint(graph)
    assert graph == before
    assert json.dumps(convert_to_inpaint(graph)) == json.dumps(first)


def test_keys_that_are_not_nodes_are_carried_over():
    graph = {**_sdxl_img2img(), "pixlstash_bindings": [{"node": "4"}]}
    assert convert_to_inpaint(graph)["pixlstash_bindings"] == [{"node": "4"}]


def _no_picture() -> dict:
    graph = _sdxl_img2img()
    del graph["4"], graph["5"]
    graph["9"] = {
        "class_type": "EmptyLatentImage",
        "inputs": {"width": 1024, "height": 1024, "batch_size": 1},
    }
    graph["6"]["inputs"]["latent_image"] = ["9", 0]
    return graph


def _two_pictures() -> dict:
    graph = _sdxl_img2img()
    graph["9"] = {"class_type": "LoadImage", "inputs": {"image": "reference.png"}}
    graph["6"]["inputs"]["reference"] = ["9", 0]
    return graph


def _two_passes() -> dict:
    graph = _sdxl_img2img()
    graph["9"] = copy.deepcopy(graph["6"])
    graph["9"]["inputs"]["latent_image"] = ["6", 0]
    graph["7"]["inputs"]["samples"] = ["9", 0]
    return graph


def _encodes_something_else() -> dict:
    graph = _sdxl_img2img()
    graph["9"] = {
        "class_type": "EmptyImage",
        "inputs": {"width": 512, "height": 512, "batch_size": 1, "color": 0},
    }
    graph["5"]["inputs"]["pixels"] = ["9", 0]
    graph["10"] = {"class_type": "PreviewImage", "inputs": {"images": ["4", 0]}}
    return graph


def _mask_loader() -> dict:
    graph = _sdxl_img2img()
    graph["4"]["class_type"] = "LoadImageMask"
    return graph


def _already_inpaint() -> dict:
    return _built_in("FLUX.2 Klein 9B Inpaint.json")


def _outpaint() -> dict:
    graph = _sdxl_img2img()
    graph["9"] = {
        "class_type": "ImagePadForOutpaint",
        "inputs": {"image": ["4", 0], "left": 64, "top": 0, "right": 0, "bottom": 0},
    }
    graph["5"]["inputs"]["pixels"] = ["9", 0]
    return graph


def _also_outpaints() -> dict:
    """It converts, and a pad beside its picture keeps it an outpaint one."""
    graph = _sdxl_img2img()
    graph["9"] = {"class_type": "ImagePadForOutpaint", "inputs": {"image": ["4", 0]}}
    return graph


def _video() -> dict:
    graph = _sdxl_img2img()
    graph["8"]["class_type"] = "SaveAnimatedWEBP"
    return graph


def _also_a_video() -> dict:
    """It converts, and the animation beside its picture keeps it a video."""
    graph = _sdxl_img2img()
    graph["9"] = {
        "class_type": "SaveAnimatedWEBP",
        "inputs": copy.deepcopy(graph["8"]["inputs"]),
    }
    return graph


def _masked_elsewhere() -> dict:
    """Something else pastes through the picture's own mask, at its own size."""
    graph = _sdxl_img2img()
    loader = _one(graph, "LoadImage")
    graph["9"] = {
        "class_type": "ImageCompositeMasked",
        "inputs": {
            "destination": [loader, 0],
            "source": copy.deepcopy(graph["8"]["inputs"]["images"]),
            "mask": [loader, 1],
        },
    }
    graph["8"]["inputs"]["images"] = ["9", 0]
    return graph


def _upscale() -> dict:
    return {
        "1": {
            "class_type": "UpscaleModelLoader",
            "inputs": {"model_name": "RealESRGAN_x2.pth"},
        },
        "2": {
            "class_type": "ImageUpscaleWithModel",
            "inputs": {"upscale_model": ["1", 0], "image": ["3", 0]},
        },
        "3": {"class_type": "LoadImage", "inputs": {"image": "example.png"}},
        "4": {"class_type": "SaveImage", "inputs": {"images": ["2", 0]}},
    }


def _no_save() -> dict:
    graph = _sdxl_img2img()
    graph["8"]["class_type"] = "ImageInvert"
    return graph


@pytest.mark.parametrize(
    "graph, says",
    [
        (_no_picture, "has no picture input"),
        (_two_pictures, "loads 2 pictures"),
        (_two_passes, "2 passes"),
        (_outpaint, "something other than the loaded picture"),
        (_also_outpaints, "still outpaint"),
        (_video, "still be a video workflow"),
        (_upscale, "no sampler PixlStash can convert"),
        (_masked_elsewhere, "ImageCompositeMasked already reads"),
        (_also_a_video, "still be a video workflow"),
        (_no_save, "not decoded into a saved picture"),
        (_encodes_something_else, "something other than the loaded picture"),
        (_mask_loader, "LoadImageMask"),
    ],
    ids=lambda v: getattr(v, "__name__", v),
)
def test_each_shape_it_cannot_convert_is_refused_with_a_reason(graph, says):
    source = graph()
    before = copy.deepcopy(source)
    with pytest.raises(InpaintConversionRefused) as refused:
        convert_to_inpaint(source)
    assert says in refused.value.reason
    assert source == before


# --- Convert to Outpainting: the FLUX.1 Fill graph (#2812) ------------------


def test_outpainting_builds_the_fill_graph_for_any_other_family():
    """The smoke test's chain. Wrong if the source's model survives (#2551
    rewrote the edit model's own graph, which re-frames instead of
    extending), or if the original is not pasted back over the decode."""
    source = _moss_edit()
    before = copy.deepcopy(source)
    out = convert_to_outpaint(source)
    assert source == before
    assert out[_one(out, "UNETLoader")]["inputs"]["unet_name"] == FILL_MODEL
    pad = _one(out, "ImagePadForOutpaint")
    loader = _one(out, "LoadImage")
    assert out[pad]["inputs"]["image"] == [loader, 0]
    # The canvas is scaled for the model; the result back to the canvas.
    scale = _one(out, "ImageScaleToTotalPixels")
    assert out[scale]["inputs"]["image"] == [pad, 0]
    cond = out[_one(out, "InpaintModelConditioning")]["inputs"]
    assert (cond["pixels"], cond["mask"], cond["noise_mask"]) == (
        [scale, 0],
        [pad, 1],
        True,
    )
    composite = out[_one(out, "ImageCompositeMasked")]["inputs"]
    back = _one(out, "ImageScale")
    assert (composite["destination"], composite["source"], composite["mask"]) == (
        [pad, 0],
        [back, 0],
        [pad, 1],
    )
    assert out[back]["inputs"]["image"] == [_one(out, "VAEDecode"), 0]
    save = out[_one(out, "SaveImage")]["inputs"]
    assert save["images"] == [_one(out, "ImageCompositeMasked"), 0]
    sampler = out[_one(out, "KSampler")]["inputs"]
    assert sampler["model"] == [_one(out, "DifferentialDiffusion"), 0]
    assert (sampler["cfg"], sampler["denoise"]) == (1.0, 1.0)


def test_outpainting_carries_the_source_prompt_into_the_one_it_reads():
    """The copy's only tie to its source. Wrong if PixlStash's prompt
    detection cannot find it, since a run's prompt is written there."""
    source = _sdxl_img2img()
    [encoder] = detect_workflow_io(source).positive_prompt_nodes
    source[encoder]["inputs"]["text"] = "a lighthouse at dusk"
    out = convert_to_outpaint(source)
    [found] = detect_workflow_io(out).positive_prompt_nodes
    assert out[found]["inputs"]["text"] == "a lighthouse at dusk"
    assert fill_outpaint_graph()[found]["inputs"]["text"] == ""


@pytest.mark.parametrize(
    "source, built_in",
    [
        ("FLUX.2 Klein 9B Edit.json", "FLUX.2 Klein 9B Inpaint.json"),
        (
            "Qwen-Image 2.1 Sheet from Reference.json",
            "Qwen-Image 2.1 Inpaint.json",
        ),
    ],
    ids=["klein", "qwen_image_21"],
)
def test_a_klein_or_qwen_21_source_outpaints_on_its_own_edit_model(source, built_in):
    """#2812's probes: white pad, the whole canvas as the only reference and
    sampled at its own size, the original pasted back. Wrong if the Fill model
    loads (the owner has this family's files), if the sampler starts from a
    latent of another size than the reference (#2551 re-framed), or if the
    decode is saved without the paste-back (the edit redraws everything)."""
    out = convert_to_outpaint(_built_in(source))
    model_files = {
        n["class_type"]: n["inputs"]
        for n in _built_in(built_in).values()
        if n["class_type"]
        in ("UNETLoader", "PixlStashCLIPLoader", "PixlStashVAELoader")
    }
    assert {cls: out[_one(out, cls)]["inputs"] for cls in model_files} == model_files
    pad = _one(out, "ImagePadForOutpaint")
    assert out[pad]["inputs"]["image"] == [_one(out, "LoadImage"), 0]
    new_area = _one(out, "ThresholdMask")
    assert out[new_area]["inputs"]["mask"] == [pad, 1]
    white, kept = sorted(
        _of(out, "ImageCompositeMasked"),
        key=lambda i: out[i]["inputs"]["source"] == [_one(out, "ImageScale"), 0],
    )
    assert out[white]["inputs"]["destination"] == [pad, 0]
    assert out[white]["inputs"]["source"] == [_one(out, "MaskToImage"), 0]
    canvas = _one(out, "ImageScaleToTotalPixels")
    assert out[canvas]["inputs"]["image"] == [white, 0]
    if "Klein" in source:
        encode = _one(out, "VAEEncode")
        assert out[encode]["inputs"]["pixels"] == [canvas, 0]
        assert out[_one(out, "ReferenceLatent")]["inputs"]["latent"] == [encode, 0]
        sampler = out[_one(out, "SamplerCustomAdvanced")]["inputs"]
        assert sampler["latent_image"] == [encode, 0]
        decoded = _one(out, "VAEDecode")
    else:
        encode = _one(out, "TextEncodeQwenImage21")
        assert out[encode]["inputs"]["images.image_1"] == [canvas, 0]
        assert out[encode]["inputs"]["resolution"] == 0
        assert out[_one(out, "KSampler")]["inputs"]["latent_image"] == [encode, 2]
        decoded = _one(out, "SplitImageWithAlpha")
    assert "SetLatentNoiseMask" not in {n["class_type"] for n in out.values()}
    assert out[_one(out, "ImageScale")]["inputs"]["image"] == [decoded, 0]
    assert out[kept]["inputs"]["destination"] == [pad, 0]
    assert out[kept]["inputs"]["mask"] == [pad, 1]
    assert out[_one(out, "SaveImage")]["inputs"]["images"] == [kept, 0]
    # A run's prompt and the Extend tool find it as an outpaint workflow.
    [found] = detect_workflow_io(out).positive_prompt_nodes
    assert EDIT_PROMPT in out[found]["inputs"].values()
    assert reduced_workflow_type(reduce_api_graph(out)) == "outpaint"


@pytest.mark.parametrize(
    "name, build",
    [
        ("FLUX.1 Fill Outpaint.json", fill_outpaint_graph),
        ("Qwen-Image 2.1 Outpaint.json", lambda: edit_outpaint_graph(QWEN_IMAGE_21)),
    ],
    ids=["fill", "qwen_image_21"],
)
def test_the_outpaint_built_ins_are_the_graphs_conversion_builds(name, build):
    """The shipped Outpaint workflows are the converter's graphs, so a fix to
    one reaches both. Wrong if a built-in drifts from its generator."""
    assert _built_in(name) == build()


@pytest.mark.parametrize("clip_type", ["flux", "sd3", None])
def test_a_text_encoder_of_another_type_keeps_the_fill_graph(clip_type):
    """Only a ``flux2`` text encoder makes a graph Klein. Wrong if FLUX.1
    (``flux``) or an untyped loader reaches the Klein outpainter."""
    source = _built_in("FLUX.2 Klein 9B Edit.json")
    for node in source.values():
        if "CLIPLoader" in node["class_type"]:
            node["inputs"].pop("type")
            if clip_type:
                node["inputs"]["type"] = clip_type
    out = convert_to_outpaint(source)
    assert out[_one(out, "UNETLoader")]["inputs"]["unet_name"] == FILL_MODEL


@pytest.mark.parametrize(
    "graph",
    [
        _already_inpaint,
        lambda: fill_outpaint_graph("a pier"),
        _video,
        _upscale,
    ],
    ids=["inpaint", "outpaint", "video", "upscale"],
)
def test_no_kind_of_workflow_is_refused_for_outpainting(graph):
    """The copy is a new graph, so what the source is does not matter. Wrong
    if a kind is refused before it is tried, or the copy does not outpaint."""
    out = convert_to_outpaint(graph())
    assert reduced_workflow_type(reduce_api_graph(out)) == "outpaint"


def test_a_workflow_that_inpaints_already_is_copied_as_it_is():
    """Wrong if it is refused for what it is, or changed a second time: a face
    detailer's nodes read as inpaint, and its copy is an Inpaint workflow."""
    source = _already_inpaint()
    out = convert_to_inpaint(source)
    assert out == source
    assert out is not source


# --- Convert to a face detailer (services/face_detailer_conversion.py) ------


def _impact() -> dict:
    """Text to image, then the Impact Pack's FaceDetailer, an upscale, a save."""
    return {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "sdxl.safetensors"},
        },
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["1", 1], "text": "a face"},
        },
        "3": {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["1", 1], "text": "blurry"},
        },
        "4": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": 832, "height": 1216, "batch_size": 1},
        },
        "5": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "positive": ["2", 0],
                "negative": ["3", 0],
                "latent_image": ["4", 0],
                "seed": 1,
                "steps": 30,
                "cfg": 7.0,
                "sampler_name": "euler",
                "scheduler": "normal",
                "denoise": 1.0,
            },
        },
        "6": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["5", 0], "vae": ["1", 2]},
        },
        "7": {
            "class_type": "UltralyticsDetectorProvider",
            "inputs": {"model_name": "bbox/face_yolov8m.pt"},
        },
        "8": {
            "class_type": "FaceDetailer",
            "inputs": {
                "image": ["6", 0],
                "model": ["1", 0],
                "clip": ["1", 1],
                "vae": ["1", 2],
                "positive": ["2", 0],
                "negative": ["3", 0],
                "bbox_detector": ["7", 0],
                "guide_size": 384,
                "guide_size_for": True,
                "max_size": 1024,
                "seed": 5,
                "steps": 22,
                "cfg": 6.5,
                "sampler_name": "dpmpp_2m",
                "scheduler": "karras",
                "denoise": 0.45,
                "bbox_crop_factor": 2.0,
                "wildcard": "",
                "cycle": 1,
            },
        },
        "9": {
            "class_type": "ImageScaleBy",
            "inputs": {
                "image": ["8", 0],
                "upscale_method": "lanczos",
                "scale_by": 2.0,
            },
        },
        "10": {
            "class_type": "SaveImage",
            "inputs": {"images": ["9", 0], "filename_prefix": "mine"},
        },
    }


def _only_nodes(graph: dict) -> dict:
    return {i: n for i, n in graph.items() if i.isdigit()}


def _wired(graph: dict) -> dict:
    """The nodes of a face detailer graph, by the part each plays."""
    graph = _only_nodes(graph)
    save = graph[_one(graph, "SaveImage")]["inputs"]
    stitch = graph[save["images"][0]]
    decode = graph[stitch["inputs"]["inpainted_image"][0]]
    sampler = graph[decode["inputs"]["samples"][0]]
    crop_id = stitch["inputs"]["stitcher"][0]
    return {
        "stitch": stitch,
        "decode": decode,
        "sampler": sampler["inputs"],
        "crop_id": crop_id,
        "crop": graph[crop_id]["inputs"],
    }


def test_a_face_detailer_node_becomes_a_graph_that_redraws_the_sent_face():
    """What drew the face stays; the detector, the first pass and the upscale
    go, and the picture comes out at the size it went in."""
    source = _impact()
    before = copy.deepcopy(source)
    out = convert_to_face_detailer(source)
    assert source == before
    assert out["pixlstash_workflow_type"] == "detailer"
    nodes = _only_nodes(out)
    assert Counter(n["class_type"] for n in nodes.values()) == Counter(
        [
            "CheckpointLoaderSimple",
            "CLIPTextEncode",
            "CLIPTextEncode",
            "LoadImage",
            "InpaintCropImproved",
            "DifferentialDiffusion",
            "VAEEncode",
            "SetLatentNoiseMask",
            "KSampler",
            "VAEDecode",
            "InpaintStitchImproved",
            "SaveImage",
        ]
    )
    part = _wired(nodes)
    loader, crop = _one(nodes, "LoadImage"), part["crop_id"]
    assert (part["crop"]["image"], part["crop"]["mask"]) == ([loader, 0], [loader, 1])
    # 384 px for the face at twice its size, under the cap of 1024.
    assert part["crop"]["context_from_mask_extend_factor"] == 2.0
    assert part["crop"]["output_target_width"] == 768
    assert part["crop"]["output_target_height"] == 768

    sampler = part["sampler"]
    assert {k: v for k, v in sampler.items() if not isinstance(v, list)} == {
        "seed": 5,
        "steps": 22,
        "cfg": 6.5,
        "sampler_name": "dpmpp_2m",
        "scheduler": "karras",
        "denoise": 0.45,
    }
    assert (sampler["positive"], sampler["negative"]) == (["2", 0], ["3", 0])
    assert nodes[sampler["model"][0]]["inputs"] == {"model": ["1", 0]}
    masked = nodes[sampler["latent_image"][0]]["inputs"]
    assert masked["mask"] == [crop, 2]
    assert nodes[masked["samples"][0]]["inputs"] == {
        "pixels": [crop, 1],
        "vae": ["1", 2],
    }
    assert part["decode"]["inputs"]["vae"] == ["1", 2]
    assert _undone("face_detailer", nodes) == []


def test_the_crop_keeps_the_size_the_detailer_draws_at():
    """`guide_size` is the face's or the whole crop's, capped by `max_size`."""

    def side(**values):
        graph = _impact()
        graph["8"]["inputs"].update(values)
        return _wired(convert_to_face_detailer(graph))["crop"]["output_target_width"]

    assert side(guide_size=512, bbox_crop_factor=3.0) == 1024
    assert side(guide_size=512, bbox_crop_factor=3.0, max_size=1280) == 1280
    assert side(guide_size=640, guide_size_for=False) == 640
    assert side(guide_size=["99", 0]) == 1024
    # A file may hold a number no node takes.
    assert side(guide_size=math.inf, bbox_crop_factor=math.inf) == 1024
    assert side(guide_size=1e9, max_size=1e9) == 16384


def _piped() -> dict:
    """The same detailer fed by pipes, as the (pipe) nodes and their Edit and
    From nodes wire it."""
    graph = _impact()
    detailer = graph["8"]
    detailer["class_type"] = "FaceDetailerPipe"
    for name in ("model", "clip", "vae", "positive", "negative", "bbox_detector"):
        del detailer["inputs"][name]
    del detailer["inputs"]["wildcard"]
    detailer["inputs"]["detailer_pipe"] = ["24", 0]
    graph["20"] = {
        "class_type": "ToBasicPipe",
        "inputs": {
            "model": ["1", 0],
            "clip": ["1", 1],
            "vae": ["1", 2],
            "positive": ["2", 0],
            "negative": ["3", 0],
        },
    }
    graph["21"] = {
        "class_type": "FromBasicPipe_v2",
        "inputs": {"basic_pipe": ["20", 0]},
    }
    graph["22"] = {
        "class_type": "FreeU_V2",
        "inputs": {"model": ["21", 1], "b1": 1.3, "b2": 1.4, "s1": 0.9, "s2": 0.2},
    }
    graph["23"] = {
        "class_type": "BasicPipeToDetailerPipe",
        "inputs": {
            "basic_pipe": ["20", 0],
            "bbox_detector": ["7", 0],
            "wildcard": "a smiling face",
        },
    }
    graph["24"] = {
        "class_type": "EditDetailerPipe",
        "inputs": {"detailer_pipe": ["23", 0], "wildcard": "", "model": ["22", 0]},
    }
    return graph


def test_the_packs_pipes_are_read_through_and_left_behind():
    """A pipe left in the graph hands out a second model, and Detail face then
    cannot tell which one the person's LoRA is for."""
    out = convert_to_face_detailer(_piped())
    classes = {n["class_type"] for n in _only_nodes(out).values()}
    assert not [cls for cls in classes if "Pipe" in cls]
    sampler = _wired(out)["sampler"]
    patched = out[out[sampler["model"][0]]["inputs"]["model"][0]]
    assert patched["class_type"] == "FreeU_V2"
    assert patched["inputs"]["model"] == ["1", 0]
    assert sampler["negative"] == ["3", 0]
    # The wildcard text is the face's own prompt, past the blank Edit pipe's.
    assert out[sampler["positive"][0]]["inputs"] == {
        "text": "a smiling face",
        "clip": ["1", 1],
    }


def _segs() -> dict:
    """The Detailer (SEGS) node, which takes its faces from a detector node."""
    graph = _impact()
    detailer = graph["8"]
    detailer["class_type"] = "DetailerForEach"
    for name in ("bbox_detector", "bbox_crop_factor"):
        del detailer["inputs"][name]
    detailer["inputs"]["segs"] = ["20", 0]
    graph["20"] = {
        "class_type": "BboxDetectorSEGS",
        "inputs": {"bbox_detector": ["7", 0], "image": ["6", 0], "crop_factor": 2.5},
    }
    return graph


@pytest.mark.parametrize("cls", ["DetailerForEach", "SEGSDetailer"])
def test_a_segs_detailer_takes_its_crop_from_the_detector_node(cls):
    graph = _segs()
    graph["8"]["class_type"] = cls
    part = _wired(convert_to_face_detailer(graph))
    assert part["crop"]["context_from_mask_extend_factor"] == 2.5
    assert part["sampler"]["denoise"] == 0.45


def test_of_a_face_and_a_hand_detailer_the_face_one_is_kept():
    """The hand one is last, and reads the face one's picture."""
    graph = _impact()
    graph["20"] = {
        "class_type": "UltralyticsDetectorProvider",
        "inputs": {"model_name": "bbox/hand_yolov8s.pt"},
    }
    graph["21"] = copy.deepcopy(graph["8"])
    graph["21"]["inputs"].update(
        image=["8", 0], bbox_detector=["20", 0], denoise=0.3, steps=9
    )
    graph["9"]["inputs"]["image"] = ["21", 0]
    assert _wired(convert_to_face_detailer(graph))["sampler"]["denoise"] == 0.45


def test_an_inpaint_model_is_given_its_picture_and_mask():
    graph = _impact()
    graph["8"]["inputs"]["inpaint_model"] = True
    out = convert_to_face_detailer(graph)
    part = _wired(out)
    sampler = part["sampler"]
    node_id = _one(_only_nodes(out), "InpaintModelConditioning")
    assert [sampler[k] for k in ("positive", "negative", "latent_image")] == [
        [node_id, 0],
        [node_id, 1],
        [node_id, 2],
    ]
    assert out[node_id]["inputs"]["mask"] == [part["crop_id"], 2]


@pytest.mark.parametrize(
    ("resize", "takes"),
    [
        ("ImageScaleToTotalPixels", "image"),
        ("FluxKontextImageScale", "image"),
        ("ResizeImageMaskNode", "input"),
    ],
)
def test_a_reference_to_the_detailed_picture_reads_the_crop(resize, takes):
    """An edit model's reference, through the resize it had."""
    graph = _impact()
    graph["20"] = {"class_type": "LoadImage", "inputs": {"image": "me.png"}}
    graph["21"] = {"class_type": resize, "inputs": {takes: ["20", 0]}}
    graph["22"] = {
        "class_type": "TextEncodeQwenImageEdit",
        "inputs": {"clip": ["1", 1], "image": ["20", 0], "prompt": "the same face"},
    }
    graph["8"]["inputs"].update(image=["21", 0], positive=["22", 0])
    out = convert_to_face_detailer(graph)
    assert out["22"]["inputs"]["image"] == [_wired(out)["crop_id"], 1]
    assert "20" not in out


def test_a_workflow_that_finds_no_face_itself_is_converted_to_inpaint_first():
    out = convert_to_face_detailer(_sdxl_img2img())
    assert out == {
        **convert_to_inpaint(_sdxl_img2img()),
        "pixlstash_workflow_type": "detailer",
    }


def _impact_with(**inputs):
    graph = _impact()
    graph["8"]["inputs"].update(inputs)
    return graph


def _two_face_passes() -> dict:
    graph = _impact()
    graph["20"] = copy.deepcopy(graph["8"])
    graph["20"]["inputs"]["image"] = ["8", 0]
    return graph


def _reads_another_picture() -> dict:
    graph = _impact_with(model=["21", 0])
    graph["20"] = {"class_type": "LoadImage", "inputs": {"image": "someone.png"}}
    graph["21"] = {
        "class_type": "IPAdapter",
        "inputs": {"model": ["1", 0], "image": ["20", 0]},
    }
    return graph


def _reads_the_first_pass() -> dict:
    """A ControlNet hint off a decode of its own, not off the detailer's picture."""
    graph = _impact_with(positive=["22", 0])
    graph["20"] = copy.deepcopy(graph["6"])
    graph["21"] = {"class_type": "Canny", "inputs": {"image": ["20", 0]}}
    graph["22"] = {
        "class_type": "ControlNetApply",
        "inputs": {"conditioning": ["2", 0], "image": ["21", 0]},
    }
    return graph


def _masked_by_a_detector() -> dict:
    """It inpaints, but what a detector finds and not the box a run sends."""
    graph = _sdxl_img2img()
    graph["20"] = {
        "class_type": "BboxDetectorCombined_v2",
        "inputs": {"image": ["4", 0]},
    }
    graph["21"] = {
        "class_type": "SetLatentNoiseMask",
        "inputs": {"samples": ["5", 0], "mask": ["20", 0]},
    }
    graph["6"]["inputs"]["latent_image"] = ["21", 0]
    return graph


@pytest.mark.parametrize(
    "graph, says",
    [
        (_two_face_passes, "2 passes"),
        (_reads_another_picture, "reads another picture (LoadImage)"),
        (_reads_the_first_pass, "what another pass draws (KSampler)"),
        (_masked_by_a_detector, "Wire the mask into it"),
        (lambda: _impact_with(scheduler="AYS SDXL"), "only the Impact Pack has"),
        (
            lambda: _impact_with(scheduler_func_opt=["7", 0]),
            "only the Impact Pack has",
        ),
        (lambda: _impact_with(wildcard="[CONCAT] a smile"), "as plain text"),
        (lambda: _impact_with(wildcard="<lora:me:1> a face"), "as plain text"),
        (lambda: _impact_with(vae=None, seed=None), "vae, seed"),
        (_no_picture, "has no picture input"),
    ],
)
def test_what_cannot_become_a_face_detailer_says_why(graph, says):
    with pytest.raises(InpaintConversionRefused) as refused:
        convert_to_face_detailer(graph())
    assert says in refused.value.reason


def test_the_persons_lora_goes_after_the_model_the_copy_loads():
    """Detail face adds the LoRA to the run: one model source, one splice."""
    object_info = {
        cls: {"input": {"required": inputs}, "output": output}
        for cls, inputs, output in [
            ("CheckpointLoaderSimple", {}, ["MODEL", "CLIP", "VAE"]),
            (
                "CLIPTextEncode",
                {"clip": ["CLIP"], "text": ["STRING"]},
                ["CONDITIONING"],
            ),
            ("LoadImage", {}, ["IMAGE", "MASK"]),
            (
                "InpaintCropImproved",
                {"image": ["IMAGE"], "mask": ["MASK"]},
                ["STITCHER", "IMAGE", "MASK"],
            ),
            ("FreeU_V2", {"model": ["MODEL"]}, ["MODEL"]),
            ("DifferentialDiffusion", {"model": ["MODEL"]}, ["MODEL"]),
            ("VAEEncode", {"pixels": ["IMAGE"], "vae": ["VAE"]}, ["LATENT"]),
            (
                "SetLatentNoiseMask",
                {"samples": ["LATENT"], "mask": ["MASK"]},
                ["LATENT"],
            ),
            (
                "KSampler",
                {
                    "model": ["MODEL"],
                    "positive": ["CONDITIONING"],
                    "negative": ["CONDITIONING"],
                    "latent_image": ["LATENT"],
                },
                ["LATENT"],
            ),
            ("VAEDecode", {"samples": ["LATENT"], "vae": ["VAE"]}, ["IMAGE"]),
            (
                "InpaintStitchImproved",
                {"stitcher": ["STITCHER"], "inpainted_image": ["IMAGE"]},
                ["IMAGE"],
            ),
            ("SaveImage", {"images": ["IMAGE"]}, []),
        ]
    }
    object_info["SaveImage"]["output_node"] = True
    nodes = _only_nodes(convert_to_face_detailer(_piped()))
    plan = plan_lora_insertion(nodes, object_info)
    assert (plan["model"]["node_id"], plan["clip"]["node_id"]) == ("1", "1")
    assert plan["also"] == []


# --- The guide beside the graph (services/operation_guide.py) ---------------


def _family(name: str) -> str | None:
    return family_of(identify([], [name])[0])


def _undone(operation: str, graph: dict) -> list[str]:
    steps = operation_guide(operation, graph, _family).steps
    assert steps[-1].id == SAVE_STEP and not steps[-1].done
    return [step.id for step in steps[:-1] if not step.done]


def _reads_as(operation: str, graph: dict) -> bool:
    """Whether PixlStash would list *graph* for *operation* by its kind: the
    client's `whyNot` (`utils/workflowOperations.js`), less the model."""
    nodes = reduce_api_graph(graph)
    kind = reduced_workflow_type(nodes)
    if operation == "character_sheet":
        return kind == "txt2img" or reference_input_count(nodes) > 0
    if operation == "object_sheet":
        return kind == "txt2img" and not reference_input_count(nodes)
    return kind == {"face_detailer": "inpaint"}.get(operation, operation)


BUILT_INS = sorted(path.name for path in BUILT_IN.glob("*.json"))


@pytest.mark.parametrize("name", BUILT_INS)
@pytest.mark.parametrize("operation", sorted(GUIDE_TASKS))
def test_a_guide_with_every_step_done_is_a_workflow_pixlstash_lists(operation, name):
    """The panel in ComfyUI and the operation's page must not disagree. Every
    built-in, and each made over for another operation's job, for all six."""
    source = _built_in(name)
    graphs = [source, convert_to_outpaint(source)]
    for convert in (convert_to_inpaint, convert_to_sheet, convert_to_face_detailer):
        try:
            graphs.append(convert(source))
        except (InpaintConversionRefused, SheetConversionRefused):
            pass  # Not every built-in converts; the rest are still checked.
    for graph in graphs:
        if not _undone(operation, graph):
            assert _reads_as(operation, graph), reduced_workflow_type(
                reduce_api_graph(graph)
            )


@pytest.mark.parametrize(
    "operation, name",
    [
        ("inpaint", "Qwen-Image 2.1 Inpaint.json"),
        ("outpaint", "FLUX.1 Fill Outpaint.json"),
        ("outpaint", "Qwen-Image 2.1 Outpaint.json"),
        ("img2img", "FLUX.2 Klein 9B Edit.json"),
        ("face_detailer", "Z-Image Face Detailer (PixlStash).json"),
        ("character_sheet", "Qwen-Image 2.1 Sheet.json"),
        ("character_sheet", "Qwen-Image 2.1 Sheet from Reference.json"),
        ("object_sheet", "MiniMax H3 Image T2I (PixlStash).json"),
    ],
)
def test_pixlstashs_own_workflow_has_every_step_done(operation, name):
    assert _undone(operation, _built_in(name)) == []


def test_the_inpaint_steps_tick_as_they_are_wired():
    """The design's own example, one edit at a time, and the node to change is
    named at each. Wrong if a bare mask node ticks the wire, or if a mask that
    is not the marking does."""
    graph = _sdxl_img2img()
    encode, sampler = _one(graph, "VAEEncode"), _one(graph, "KSampler")
    loader = _one(graph, "LoadImage")
    assert _undone("inpaint", graph) == ["mask-node", "mask-wire"]
    node = operation_guide("inpaint", graph, _family).steps[1]
    assert node.node_id == encode

    graph["20"] = {"class_type": "SetLatentNoiseMask", "inputs": {}}
    graph["20"]["inputs"]["samples"] = [encode, 0]
    graph[sampler]["inputs"]["latent_image"] = ["20", 0]
    assert _undone("inpaint", graph) == ["mask-wire"]
    wire = operation_guide("inpaint", graph, _family).steps[2]
    assert (wire.node_id, wire.wire_to) == ("20", "mask")

    graph["21"] = {"class_type": "SolidMask", "inputs": {"value": 1.0}}
    graph["20"]["inputs"]["mask"] = ["21", 0]
    assert _undone("inpaint", graph) == ["mask-wire"]
    # A mask of the picture's colours is not the marking either.
    graph["21"] = {"class_type": "ImageToMask", "inputs": {"image": [loader, 0]}}
    assert _undone("inpaint", graph) == ["mask-wire"]
    graph["21"] = {"class_type": "GrowMask", "inputs": {"mask": [loader, 1]}}
    assert _undone("inpaint", graph) == []


def test_the_pad_only_counts_when_the_picture_reaches_it_directly():
    """A run writes the extension into no pad behind a resize."""
    graph = fill_outpaint_graph()
    assert _undone("outpaint", graph) == []
    graph["30"] = {"class_type": "ImageScale", "inputs": {"image": ["1", 0]}}
    graph["2"]["inputs"]["image"] = ["30", 0]
    assert _undone("outpaint", graph) == ["pad-wire"]


@pytest.mark.parametrize("operation", sorted(GUIDE_TASKS))
def test_an_empty_canvas_has_steps_and_none_done(operation):
    """Deleting everything is where some people start."""
    undone = _undone(operation, {})
    assert "saver" in undone and len(undone) > 1


def test_what_keeps_a_graph_another_kind_is_a_step_of_its_own():
    """Wrong if a video saver or a pad left in reads as finished."""
    masked = convert_to_inpaint(_sdxl_img2img())
    assert _undone("inpaint", masked) == []
    masked["40"] = {"class_type": "SaveVideo", "inputs": {}}
    assert _undone("inpaint", masked) == ["remove-video"]
    assert "remove-inpaint" in _undone("img2img", masked)
    assert "remove-outpaint" in _undone("inpaint", fill_outpaint_graph())


def test_the_guides_lists_are_the_clients():
    """One list in Python, one in JavaScript: each task is an entry of the
    Guide, each operation's own, and the model families are the same."""
    src = Path(__file__).resolve().parents[1] / "frontend" / "src"
    concept = (src / "guide" / "catalogue.js").read_text(encoding="utf-8")
    concept = concept.split(f'id: "{GUIDE_CONCEPT}"')[1].split("\n  },")[0]
    client = (src / "utils" / "workflowOperations.js").read_text(encoding="utf-8")
    assert tuple(GUIDE_TASKS) == OPERATIONS
    for operation, task in GUIDE_TASKS.items():
        assert f'id: "{task}"' in concept, task
        entry = client.split(f'id: "{operation}"')[1].split('id: "')[0]
        assert f'guide: "{task}"' in entry, operation
    listed = client.split("const SHEET_FAMILIES = {")[1].split("};")[0]
    families = dict(re.findall(r'(\w+): "(\w+)"', listed))
    assert set(families.values()) == SHEET_FAMILIES
    engines = client.split("const REFERENCE_ENGINES = [")[1].split("];")[0]
    assert {
        families[key] for key in re.findall(r'"(\w+)"', engines)
    } == REFERENCE_FAMILIES


def test_an_extension_is_capped_at_three_pictures_a_side_and_64_megapixels():
    """#2812 raised the cap from one picture's size a side. Wrong if a side
    of exactly three times passes nothing, or a canvas past 64 MP passes."""
    assert Extension(left=288, right=288, top=144, bottom=144).past_cap(96, 48) is None
    assert "Left adds 296" in Extension(left=296).past_cap(96, 48)
    assert "Bottom adds 152" in Extension(bottom=152).past_cap(96, 48)
    # 4096 x 8192 is 32 MP; doubling the height reaches 64 MP exactly.
    assert Extension(bottom=8192).past_cap(4096, 8192) is None
    assert "megapixels" in Extension(bottom=8200).past_cap(4096, 8192)
    # ComfyUI's pad: a long thin picture is held to 16384 px a side.
    assert "16384" in Extension(right=16392).past_cap(6000, 100)
