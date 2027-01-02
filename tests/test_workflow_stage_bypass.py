"""Switching an upscale or FaceDetailer stage off for one run (#1621).

``tests/comfyui_object_info_stages.json`` is a real ComfyUI's ``object_info``
(core, Impact Pack, UltimateSDUpscale) for the classes below, trimmed to what
the bypass reads: each input's declared type, each class's output types and
``output_node``. Combo option lists are emptied, since they list models.
"""

import copy
import json
from pathlib import Path

import pytest

from pixlstash.services.comfyui_recipe_service import bypass_stage
from pixlstash.services.workflow_identity import (
    FACE_DETAILER,
    INTERMEDIATE_SAVE,
    SEED_VARIANCE,
    UPSCALE,
)
from pixlstash.services.workflow_run_service import (
    STAGE_NOT_SKIPPABLE,
    add_upscale,
    has_upscale,
    skip_requested_stages,
    upscale_model_scale,
)
from tests.workflow_graphs import seedvr2_upscale

OBJECT_INFO = json.loads(
    (Path(__file__).parent / "comfyui_object_info_stages.json").read_text()
)


def _base() -> dict:
    """A plain txt2img graph: checkpoint, prompts, sampler, decode, save."""
    return {
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "a"}},
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "p", "clip": ["4", 1]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "n", "clip": ["4", 1]},
        },
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 512}},
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 1,
                "model": ["4", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["5", 0],
            },
        },
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["4", 2]},
        },
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": "out", "images": ["8", 0]},
        },
    }


def _actions(changes: list[dict]) -> dict[str, str]:
    return {change["node_id"]: change["action"] for change in changes}


def test_hires_fix_goes_with_its_latent_upscale():
    graph = _base()
    graph["10"] = {
        "class_type": "LatentUpscaleBy",
        "inputs": {"samples": ["3", 0], "scale_by": 1.5},
    }
    # A prompt only the hires pass reads: live before, orphaned after.
    graph["12"] = {
        "class_type": "CLIPTextEncode",
        "inputs": {"text": "h", "clip": ["4", 1]},
    }
    graph["11"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": ["4", 0],
            "positive": ["12", 0],
            "negative": ["7", 0],
            "latent_image": ["10", 0],
        },
    }
    graph["8"]["inputs"]["samples"] = ["11", 0]

    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert _actions(changes) == {"11": "bypassed", "10": "bypassed", "12": "pruned"}
    assert graph["8"]["inputs"]["samples"] == ["3", 0]
    assert graph == _base()


def test_model_upscale_prunes_its_loader():
    graph = _base()
    graph["20"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "x"}}
    graph["21"] = {
        "class_type": "ImageUpscaleWithModel",
        "inputs": {"upscale_model": ["20", 0], "image": ["8", 0]},
    }
    graph["9"]["inputs"]["images"] = ["21", 0]

    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert _actions(changes) == {"21": "bypassed", "20": "pruned"}
    assert graph == _base()


def test_seed_variance_comes_off_the_conditioning_it_feeds_the_sampler():
    """A pre-sampler stage: feeding the sampler is what it does, not a refusal."""
    graph = _base()
    graph["30"] = {
        "class_type": "SeedVarianceEnhancer",
        "inputs": {"conditioning": ["6", 0], "strength": 0.5, "seed": 1},
    }
    graph["3"]["inputs"]["positive"] = ["30", 0]
    info = dict(
        OBJECT_INFO,
        SeedVarianceEnhancer={
            "input": {"required": {"conditioning": ["CONDITIONING"]}},
            "output": ["CONDITIONING"],
            "output_node": False,
        },
    )

    assert _actions(bypass_stage(graph, SEED_VARIANCE, info)) == {"30": "bypassed"}
    assert graph == _base()


def test_ultimate_sd_upscale():
    graph = _base()
    graph["20"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "x"}}
    graph["30"] = {
        "class_type": "UltimateSDUpscale",
        "inputs": {
            "image": ["8", 0],
            "model": ["4", 0],
            "positive": ["6", 0],
            "negative": ["7", 0],
            "vae": ["4", 2],
            "upscale_model": ["20", 0],
            "upscale_by": 2,
        },
    }
    graph["9"]["inputs"]["images"] = ["30", 0]

    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert _actions(changes) == {"30": "bypassed", "20": "pruned"}
    assert graph == _base()


def test_a_loader_that_already_fed_nothing_is_not_pruned():
    """Pruned means orphaned BY the bypass; a node that was dead stays."""
    graph = _base()
    graph["20"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "x"}}
    graph["21"] = {
        "class_type": "ImageScaleBy",
        "inputs": {"image": ["8", 0], "scale_by": 2},
    }
    graph["9"]["inputs"]["images"] = ["21", 0]
    graph["40"] = {
        "class_type": "CLIPTextEncode",
        "inputs": {"text": "d", "clip": ["4", 1]},
    }

    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert _actions(changes) == {"21": "bypassed"}
    assert "20" in graph and "40" in graph


def _face_detailer(graph: dict) -> dict:
    graph["41"] = {
        "class_type": "UltralyticsDetectorProvider",
        "inputs": {"model_name": "x"},
    }
    graph["42"] = {"class_type": "SAMLoader", "inputs": {"model_name": "y"}}
    graph["40"] = {
        "class_type": "FaceDetailer",
        "inputs": {
            "image": ["8", 0],
            "model": ["4", 0],
            "clip": ["4", 1],
            "vae": ["4", 2],
            "positive": ["6", 0],
            "negative": ["7", 0],
            "bbox_detector": ["41", 0],
            "sam_model_opt": ["42", 0],
        },
    }
    graph["9"]["inputs"]["images"] = ["40", 0]
    return graph


def test_face_detailer_read_only_for_its_image():
    graph = _face_detailer(_base())

    changes = bypass_stage(graph, FACE_DETAILER, OBJECT_INFO)

    assert _actions(changes) == {"40": "bypassed", "41": "pruned", "42": "pruned"}
    assert graph == _base()


def test_face_detailer_whose_mask_is_read_refuses_and_changes_nothing():
    graph = _face_detailer(_base())
    graph["43"] = {"class_type": "MaskToImage", "inputs": {"mask": ["40", 3]}}
    graph["44"] = {"class_type": "PreviewImage", "inputs": {"images": ["43", 0]}}
    before = copy.deepcopy(graph)

    with pytest.raises(LookupError, match=r"node 40 \(FaceDetailer\)"):
        bypass_stage(graph, FACE_DETAILER, OBJECT_INFO)
    assert graph == before


def test_a_save_before_and_after_the_upscale_saves_once():
    graph = _base()
    graph["21"] = {
        "class_type": "ImageScaleBy",
        "inputs": {"image": ["8", 0], "scale_by": 2},
    }
    graph["9"]["inputs"]["images"] = ["21", 0]
    graph["50"] = {
        "class_type": "SaveImage",
        "inputs": {"filename_prefix": "before", "images": ["8", 0]},
    }

    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    # The rewired save goes; the one that always read the decode stays.
    assert _actions(changes) == {"21": "bypassed", "9": "duplicate_save"}
    assert graph["50"]["inputs"] == {"filename_prefix": "before", "images": ["8", 0]}
    assert "9" not in graph


def test_two_saves_of_different_images_are_both_kept():
    """The positive control for the duplicate-save drop."""
    graph = _base()
    graph["21"] = {
        "class_type": "ImageScaleBy",
        "inputs": {"image": ["8", 0], "scale_by": 2},
    }
    graph["9"]["inputs"]["images"] = ["21", 0]
    graph["51"] = {
        "class_type": "VAEDecode",
        "inputs": {"samples": ["5", 0], "vae": ["4", 2]},
    }
    graph["50"] = {
        "class_type": "SaveImage",
        "inputs": {"filename_prefix": "other", "images": ["51", 0]},
    }

    bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert "9" in graph and "50" in graph


def test_saves_that_were_already_alike_are_not_the_bypasses_to_drop():
    """Only a save the bypass rewired is a duplicate; the owner's own pair stays."""
    graph = _base()
    graph["50"] = {
        "class_type": "SaveImage",
        "inputs": {"filename_prefix": "copy", "images": ["8", 0]},
    }
    graph["21"] = {
        "class_type": "ImageScaleBy",
        "inputs": {"image": ["8", 0], "scale_by": 2},
    }
    graph["52"] = {
        "class_type": "SaveImage",
        "inputs": {"filename_prefix": "big", "images": ["21", 0]},
    }

    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert _actions(changes) == {"21": "bypassed", "52": "duplicate_save"}
    assert "9" in graph and "50" in graph


def test_a_face_detailer_chained_by_its_pipe_goes_consumer_first():
    """The pipe reader goes first; the other way round the pipe has no stand-in."""
    graph = _face_detailer(_base())
    graph["45"] = {
        "class_type": "FaceDetailerPipe",
        "inputs": {"image": ["40", 0], "detailer_pipe": ["40", 4]},
    }
    graph["9"]["inputs"]["images"] = ["45", 0]

    changes = bypass_stage(graph, FACE_DETAILER, OBJECT_INFO)

    assert [c["node_id"] for c in changes if c["action"] == "bypassed"] == ["45", "40"]
    assert graph == _base()


def test_a_dead_face_detailer_does_not_refuse_the_run():
    """Only what an output reads is the stage; a dead branch is not asked about."""
    graph = _base()
    graph["40"] = {
        "class_type": "FaceDetailer",
        "inputs": {"image": ["8", 0], "model": ["4", 0]},
    }
    graph["43"] = {"class_type": "MaskToImage", "inputs": {"mask": ["40", 3]}}

    assert bypass_stage(graph, FACE_DETAILER, OBJECT_INFO) == []
    assert "40" in graph


def _img2img(graph: dict) -> dict:
    graph["60"] = {"class_type": "LoadImage", "inputs": {"image": "in.png"}}
    graph["61"] = {
        "class_type": "ImageScale",
        "inputs": {"image": ["60", 0], "width": 1024, "height": 1024},
    }
    graph["62"] = {
        "class_type": "VAEEncode",
        "inputs": {"pixels": ["61", 0], "vae": ["4", 2]},
    }
    graph["3"]["inputs"]["latent_image"] = ["62", 0]
    del graph["5"]
    return graph


def test_an_input_resize_is_not_the_upscale_stage():
    # Nor does the graph upscale already, so a run's added upscale is kept.
    assert not has_upscale(_img2img(_base()))
    graph = _img2img(_base())
    graph["21"] = {
        "class_type": "ImageScaleBy",
        "inputs": {"image": ["8", 0], "scale_by": 2},
    }
    graph["9"]["inputs"]["images"] = ["21", 0]

    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert _actions(changes) == {"21": "bypassed"}
    assert graph == _img2img(_base())


def test_a_resize_to_another_pictures_size_is_not_the_upscale_stage():
    """The result fitted back to the input picture's size to be pasted onto it:
    without the resize the paste is wrong, not smaller."""
    graph = _img2img(_base())
    graph["70"] = {"class_type": "GetImageSize", "inputs": {"image": ["60", 0]}}
    graph["71"] = {
        "class_type": "ImageScale",
        "inputs": {"image": ["8", 0], "width": ["70", 0], "height": ["70", 1]},
    }
    graph["72"] = {
        "class_type": "ImageCompositeMasked",
        "inputs": {"destination": ["60", 0], "source": ["71", 0], "x": 0, "y": 0},
    }
    graph["9"]["inputs"]["images"] = ["72", 0]
    before = copy.deepcopy(graph)

    assert not has_upscale(graph)
    assert bypass_stage(graph, UPSCALE, OBJECT_INFO) == []
    assert graph == before


def test_a_latent_upscale_of_the_input_is_not_the_upscale_stage():
    """The sampler reading it joins the group by its latent, and is the only pass."""
    graph = _img2img(_base())
    graph["63"] = {
        "class_type": "LatentUpscaleBy",
        "inputs": {"samples": ["62", 0], "scale_by": 1.5},
    }
    graph["3"]["inputs"]["latent_image"] = ["63", 0]
    before = copy.deepcopy(graph)

    assert not has_upscale(graph)
    assert bypass_stage(graph, UPSCALE, OBJECT_INFO) == []
    assert graph == before


def test_a_latent_upscale_before_a_custom_sampler_is_not_the_upscale_stage():
    """SamplerCustomAdvanced reads its algorithm off KSamplerSelect, which
    samples nothing: the one pass after the upscale is still the first."""
    graph = _img2img(_base())
    graph["63"] = {
        "class_type": "LatentUpscaleBy",
        "inputs": {"samples": ["62", 0], "scale_by": 1.5},
    }
    graph["64"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    graph["3"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {"sampler": ["64", 0], "latent_image": ["63", 0]},
    }
    before = copy.deepcopy(graph)

    assert not has_upscale(graph)
    assert bypass_stage(graph, UPSCALE, OBJECT_INFO) == []
    assert graph == before


def test_an_upscale_branch_beside_the_sampled_one_is_the_stage():
    """A loaded picture upscaled and saved on its own, beside a sampled one."""
    graph = _base()
    graph["60"] = {"class_type": "LoadImage", "inputs": {"image": "in.png"}}
    graph["20"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "x"}}
    graph["21"] = {
        "class_type": "ImageUpscaleWithModel",
        "inputs": {"upscale_model": ["20", 0], "image": ["60", 0]},
    }
    graph["25"] = {
        "class_type": "SaveImage",
        "inputs": {"filename_prefix": "up", "images": ["21", 0]},
    }

    assert has_upscale(graph)
    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert _actions(changes)["21"] == "bypassed"
    assert graph["25"]["inputs"]["images"] == ["60", 0]


def test_a_resize_to_the_input_size_sampled_again_is_a_hires_fix():
    """Sized off a picture, but sampled again: the second pass refines it."""
    graph = _base()
    graph["60"] = {"class_type": "LoadImage", "inputs": {"image": "in.png"}}
    graph["70"] = {"class_type": "GetImageSize", "inputs": {"image": ["60", 0]}}
    graph["71"] = {
        "class_type": "ImageScale",
        "inputs": {"image": ["8", 0], "width": ["70", 0], "height": ["70", 1]},
    }
    graph["22"] = {
        "class_type": "VAEEncode",
        "inputs": {"pixels": ["71", 0], "vae": ["4", 2]},
    }
    graph["23"] = copy.deepcopy(graph["3"])
    graph["23"]["inputs"]["latent_image"] = ["22", 0]
    graph["24"] = {
        "class_type": "VAEDecode",
        "inputs": {"samples": ["23", 0], "vae": ["4", 2]},
    }
    graph["9"]["inputs"]["images"] = ["24", 0]
    before = copy.deepcopy(graph)

    assert has_upscale(graph)
    with pytest.raises(LookupError, match=r"node 71 .*node 23"):
        bypass_stage(graph, UPSCALE, OBJECT_INFO)
    assert graph == before


def test_a_hires_fix_in_pixel_space_refuses():
    """Its re-encode and second sampler are not the group's; half off is refused."""
    graph = _base()
    graph["20"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "x"}}
    graph["21"] = {
        "class_type": "ImageUpscaleWithModel",
        "inputs": {"upscale_model": ["20", 0], "image": ["8", 0]},
    }
    graph["22"] = {
        "class_type": "VAEEncode",
        "inputs": {"pixels": ["21", 0], "vae": ["4", 2]},
    }
    graph["23"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": ["4", 0],
            "positive": ["6", 0],
            "negative": ["7", 0],
            "latent_image": ["22", 0],
        },
    }
    graph["24"] = {
        "class_type": "VAEDecode",
        "inputs": {"samples": ["23", 0], "vae": ["4", 2]},
    }
    graph["9"]["inputs"]["images"] = ["24", 0]
    before = copy.deepcopy(graph)

    with pytest.raises(LookupError, match=r"node 21 .*node 23"):
        bypass_stage(graph, UPSCALE, OBJECT_INFO)
    assert graph == before


def _entry(required: dict, output: str) -> dict:
    return {
        "input": {"required": required, "optional": {}},
        "output": [output],
        "output_node": False,
    }


# The SeedVR2 pack's upscaler and loaders, which the map above does not have.
SEEDVR2_PACK_INFO = {
    **OBJECT_INFO,
    "SeedVR2LoadDiTModel": _entry({"model": ["COMBO"]}, "SEEDVR2_DIT"),
    "SeedVR2LoadVAEModel": _entry({"model": ["COMBO"]}, "SEEDVR2_VAE"),
    "SeedVR2VideoUpscaler": _entry(
        {
            "image": ["IMAGE"],
            "dit": ["SEEDVR2_DIT"],
            "vae": ["SEEDVR2_VAE"],
            "seed": ["INT"],
        },
        "IMAGE",
    ),
}


def _seedvr2_pack(graph: dict, image: list) -> dict:
    """The SeedVR2 pack's upscaler (node 42) reading *image*, with its loaders."""
    graph["40"] = {"class_type": "SeedVR2LoadDiTModel", "inputs": {"model": "d"}}
    graph["41"] = {"class_type": "SeedVR2LoadVAEModel", "inputs": {"model": "v"}}
    graph["42"] = {
        "class_type": "SeedVR2VideoUpscaler",
        "inputs": {"image": image, "dit": ["40", 0], "vae": ["41", 0], "seed": 1},
    }
    return graph


def test_the_seedvr2_packs_upscaler_goes_with_the_stage():
    graph = _seedvr2_pack(_base(), ["8", 0])
    graph["9"]["inputs"]["images"] = ["42", 0]

    changes = bypass_stage(graph, UPSCALE, SEEDVR2_PACK_INFO)

    assert _actions(changes) == {"42": "bypassed", "40": "pruned", "41": "pruned"}
    assert graph == _base()


def test_comfyuis_own_seedvr2_pass_refuses():
    """Its sampler is the upscale, so the stage cannot go without it."""
    reasons = skip_requested_stages(seedvr2_upscale(), [UPSCALE], OBJECT_INFO)

    assert [r.code for r in reasons] == [STAGE_NOT_SKIPPABLE]


def test_a_seedvr2_upscale_of_the_input_refuses_naming_the_upscaler():
    graph = _seedvr2_pack(_img2img(_base()), ["60", 0])
    graph["62"]["inputs"]["pixels"] = ["42", 0]

    with pytest.raises(LookupError, match=r"node 42 \(SeedVR2VideoUpscaler\)"):
        bypass_stage(graph, UPSCALE, SEEDVR2_PACK_INFO)


def _dead_second_pass(graph: dict, image: list) -> dict:
    """A re-encode of *image* and a sampler whose result no output reads."""
    graph["22"] = {
        "class_type": "VAEEncode",
        "inputs": {"pixels": image, "vae": ["4", 2]},
    }
    graph["23"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": ["4", 0],
            "positive": ["6", 0],
            "negative": ["7", 0],
            "latent_image": ["22", 0],
        },
    }
    return graph


def test_a_sampler_no_output_reads_does_not_refuse_the_upscale():
    """ComfyUI runs only what an output reads, so a dead branch is no second pass."""
    graph = _base()
    graph["20"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "x"}}
    graph["21"] = {
        "class_type": "ImageUpscaleWithModel",
        "inputs": {"upscale_model": ["20", 0], "image": ["8", 0]},
    }
    graph["9"]["inputs"]["images"] = ["21", 0]
    _dead_second_pass(graph, ["21", 0])

    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert _actions(changes) == {"21": "bypassed", "20": "pruned"}
    assert graph["9"]["inputs"]["images"] == ["8", 0]


def test_a_sampler_no_output_reads_does_not_hide_the_upscale():
    """A loaded picture upscaled and saved; the sampler it also feeds is dead."""
    graph = _base()
    graph["60"] = {"class_type": "LoadImage", "inputs": {"image": "in.png"}}
    graph["20"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "x"}}
    graph["21"] = {
        "class_type": "ImageUpscaleWithModel",
        "inputs": {"upscale_model": ["20", 0], "image": ["60", 0]},
    }
    graph["9"]["inputs"]["images"] = ["21", 0]
    _dead_second_pass(graph, ["21", 0])

    assert has_upscale(graph)
    changes = bypass_stage(graph, UPSCALE, OBJECT_INFO)

    assert _actions(changes) == {"21": "bypassed", "20": "pruned"}
    assert graph["9"]["inputs"]["images"] == ["60", 0]


def test_a_sampler_no_output_reads_does_not_refuse_seedvr2():
    graph = _seedvr2_pack(_base(), ["8", 0])
    graph["9"]["inputs"]["images"] = ["42", 0]
    _dead_second_pass(graph, ["42", 0])

    changes = bypass_stage(graph, UPSCALE, SEEDVR2_PACK_INFO)

    assert _actions(changes) == {"42": "bypassed", "40": "pruned", "41": "pruned"}
    assert graph["9"]["inputs"]["images"] == ["8", 0]


def test_a_graph_that_loops_is_refused_not_crashed():
    graph = _base()
    graph["21"] = {
        "class_type": "ImageScaleBy",
        "inputs": {"image": ["22", 0], "scale_by": 2},
    }
    graph["22"] = {"class_type": "ImageScaleBy", "inputs": {"image": ["21", 0]}}
    graph["9"]["inputs"]["images"] = ["21", 0]

    reasons = skip_requested_stages(graph, [UPSCALE], OBJECT_INFO)

    assert [r.code for r in reasons] == [STAGE_NOT_SKIPPABLE]
    assert "loops back" in reasons[0].detail["message"]


def test_a_graph_without_the_stage_is_untouched():
    graph = _base()
    assert bypass_stage(graph, FACE_DETAILER, OBJECT_INFO) == []
    assert graph == _base()


def test_a_refused_stage_is_a_reason_never_a_full_run():
    graph = _face_detailer(_base())
    graph["43"] = {"class_type": "MaskToImage", "inputs": {"mask": ["40", 3]}}
    graph["44"] = {"class_type": "PreviewImage", "inputs": {"images": ["43", 0]}}

    reasons = skip_requested_stages(graph, [FACE_DETAILER], OBJECT_INFO)

    assert [(r.code, r.detail["stage"]) for r in reasons] == [
        (STAGE_NOT_SKIPPABLE, FACE_DETAILER)
    ]


def test_without_comfyui_only_a_graph_with_the_stage_is_refused():
    assert skip_requested_stages(_base(), [UPSCALE], None) == []
    reasons = skip_requested_stages(_face_detailer(_base()), [FACE_DETAILER], None)
    assert [r.code for r in reasons] == [STAGE_NOT_SKIPPABLE]
    assert "could not reach ComfyUI" in reasons[0].detail["message"]


def _two_pass_saving_the_first() -> dict:
    """The base graph sampled again, its first pass's picture saved as well."""
    graph = _base()
    graph["30"] = copy.deepcopy(graph["3"])
    graph["30"]["inputs"]["latent_image"] = ["3", 0]
    graph["8"]["inputs"]["samples"] = ["30", 0]
    graph["40"] = {
        "class_type": "VAEDecode",
        "inputs": {"samples": ["3", 0], "vae": ["4", 2]},
    }
    graph["41"] = {
        "class_type": "SaveImage",
        "inputs": {"filename_prefix": "first", "images": ["40", 0]},
    }
    return graph


def test_an_intermediate_save_goes_with_the_decode_only_it_read():
    graph = _two_pass_saving_the_first()

    changes = bypass_stage(graph, INTERMEDIATE_SAVE, OBJECT_INFO)

    assert _actions(changes) == {"41": "bypassed", "40": "pruned"}
    # Both passes still run and the result is still saved.
    assert {"3", "30", "8", "9"} <= graph.keys()
    assert graph["9"]["inputs"]["images"] == ["8", 0]
    assert not {"40", "41"} & graph.keys()


def test_a_save_no_sampler_made_and_the_last_save_are_not_the_stage():
    """Only a save of what the graph samples again is the stage: never its
    result, and never a save of something it only loaded."""
    assert bypass_stage(_base(), INTERMEDIATE_SAVE, OBJECT_INFO) == []
    graph = _base()
    graph["60"] = {"class_type": "LoadImage", "inputs": {"image": "in.png"}}
    graph["61"] = {
        "class_type": "SaveImage",
        "inputs": {"filename_prefix": "copy", "images": ["60", 0]},
    }
    before = copy.deepcopy(graph)
    assert bypass_stage(graph, INTERMEDIATE_SAVE, OBJECT_INFO) == []
    assert graph == before


def test_an_intermediate_save_cannot_be_skipped_unasked_without_comfyui():
    reasons = skip_requested_stages(
        _two_pass_saving_the_first(), [INTERMEDIATE_SAVE], None
    )
    assert [(r.code, r.detail["stage"]) for r in reasons] == [
        (STAGE_NOT_SKIPPABLE, INTERMEDIATE_SAVE)
    ]


# --- an upscale added for one run (#1868) -----------------------------------


def test_an_added_upscale_runs_the_model_then_resizes_to_the_factor():
    graph = _base()

    assert add_upscale(graph, 2.0, "4x-UltraSharp.pth") == ["9"]

    scale = graph["9"]["inputs"]["images"]
    resize = graph[scale[0]]
    assert resize["class_type"] == "ImageScaleBy"
    assert resize["inputs"]["upscale_method"] == "lanczos"
    # A 4x model, then halved: 2x in all.
    assert resize["inputs"]["scale_by"] == 0.5
    upscale = graph[resize["inputs"]["image"][0]]
    assert upscale["class_type"] == "ImageUpscaleWithModel"
    assert upscale["inputs"]["image"] == ["8", 0]
    loader = graph[upscale["inputs"]["upscale_model"][0]]
    assert loader == {
        "class_type": "UpscaleModelLoader",
        "inputs": {"model_name": "4x-UltraSharp.pth"},
    }
    assert has_upscale(graph)
    assert not has_upscale(_base())


def test_an_added_upscale_with_no_model_is_a_resize_alone():
    graph = _base()

    add_upscale(graph, 1.5, None)

    resize = graph[graph["9"]["inputs"]["images"][0]]
    assert resize == {
        "class_type": "ImageScaleBy",
        "inputs": {"image": ["8", 0], "upscale_method": "lanczos", "scale_by": 1.5},
    }
    assert len(graph) == len(_base()) + 1


def test_a_model_of_the_asked_factor_needs_no_resize():
    graph = _base()

    add_upscale(graph, 2.0, "RealESRGAN_x2.pth")

    upscale = graph[graph["9"]["inputs"]["images"][0]]
    assert upscale["class_type"] == "ImageUpscaleWithModel"
    assert not any(n["class_type"] == "ImageScaleBy" for n in graph.values())


def test_an_intermediate_save_keeps_its_one_x():
    """Only the graph's result is upscaled; the picture before the second
    pass is saved as it was."""
    graph = _two_pass_saving_the_first()

    assert add_upscale(graph, 2.0, None) == ["9"]

    assert graph["41"]["inputs"]["images"] == ["40", 0]
    assert graph["9"]["inputs"]["images"] != ["8", 0]


def test_two_saves_of_one_picture_share_one_upscale():
    graph = _base()
    graph["10"] = copy.deepcopy(graph["9"])

    assert sorted(add_upscale(graph, 4.0, "4xNMKD-Superscale.pth")) == ["10", "9"]

    assert graph["9"]["inputs"]["images"] == graph["10"]["inputs"]["images"]
    assert [n["class_type"] for n in graph.values()].count("UpscaleModelLoader") == 1


def test_a_save_another_save_reads_from_keeps_its_one_x():
    """A save node can hand its picture on. One upscale stands in such a
    chain, in front of its last save, so nothing is upscaled twice."""
    graph = _base()
    graph["10"] = {
        "class_type": "SaveImageAdvanced",
        "inputs": {"filename_prefix": "first", "images": ["8", 0]},
    }
    graph["9"]["inputs"]["images"] = ["10", 0]

    assert add_upscale(graph, 2.0, None) == ["9"]

    assert graph["10"]["inputs"]["images"] == ["8", 0]
    resize = graph[graph["9"]["inputs"]["images"][0]]
    assert resize["inputs"]["image"] == ["10", 0]
    assert [n["class_type"] for n in graph.values()].count("ImageScaleBy") == 1


def test_a_video_save_is_left_alone():
    graph = _base()
    graph["9"]["class_type"] = "VHS_VideoCombine"
    before = copy.deepcopy(graph)

    assert add_upscale(graph, 2.0, "4x-UltraSharp.pth") == []
    assert graph == before


def test_a_graph_that_saves_nothing_gets_nothing():
    graph = _base()
    del graph["9"]
    before = copy.deepcopy(graph)

    assert add_upscale(graph, 2.0, "4x-UltraSharp.pth") == []
    assert graph == before


@pytest.mark.parametrize(
    "name, scale",
    [
        ("4x-UltraSharp.pth", 4),
        ("RealESRGAN_x2.pth", 2),
        ("RealESRGAN_x4plus.pth", 4),
        ("4xNMKD-Superscale.pth", 4),
        ("1x-ITF-SkinDiffDetail-Lite-v1.pth", 1),
        ("2X_foolhardy.pth", 2),
        ("ultrasharp.pth", 4),
    ],
)
def test_a_models_factor_is_read_off_its_name(name, scale):
    assert upscale_model_scale(name) == scale
