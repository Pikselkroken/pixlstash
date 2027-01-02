"""The fan-out rule on small hand-written graphs: no server, no ComfyUI.

Each consumer shape is one ``object_info`` entry copied from what this ComfyUI
advertises. The route-level tests in ``test_workflows_api.py`` check the same
rule end to end; these check the rule itself, including what it must refuse.
"""

import copy
import json
from pathlib import Path

import pytest

from pixlstash.services.workflow_composition import (
    FIGURE_GREY,
    figure_pieces,
    aspect_crop,
    build_collage,
    canvas_megapixels,
    cut_out_box,
    insert_crop,
    set_canvas_megapixels,
    shown_size,
)
from pixlstash.services.workflow_fan_out import (
    FanOutError,
    fan_out_capacity,
    fan_out_picture_input,
    picture_tag,
    reads_box_lines,
)

# Autogrow inputs as ComfyUI's object_info declares them (COMFY_AUTOGROW_V3).
OBJECT_INFO = {
    "LoadImage": {"input": {"required": {"image": [["a.png"], {}]}}},
    "MiniMaxH3ImageConditioning": {
        "input": {
            "optional": {
                "images": [
                    "COMFY_AUTOGROW_V3",
                    {
                        "template": {
                            "input": {"required": {"image": ["IMAGE", {}]}},
                            "prefix": "image_",
                            "min": 0,
                            "max": 100,
                        }
                    },
                ]
            }
        }
    },
    "TextEncodeMOSSImageEdit": {
        "input": {
            "required": {
                "images": [
                    "COMFY_AUTOGROW_V3",
                    {
                        "template": {
                            "input": {"required": {"image": ["IMAGE", {}]}},
                            "prefix": "image_",
                            "min": 1,
                            "max": 10,
                        }
                    },
                ]
            }
        }
    },
    "ReferenceMultiLatent": {
        "input": {
            "optional": {
                "images": [
                    "COMFY_AUTOGROW_V3",
                    {
                        "template": {
                            "input": {"optional": {"image": ["IMAGE", {}]}},
                            "prefix": "image",
                            "min": 1,
                            "max": 100,
                        }
                    },
                ]
            }
        }
    },
    "TextEncodeQwenImageEditPlus": {
        "input": {
            "optional": {
                "image1": ["IMAGE", {}],
                "image2": ["IMAGE", {}],
                "image3": ["IMAGE", {}],
            }
        }
    },
    "TextEncodeQwenImage21": {
        "input": {
            "required": {
                "images": [
                    "COMFY_AUTOGROW_V3",
                    {
                        "template": {
                            "input": {"required": {"image": ["IMAGE", {}]}},
                            "names": [f"image_{i}" for i in range(1, 17)],
                            "min": 0,
                        }
                    },
                ]
            }
        }
    },
    "ImageScale": {"input": {"required": {"image": ["IMAGE", {}]}}},
}


def _loader(node_id: str = "1") -> dict:
    return {"class_type": "LoadImage", "inputs": {"image": "a.png"}}


def _target(node_id: str = "1") -> dict:
    return {"path": [node_id, "inputs", "image"], "template": None}


def _graph(consumer_class: str, key: str, node_id: str = "1") -> dict:
    """One loader feeding one consumer input."""
    return {
        node_id: _loader(node_id),
        "2": {"class_type": consumer_class, "inputs": {key: [node_id, 0]}},
    }


def _links_of(graph: dict, consumer: str) -> dict:
    """The image links into *consumer*, by input key, as ``node_id`` strings."""
    return {
        key: value[0]
        for key, value in graph[consumer]["inputs"].items()
        if isinstance(value, list)
    }


def test_an_autogrow_input_named_from_one_takes_the_next_names_in_order():
    """MiniMax wires ``images.image_1`` (a 1-based start): clones go to 2, 3, ..."""
    graph = _graph("MiniMaxH3ImageConditioning", "images.image_1")
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 98

    fanned = fan_out_picture_input(graph, [("1", _target())], [10, 11], OBJECT_INFO)

    assert [f.picture_id for f in fanned] == [10, 11]
    assert _links_of(graph, "2") == {
        "images.image_1": "1",
        "images.image_2": "1_pic1",
        "images.image_3": "1_pic2",
    }
    # The clone's target sits on the clone, at the same input field.
    assert fanned[0].targets == [
        {"path": ["1_pic1", "inputs", "image"], "template": None}
    ]


def test_an_autogrow_input_named_from_zero_takes_the_next_names_in_order():
    """User graphs wire ``images.image_0`` (MOSS): the next names are 1, 2, ..."""
    graph = _graph("TextEncodeMOSSImageEdit", "images.image_0")
    # range(max) names image_0..image_9, so image_0 leaves nine more.
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 9

    fan_out_picture_input(graph, [("1", _target())], [10, 11], OBJECT_INFO)

    assert _links_of(graph, "2") == {
        "images.image_0": "1",
        "images.image_1": "1_pic1",
        "images.image_2": "1_pic2",
    }


def test_a_fixed_slot_input_stops_at_its_last_declared_slot():
    """Qwen declares image1..image3: a loader on image1 takes two more."""
    graph = _graph("TextEncodeQwenImageEditPlus", "image1")
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 2

    fan_out_picture_input(graph, [("1", _target())], [10, 11], OBJECT_INFO)
    assert _links_of(graph, "2") == {
        "image1": "1",
        "image2": "1_pic1",
        "image3": "1_pic2",
    }

    over = _graph("TextEncodeQwenImageEditPlus", "image1")
    before = copy.deepcopy(over)
    with pytest.raises(FanOutError, match="at most 2 more pictures; 3 were sent"):
        fan_out_picture_input(over, [("1", _target())], [10, 11, 12], OBJECT_INFO)
    assert over == before, "a refused fan-out must not change the graph"


def test_a_template_of_names_is_followed_by_name_not_by_number():
    """Qwen 2.1 lists image_1..image_16 by name: image_1 takes image_2..16 only.

    Fifteen more, and an 17th name would not be listed, so it is not wired.
    """
    graph = _graph("TextEncodeQwenImage21", "images.image_1")
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 15

    fan_out_picture_input(graph, [("1", _target())], [10, 11], OBJECT_INFO)
    assert _links_of(graph, "2") == {
        "images.image_1": "1",
        "images.image_2": "1_pic1",
        "images.image_3": "1_pic2",
    }


def test_a_mixed_krea_shape_reaches_only_the_autogrow_past_the_fixed_slots():
    """Picture 4 onward reaches ReferenceMultiLatent alone; that is intended."""
    graph = {
        "1": _loader(),
        "2": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"image1": ["1", 0]},
        },
        "3": {
            "class_type": "ReferenceMultiLatent",
            "inputs": {"images.image1": ["1", 0]},
        },
    }
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 98

    fanned = fan_out_picture_input(
        graph, [("1", _target())], [10, 11, 12, 13], OBJECT_INFO
    )

    assert len(fanned) == 4
    assert _links_of(graph, "2") == {
        "image1": "1",
        "image2": "1_pic1",
        "image3": "1_pic2",
    }
    assert _links_of(graph, "3") == {
        "images.image1": "1",
        "images.image2": "1_pic1",
        "images.image3": "1_pic2",
        "images.image4": "1_pic3",
        "images.image5": "1_pic4",
    }
    assert "1_pic3" not in _links_of(graph, "2").values()


def test_a_slot_already_wired_is_never_written_over():
    """Another loader holds image2: the clone skips it, and the input is full."""
    graph = {
        "1": _loader(),
        "9": _loader("9"),
        "2": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"image1": ["1", 0], "image2": ["9", 0]},
        },
    }
    before = copy.deepcopy(graph)

    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 0
    with pytest.raises(FanOutError, match="at most 0 more pictures"):
        fan_out_picture_input(graph, [("1", _target())], [10], OBJECT_INFO)
    assert graph == before


def test_two_numbered_edges_from_one_loader_never_claim_the_same_slot():
    """``image_1`` and ``image_2`` both from loader 1: clone 2's ``image_3`` is
    clone 1's, so clone 2 takes ``image_4`` only, and nothing is overwritten."""
    graph = {
        "1": _loader(),
        "2": {
            "class_type": "MiniMaxH3ImageConditioning",
            "inputs": {"images.image_1": ["1", 0], "images.image_2": ["1", 0]},
        },
    }

    fan_out_picture_input(graph, [("1", _target())], [10, 11], OBJECT_INFO)

    assert _links_of(graph, "2") == {
        "images.image_1": "1",
        "images.image_2": "1",
        "images.image_3": "1_pic1",
        "images.image_4": "1_pic2",
    }


def test_a_link_from_a_loaders_mask_is_not_a_picture_slot():
    """Only IMAGE (output 0) is cloned; a MASK link is not a consumer of it."""
    graph = {
        "1": _loader(),
        "2": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"image1": ["1", 1]},
        },
    }
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 0


def test_an_undeclared_or_unnumbered_consumer_input_takes_no_clone():
    """ImageScale's ``image`` has no number, so there is no next slot to take."""
    graph = _graph("ImageScale", "image")
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 0


def test_a_consumer_class_object_info_does_not_name_takes_nothing():
    graph = _graph("SomeUnknownNode", "image1")
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 0
    assert fan_out_capacity(graph, ["1"], None) == 0


def test_an_autogrow_template_that_is_not_a_dict_takes_nothing_and_does_not_crash():
    info = {
        "Grow": {
            "input": {
                "required": {
                    "images": ["COMFY_AUTOGROW_V3", {"template": "not a dict"}]
                }
            },
            "output": [],
        }
    }
    graph = _graph("Grow", "images.image_1")
    assert fan_out_capacity(graph, ["1"], info) == 0


def test_no_pictures_leaves_the_graph_exactly_as_it_was():
    graph = _graph("MiniMaxH3ImageConditioning", "images.image_1")
    before = copy.deepcopy(graph)
    assert fan_out_picture_input(graph, [("1", _target())], [], OBJECT_INFO) == []
    assert graph == before


def test_a_clone_id_never_collides_with_a_subgraph_style_id():
    """ComfyUI ids such as ``30:62`` are strings; a taken clone id gets a suffix."""
    graph = _graph("MiniMaxH3ImageConditioning", "images.image_1", node_id="30:62")
    graph["30:62_pic1"] = _loader("30:62_pic1")

    fanned = fan_out_picture_input(
        graph, [("30:62", _target("30:62"))], [10], OBJECT_INFO
    )

    clone = fanned[0].targets[0]["path"][0]
    assert clone not in {"30:62", "30:62_pic1"}
    assert graph[clone]["class_type"] == "LoadImage"
    assert _links_of(graph, "2")["images.image_2"] == clone


def test_a_target_not_on_its_own_loader_input_is_refused():
    graph = _graph("TextEncodeQwenImageEditPlus", "image1")
    with pytest.raises(FanOutError, match="cannot be cloned"):
        fan_out_picture_input(
            graph,
            [("1", {"path": ["5", "inputs", "image"], "template": None})],
            [10],
            OBJECT_INFO,
        )


def test_the_tag_names_pictures_for_a_minimax_consumer_only():
    minimax = _graph("MiniMaxH3ImageConditioning", "images.image_1")
    # MiniMax H3's video model reads its reference pictures the same way: a
    # clip's prompt that says "picture 2" names nothing it was given.
    video = _graph("MiniMaxH3ReferenceToVideo", "ref_images.ref_image_0")
    other = _graph("TextEncodeQwenImageEditPlus", "image1")
    assert picture_tag(minimax, ["1"]) == "<Picture {n}>"
    assert picture_tag(video, ["1"]) == "<Picture {n}>"
    assert picture_tag(other, ["1"]) == "picture {n}"


def test_the_tag_reaches_a_minimax_conditioner_behind_a_resize():
    # A resize between the loader and the conditioner is walked, as fan-out
    # walks it, so the prompt still names the pictures the way MiniMax reads.
    graph = {
        "1": _loader("1"),
        "2": {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {"image": ["1", 0], "megapixels": 1.0},
        },
        "3": {
            "class_type": "MiniMaxH3ImageConditioning",
            "inputs": {"images.image_1": ["2", 0]},
        },
    }
    assert picture_tag(graph, ["1"]) == "<Picture {n}>"


def test_a_graph_reads_box_lines_when_its_model_file_is_a_bbox_one():
    graph = _graph("TextEncodeQwenImageEditPlus", "image1")
    graph["9"] = {
        "class_type": "UNETLoader",
        "inputs": {"unet_name": "krea2TurboINTXQuants_int8Mixed85GB.safetensors"},
    }
    assert not reads_box_lines(graph)
    graph["9"]["inputs"]["unet_name"] = "Krea2_BBox_Turbo-INT8_ConvRot.safetensors"
    assert reads_box_lines(graph)
    graph["9"] = {
        "class_type": "CheckpointLoaderSimple",
        "inputs": {"ckpt_name": "x-bbox.safetensors"},
    }
    assert reads_box_lines(graph)
    # A word merely containing it is no box-trained model.
    graph["9"]["inputs"]["ckpt_name"] = "unbboxed_refine_v2.safetensors"
    assert not reads_box_lines(graph)


def test_an_unread_node_map_is_said_rather_than_no_room():
    """Without ComfyUI's node map nothing can be counted: the refusal says
    so, not that the input takes no pictures."""
    graph = _graph("TextEncodeQwenImageEditPlus", "image1")
    with pytest.raises(FanOutError, match="node list could not be read"):
        fan_out_picture_input(graph, [("1", _target())], [10], None)


# --- chains: an IMAGE-to-IMAGE node on the way to a numbered slot ------------

BUILT_IN = (
    Path(__file__).resolve().parents[1] / "pixlstash/data/comfyui-workflows/built-in"
)
OBJECT_INFO["ImageScaleToTotalPixels"] = {
    "input": {"required": {"image": ["IMAGE", {}], "megapixels": ["FLOAT", {}]}},
    "output": ["IMAGE"],
}
_FOLLOWS_INPUT = [
    "COMFY_MATCHTYPE_V3",
    {"template": {"template_id": "input_type", "allowed_types": "IMAGE,MASK"}},
]
# ComfyUI's newer resize takes a picture or a mask, so it names no output type:
# output 0 is whatever the input with the same template id is fed.
OBJECT_INFO["ResizeImageMaskNode"] = {
    "input": {
        "required": {
            "input": _FOLLOWS_INPUT,
            "resize_type": ["COMFY_DYNAMICCOMBO_V3", {"options": []}],
            "scale_method": ["COMBO", {}],
        }
    },
    "output": ["COMFY_MATCHTYPE_V3"],
    "output_matchtypes": ["input_type"],
}
# Output 0 follows `value`, so a picture on another input says nothing about it.
OBJECT_INFO["FollowsAnotherInput"] = {
    "input": {
        "required": {
            "preview": ["IMAGE", {}],
            "other": ["COMFY_MATCHTYPE_V3", {"template": {"template_id": "other"}}],
        },
        "optional": {"value": _FOLLOWS_INPUT},
    },
    "output": ["COMFY_MATCHTYPE_V3"],
    "output_matchtypes": ["input_type"],
}


def test_a_resize_on_the_way_to_the_encoder_is_cloned_with_the_picture():
    """MOSS: loader -> resize -> two encoders on ``images.image_0``.

    The resize is shared by both encoders, so each picture gets one resize
    clone, fed by its own loader clone, and wired into both encoders' next slot.
    """
    graph = {
        "1": _loader(),
        "2": {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["1", 0]}},
        "3": {
            "class_type": "TextEncodeMOSSImageEdit",
            "inputs": {"images.image_0": ["2", 0]},
        },
        "4": {
            "class_type": "TextEncodeMOSSImageEdit",
            "inputs": {"images.image_0": ["2", 0]},
        },
    }
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 9

    fanned = fan_out_picture_input(graph, [("1", _target())], [10, 11], OBJECT_INFO)

    assert graph["1_pic1"]["class_type"] == "LoadImage"
    assert graph["2_pic1"]["inputs"]["image"] == ["1_pic1", 0]
    assert graph["2_pic2"]["inputs"]["image"] == ["1_pic2", 0]
    for encoder in ("3", "4"):
        assert _links_of(graph, encoder) == {
            "images.image_0": "2",
            "images.image_1": "2_pic1",
            "images.image_2": "2_pic2",
        }, encoder
    # The originals are as they were: the resize still reads the loader.
    assert graph["2"]["inputs"]["image"] == ["1", 0]
    assert fanned[1].targets == [
        {"path": ["1_pic2", "inputs", "image"], "template": None}
    ]


def _through(cls: str, inputs: dict) -> dict:
    """A loader, one node of class *cls*, and an encoder with three slots."""
    return {
        "1": _loader(),
        "2": {"class_type": cls, "inputs": inputs},
        "3": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"image1": ["2", 0]},
        },
        "9": _loader("9"),
    }


def test_a_resize_whose_output_follows_its_input_is_cloned_with_the_picture():
    """ComfyUI's own edit templates resize with ResizeImageMaskNode now."""
    graph = _through(
        "ResizeImageMaskNode",
        {
            "input": ["1", 0],
            "resize_type": "scale total pixels",
            "resize_type.megapixels": 1.0,
            "scale_method": "area",
        },
    )
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 2

    fan_out_picture_input(graph, [("1", _target())], [10, 11], OBJECT_INFO)

    assert graph["2_pic1"]["inputs"] == {
        **graph["2"]["inputs"],
        "input": ["1_pic1", 0],
    }
    assert _links_of(graph, "3") == {
        "image1": "2",
        "image2": "2_pic1",
        "image3": "2_pic2",
    }


def test_a_resize_to_another_picture_s_size_is_shared():
    """ "match size" reads a second picture: no path through it."""
    graph = _through(
        "ResizeImageMaskNode",
        {
            "input": ["1", 0],
            "resize_type": "match size",
            "resize_type.match": ["9", 0],
        },
    )
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 0


@pytest.mark.parametrize("key", ["preview", "other"])
def test_an_output_that_follows_another_input_is_not_a_picture(key):
    """The picture goes in beside the input that gives the output its type."""
    graph = _through("FollowsAnotherInput", {key: ["1", 0], "value": 3})
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 0


def test_a_node_with_two_links_is_shared_and_its_path_is_not_cloned():
    """A second link into the resize makes it shared: no path through it."""
    graph = {
        "1": _loader(),
        "2": {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {"image": ["1", 0], "megapixels": ["9", 0]},
        },
        "3": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"image1": ["2", 0]},
        },
        "9": _loader("9"),
    }
    before = copy.deepcopy(graph)
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 0
    with pytest.raises(FanOutError, match="at most 0 more pictures"):
        fan_out_picture_input(graph, [("1", _target())], [10], OBJECT_INFO)
    assert graph == before


def test_a_branch_that_reaches_no_numbered_slot_is_not_cloned():
    """A save fed from the resize is not on any picture's path: it stays put."""
    graph = {
        "1": _loader(),
        "2": {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["1", 0]}},
        "3": {"class_type": "SaveImage", "inputs": {"images": ["2", 0]}},
        "4": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"image1": ["1", 0]},
        },
    }
    fan_out_picture_input(graph, [("1", _target())], [10], OBJECT_INFO)

    assert "2_pic1" not in graph and "3_pic1" not in graph
    assert graph["3"]["inputs"] == {"images": ["2", 0]}
    assert _links_of(graph, "4") == {"image1": "1", "image2": "1_pic1"}


def test_the_built_in_krea_scene_steps_each_edge_from_its_own_number():
    """Krea: ``image1`` on the encoder, ``images.image0`` on ReferenceMultiLatent.

    The autogrow edge reaches image0..image99, so 99 more; the encoder's three
    fixed slots run out after two. Picture 3 onward reaches the autogrow only.
    """
    graph = json.loads((BUILT_IN / "Krea 2 Scene (PixlStash).json").read_text())
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 99

    fan_out_picture_input(graph, [("1", _target())], [10, 11, 12], OBJECT_INFO)

    images = {k: v for k, v in _links_of(graph, "6").items() if k.startswith("image")}
    assert images == {"image1": "1", "image2": "1_pic1", "image3": "1_pic2"}
    autogrow = {
        k: v for k, v in _links_of(graph, "7").items() if k.startswith("images.")
    }
    assert autogrow == {
        "images.image0": "1",
        "images.image1": "1_pic1",
        "images.image2": "1_pic2",
        "images.image3": "1_pic3",
    }
    assert picture_tag(graph, ["1"]) == "picture {n}"


def test_the_built_in_minimax_scene_takes_98_more_pictures_with_its_tag():
    graph = json.loads(
        (BUILT_IN / "MiniMax H3 Image Scene (PixlStash).json").read_text()
    )
    assert fan_out_capacity(graph, ["1"], OBJECT_INFO) == 98
    assert picture_tag(graph, ["1"]) == "<Picture {n}>"


def test_every_node_on_a_two_node_chain_reads_its_own_upstream():
    """loader -> resize -> resize -> encoder: the second resize's clone reads the
    first's clone, not the loader's, so each picture's chain stays its own."""
    graph = {
        "1": _loader(),
        "2": {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["1", 0]}},
        "3": {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["2", 0]}},
        "4": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"image1": ["3", 0]},
        },
    }

    fan_out_picture_input(graph, [("1", _target())], [10, 11], OBJECT_INFO)

    assert graph["2_pic2"]["inputs"]["image"] == ["1_pic2", 0]
    assert graph["3_pic2"]["inputs"]["image"] == ["2_pic2", 0]
    assert _links_of(graph, "4") == {
        "image1": "3",
        "image2": "3_pic1",
        "image3": "3_pic2",
    }


# --- the Studio's collage, canvas crop and canvas size ----------------------


@pytest.mark.parametrize(
    "size, aspect, crop",
    [
        ((1000, 1000), "16:9", (1000, 562, 0, 219)),
        ((1920, 1080), "1:1", (1080, 1080, 420, 0)),
        ((1600, 900), "16:9", (1600, 900, 0, 0)),
        ((1000, 2000), "16:9", (1000, 562, 0, 719)),
    ],
)
def test_an_aspect_crop_is_the_largest_centred_crop_and_only_trims(size, aspect, crop):
    assert aspect_crop(size, aspect) == crop


@pytest.mark.parametrize(
    "stored, orientation, shown",
    [((4000, 3000), 1, (4000, 3000))]
    + [((4000, 3000), turned, (3000, 4000)) for turned in (5, 6, 7, 8)],
)
def test_a_stored_size_is_turned_by_its_exif_orientation(stored, orientation, shown):
    assert shown_size(*stored, orientation, "JPEG") == shown
    assert shown_size(None, 3000, 1, "JPEG") is None


def test_an_inserted_crop_takes_the_image_links_and_not_the_mask():
    """Every IMAGE reader of the loader reads the crop; a mask read does not move."""
    graph = {
        "1": _loader(),
        "2": {"class_type": "ImageScale", "inputs": {"image": ["1", 0]}},
        "3": {"class_type": "SomeMaskConsumer", "inputs": {"mask": ["1", 1]}},
    }
    insert_crop(graph, "1", (500, 500, 250, 0), "1_canvas")

    assert graph["1_canvas"]["inputs"] == {
        "image": ["1", 0],
        "width": 500,
        "height": 500,
        "x": 250,
        "y": 0,
    }
    assert graph["2"]["inputs"]["image"] == ["1_canvas", 0]
    assert graph["3"]["inputs"]["mask"] == ["1", 1]


def test_a_collage_id_already_in_the_graph_is_refused_before_anything_is_wired():
    graph = {"1": _loader(), "composition": {"class_type": "Other", "inputs": {}}}
    before = copy.deepcopy(graph)
    with pytest.raises(ValueError, match="already a node"):
        build_collage(
            graph,
            base=("1", 0),
            loader_id="1",
            target=_target(),
            pictures=[(50, [0.1, 0.2, 0.3, 0.4])],
            size=(1000, 800),
            collage_id="composition",
        )
    assert graph == before


def test_a_collage_pastes_each_picture_scaled_into_its_box_in_order():
    graph = {"1": _loader()}
    fed = build_collage(
        graph,
        base=("1", 0),
        loader_id="1",
        target=_target(),
        pictures=[(50, [0.1, 0.2, 0.3, 0.4]), (60, [0.5, 0.5, 0.25, 0.25])],
        size=(1000, 800),
        collage_id="composition",
    )

    assert fed == [
        (50, {"path": ["1_composition1", "inputs", "image"], "template": None}),
        (60, {"path": ["1_composition2", "inputs", "image"], "template": None}),
    ]
    assert graph["scale_composition1"]["inputs"] == {
        "image": ["1_composition1", 0],
        "upscale_method": "lanczos",
        "width": 300,
        "height": 320,
        "crop": "center",
    }
    assert graph["paste_composition1"]["inputs"] == {
        "destination": ["1", 0],
        "source": ["scale_composition1", 0],
        "x": 100,
        "y": 160,
        "resize_source": False,
    }
    assert graph["composition"]["class_type"] == "ImageCompositeMasked"
    assert graph["composition"]["inputs"] == {
        "destination": ["paste_composition1", 0],
        "source": ["scale_composition2", 0],
        "x": 500,
        "y": 400,
        "resize_source": False,
    }


def test_a_small_box_is_pasted_larger_around_its_centre_keeping_its_shape():
    # A wine glass's box on a 2560 x 1440 frame: 127 x 112 px, under 6% of
    # the width (153.6 px) on its short side, grows by 153.6 / 112.
    x, y, w, h = cut_out_box([0.62, 0.55, 127 / 2560, 112 / 1440], (2560, 1440))
    assert (w, h) == (174, 154)
    assert abs((x + w / 2) - (0.62 * 2560 + 63.5)) <= 1
    assert abs((y + h / 2) - (0.55 * 1440 + 56)) <= 1
    # A box big enough already is pasted as drawn.
    assert cut_out_box([0.1, 0.2, 0.3, 0.4], (1000, 800)) == (100, 160, 300, 320)
    # A small box in a corner grows but stays in the frame.
    assert cut_out_box([0.99, 0.99, 0.01, 0.01], (1000, 800)) == (925, 740, 75, 60)


def test_a_grown_box_at_the_frame_edge_keeps_its_shape():
    # A 200 x 10 px strip of a 2560 x 1440 frame (20:1) grows to the full
    # width and keeps its 20:1 shape, rather than stretching to 12.5:1.
    x, y, w, h = cut_out_box([0.5, 0.5, 200 / 2560, 10 / 1440], (2560, 1440))
    assert (x, w, h) == (0, 2560, 128)
    assert y == 661


def test_a_collage_pastes_a_small_box_at_the_minimum():
    graph = {"1": _loader()}
    build_collage(
        graph,
        base=("1", 0),
        loader_id="1",
        target=_target(),
        pictures=[(70, [0.5, 0.5, 0.02, 0.02])],
        size=(1000, 800),
        collage_id="composition",
    )
    scale = graph["scale_composition1"]["inputs"]
    # 20 x 16 px grows 3.75-fold to 60 px on its short side, keeping its shape.
    assert (scale["width"], scale["height"]) == (75, 60)
    assert (
        graph["composition"]["inputs"]["x"],
        graph["composition"]["inputs"]["y"],
    ) == (472, 378)


def test_a_person_is_a_grey_figure_of_exactly_their_box_and_no_picture():
    """A person's entry (no picture) is a grey figure filling their box, never
    grown like a small cut-out, since its size is the person's; nothing is
    cloned or fed for it."""
    graph = {"1": _loader()}
    fed = build_collage(
        graph,
        base=("1", 0),
        loader_id="1",
        target=_target(),
        pictures=[(None, [0.5, 0.25, 0.02, 0.5]), (70, [0.1, 0.1, 0.2, 0.2])],
        size=(1000, 800),
        collage_id="composition",
    )
    assert [picture_id for picture_id, _target_ in fed] == [70]
    paste = graph["paste_composition1"]["inputs"]
    assert (paste["x"], paste["y"]) == (500, 200)
    grey = graph[paste["source"][0]]
    assert grey["class_type"] == "EmptyImage"
    # 20 x 400 px exactly: a 0.02-wide box is not grown to the minimum.
    assert (grey["inputs"]["width"], grey["inputs"]["height"]) == (20, 400)
    assert grey["inputs"]["color"] == FIGURE_GREY
    assert graph[paste["mask"][0]]["class_type"] == "MaskComposite"
    assert not [
        k for k in graph if k.startswith("1_composition") and k != "1_composition2"
    ]


def test_a_figure_stands_in_a_tall_box_and_lies_in_a_wide_one():
    standing = figure_pieces(100, 400)
    head = standing[0]
    # The head at the top, the legs reaching the bottom, all inside the box.
    assert head[1] == 0 and head[0] > 0
    assert max(y + h for _x, y, _w, h in standing) == 400
    assert all(x >= 0 and x + w <= 100 for x, _y, w, _h in standing)
    lying = figure_pieces(400, 100)
    head = lying[0]
    # Turned a quarter: the head at the left, the feet at the right edge.
    assert head[0] == 0 and head[1] > 0
    assert max(x + w for x, _y, w, _h in lying) == 400
    assert all(y >= 0 and y + h <= 100 for _x, y, _w, h in lying)


def test_the_built_in_krea_canvas_is_its_model_s_area_and_takes_a_new_size():
    """2.36 MP, the 1536 x 1536 area Krea 2 BBOX's card gives: at 1 MP its
    shots came out waxy. The references stay at 1 MP."""
    graph = json.loads((BUILT_IN / "Krea 2 Scene (PixlStash).json").read_text())
    assert canvas_megapixels(graph) == 2.36
    set_canvas_megapixels(graph, 4)
    assert graph["canvas_scale"]["inputs"]["megapixels"] == 4.0
    assert graph["7"]["inputs"]["resolution.megapixels"] == 1.0


def test_a_canvas_sized_by_the_newer_resize_is_read_and_set():
    """ResizeImageMaskNode keeps the number inside its "scale total pixels"."""
    graph = {
        "1": _loader(),
        "2": {
            "class_type": "ResizeImageMaskNode",
            "inputs": {
                "input": ["1", 0],
                "resize_type": "scale total pixels",
                "resize_type.megapixels": 1.6,
            },
        },
        "3": {"class_type": "GetImageSize", "inputs": {"image": ["2", 0]}},
    }
    assert canvas_megapixels(graph) == 1.6
    set_canvas_megapixels(graph, 4)
    assert graph["2"]["inputs"] == {
        "input": ["1", 0],
        "resize_type": "scale total pixels",
        "resize_type.megapixels": 4.0,
    }


def test_a_newer_resize_to_fixed_sides_is_no_canvas_in_megapixels():
    """It has no megapixels to set, so the run leaves it as the workflow's."""
    graph = {
        "1": _loader(),
        "2": {
            "class_type": "ResizeImageMaskNode",
            "inputs": {
                "input": ["1", 0],
                "resize_type": "scale dimensions",
                "resize_type.width": 1024,
                "resize_type.height": 768,
            },
        },
        "3": {"class_type": "GetImageSize", "inputs": {"image": ["2", 0]}},
    }
    before = copy.deepcopy(graph)
    set_canvas_megapixels(graph, 4)
    assert canvas_megapixels(graph) is None
    assert graph == before


def test_the_built_in_minimax_canvas_is_sixteen_megapixels():
    graph = json.loads(
        (BUILT_IN / "MiniMax H3 Image Scene (PixlStash).json").read_text()
    )
    assert canvas_megapixels(graph) == 16.0


def test_the_built_in_krea_canvas_is_not_cloned_with_a_picture():
    """The canvas reads picture 1 but feeds no numbered slot: no clone of it."""
    graph = json.loads((BUILT_IN / "Krea 2 Scene (PixlStash).json").read_text())
    fan_out_picture_input(graph, [("1", _target())], [10, 11], OBJECT_INFO)

    assert not [k for k in graph if k.startswith("canvas") and "_pic" in k]
    assert graph["canvas_latent"]["inputs"]["width"] == ["canvas_size", 0]
    assert graph["15"]["inputs"]["latent_image"] == ["canvas_latent", 0]
