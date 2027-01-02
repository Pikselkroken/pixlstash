"""Converting ComfyUI's **editor** graph into the API prompt it executes.

The property under test throughout is not "it converts" but **"it is exact or
it refuses"**. A near-miss here is the worst outcome available: the graph runs,
ComfyUI accepts it, and it makes a different picture than the one the reader
asked to make again. So every refusal case below is a case where a plausible
guess exists and is deliberately not made.

Measured separately, before #2043, against the 15 editor/API workflow pairs
shipped by comfyui-multigpu: 8 converted, 8 byte-identical to the API half, 0
wrong, 7 refused. The refusals are node packs the machine did not have installed, the
deprecated ``PrimitiveNode`` (resolved since #2043), and two classes whose
widget arrays this does not account for - each named in the report rather than
papered over.
"""

import json
import time
from copy import deepcopy
from pathlib import Path

import pytest
from fastapi import HTTPException

from pixlstash.routes.comfyui import without_peoples_picks
from pixlstash.services.comfyui_editor_graph import (
    _depths,
    cloud_document,
    editor_graph,
    put_back,
    with_own_ids,
)
from pixlstash.services.comfyui_ui_graph import convert_ui_graph_to_api, is_ui_graph
from pixlstash.services.workflow_hash import SECRET_FIELD_RE

# ``seed`` carries control_after_generate, so the editor draws a SECOND widget
# after it and ``widgets_values`` is one longer than the inputs that take a
# value. Getting that wrong shifts steps into cfg and cfg into sampler_name.
OBJECT_INFO = {
    "CheckpointLoaderSimple": {
        "input": {"required": {"ckpt_name": [["sd_xl_base_1.0.safetensors"], {}]}},
        "input_order": {"required": ["ckpt_name"]},
    },
    "CLIPTextEncode": {
        "input": {
            "required": {
                "text": ["STRING", {"multiline": True}],
                "clip": ["CLIP", {}],
            }
        },
        "input_order": {"required": ["text", "clip"]},
    },
    "KSampler": {
        "input": {
            "required": {
                "model": ["MODEL", {}],
                "seed": ["INT", {"control_after_generate": True}],
                "steps": ["INT", {}],
                "cfg": ["FLOAT", {}],
                "positive": ["CONDITIONING", {}],
                "negative": ["CONDITIONING", {}],
            }
        },
        "input_order": {
            "required": ["model", "seed", "steps", "cfg", "positive", "negative"]
        },
    },
    "SaveImage": {
        "input": {
            "required": {
                "images": ["IMAGE", {}],
                "filename_prefix": ["STRING", {}],
            }
        },
        "input_order": {"required": ["images", "filename_prefix"]},
    },
    "VAEDecode": {
        "input": {"required": {"samples": ["LATENT", {}], "vae": ["VAE", {}]}},
        "input_order": {"required": ["samples", "vae"]},
    },
    # The upload button is a widget of its own in the editor and no input at
    # all in the API graph - the same shape as control_after_generate, and the
    # commonest i2i node there is.
    "LoadImage": {
        "input": {"required": {"image": [["a.png", "b.png"], {"image_upload": True}]}},
        "input_order": {"required": ["image"]},
    },
    # `forceInput` is "this one is a socket even though its type could be typed
    # in", so it takes no slot in the widget array.
    "CLIPTextEncodeForced": {
        "input": {
            "required": {
                "text": ["STRING", {"forceInput": True}],
                "weight": ["FLOAT", {}],
            }
        },
        "input_order": {"required": ["text", "weight"]},
    },
    # No `input_order`: the declaration order of the dict is the fallback, and
    # a refusal here would refuse every ComfyUI that does not publish one.
    "UnorderedLoader": {
        "input": {"required": {"first": ["STRING", {}], "second": ["INT", {}]}}
    },
}


def _node(node_id, node_type, *, inputs=None, outputs=None, widgets=None, mode=0):
    return {
        "id": node_id,
        "type": node_type,
        "mode": mode,
        "inputs": inputs or [],
        "outputs": outputs or [],
        "widgets_values": [] if widgets is None else widgets,
    }


def _graph(nodes, links):
    return {"nodes": nodes, "links": links, "last_node_id": 99, "last_link_id": 99}


@pytest.fixture
def simple_editor_graph():
    """Loader → encoder → sampler → SaveImage, wired as the editor writes it."""
    return _graph(
        [
            _node(
                4,
                "CheckpointLoaderSimple",
                outputs=[{"name": "MODEL", "type": "MODEL", "links": [1]}],
                widgets=["sd_xl_base_1.0.safetensors"],
            ),
            _node(
                6,
                "CLIPTextEncode",
                inputs=[{"name": "clip", "type": "CLIP", "link": None}],
                outputs=[
                    {"name": "CONDITIONING", "type": "CONDITIONING", "links": [2]}
                ],
                widgets=["a cat in a hat"],
            ),
            _node(
                3,
                "KSampler",
                inputs=[
                    {"name": "model", "type": "MODEL", "link": 1},
                    {"name": "positive", "type": "CONDITIONING", "link": 2},
                ],
                outputs=[{"name": "LATENT", "type": "LATENT", "links": [3]}],
                widgets=[424242, "randomize", 20, 7.5],
            ),
            _node(
                9,
                "SaveImage",
                inputs=[{"name": "images", "type": "IMAGE", "link": 3}],
                widgets=["ComfyUI"],
            ),
        ],
        [
            [1, 4, 0, 3, 0, "MODEL"],
            [2, 6, 0, 3, 1, "CONDITIONING"],
            [3, 3, 0, 9, 0, "IMAGE"],
        ],
    )


class TestItConvertsExactly:
    def test_widget_values_land_on_the_inputs_they_belong_to(self, simple_editor_graph):
        prompt, problems = convert_ui_graph_to_api(simple_editor_graph, OBJECT_INFO)
        assert problems == []
        assert prompt["3"]["class_type"] == "KSampler"
        # The whole point: "randomize" is the control-after-generate widget, so
        # steps is 20 and cfg is 7.5 - not "randomize" and 20.
        assert prompt["3"]["inputs"]["seed"] == 424242
        assert prompt["3"]["inputs"]["steps"] == 20
        assert prompt["3"]["inputs"]["cfg"] == 7.5
        assert prompt["6"]["inputs"]["text"] == "a cat in a hat"
        assert prompt["4"]["inputs"]["ckpt_name"] == "sd_xl_base_1.0.safetensors"
        assert prompt["9"]["inputs"]["filename_prefix"] == "ComfyUI"

    def test_links_become_node_and_slot_references(self, simple_editor_graph):
        prompt, _ = convert_ui_graph_to_api(simple_editor_graph, OBJECT_INFO)
        assert prompt["3"]["inputs"]["model"] == ["4", 0]
        assert prompt["3"]["inputs"]["positive"] == ["6", 0]
        assert prompt["9"]["inputs"]["images"] == ["3", 0]

    def test_a_socket_the_file_never_wired_is_simply_absent(self, simple_editor_graph):
        """Drawn and unwired, and `negative` has no socket at all.

        **`clip` here is a REQUIRED input, and that is deliberate.** An input
        the file never wired is rebuilt faithfully by leaving it out - the file
        really does say nothing feeds it - so refusing would refuse an exact
        rebuild. That is the opposite of a required input wired to a MUTED
        node, which the file says IS fed and the rebuild cannot reproduce; that
        one is refused by name. ComfyUI rejects this graph with a per-node
        error naming the socket, which is a better message than any this could
        invent. An earlier name for this test said "optional", which the
        fixture never was.
        """
        prompt, _ = convert_ui_graph_to_api(simple_editor_graph, OBJECT_INFO)
        assert "clip" not in prompt["6"]["inputs"]
        assert "negative" not in prompt["3"]["inputs"]

    def test_widget_values_keyed_by_name_need_no_positional_accounting(self):
        """The newer editor saves a dict, which cannot shift."""
        graph = _graph(
            [
                _node(
                    3,
                    "KSampler",
                    widgets={"seed": 7, "steps": 30, "cfg": 4.0},
                )
            ],
            [],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert prompt["3"]["inputs"] == {"seed": 7, "steps": 30, "cfg": 4.0}

    def test_a_reroute_resolves_to_whatever_feeds_it(self):
        """`Reroute` is drawn furniture with no class on the server."""
        graph = _graph(
            [
                _node(
                    4,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [1]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    5,
                    "Reroute",
                    inputs=[{"name": "", "type": "*", "link": 1}],
                    outputs=[{"name": "", "type": "MODEL", "links": [2]}],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 2}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [[1, 4, 0, 5, 0, "MODEL"], [2, 5, 0, 3, 0, "MODEL"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert "5" not in prompt, "the reroute is not a node ComfyUI would run"
        assert prompt["3"]["inputs"]["model"] == ["4", 0]

    def test_a_bypassed_node_hands_the_matching_input_straight_on(self):
        """Mode 4 is bypass: the node does not run and its wire passes through.

        **The OUTPUT's type picks which input is passed through**, which is the
        whole difficulty: the node below is bypassed with two live inputs of
        different types, and only one of them is what the sampler asked for.
        A converter that took "the first connected input" would wire the
        sampler's MODEL socket to a CLIP producer and report an exact rebuild.
        """
        graph = _graph(
            [
                _node(
                    4,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [1]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    41,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "CLIP", "type": "CLIP", "links": [4]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    7,
                    "LoraStub",
                    mode=4,
                    inputs=[
                        # CLIP first on purpose: position must not decide it.
                        {"name": "clip", "type": "CLIP", "link": 4},
                        {"name": "model", "type": "MODEL", "link": 1},
                    ],
                    outputs=[
                        {"name": "MODEL", "type": "MODEL", "links": [2]},
                        {"name": "CLIP", "type": "CLIP", "links": []},
                    ],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 2}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [
                [1, 4, 0, 7, 1, "MODEL"],
                [4, 41, 0, 7, 0, "CLIP"],
                [2, 7, 0, 3, 0, "MODEL"],
            ],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert "7" not in prompt
        assert prompt["3"]["inputs"]["model"] == ["4", 0], (
            "the sampler must be wired to the MODEL producer, not the CLIP one"
        )

    def test_a_bypass_splices_the_input_on_the_slot_being_read(self):
        """ComfyUI's rule, so the rebuild and the topology key pick one wire.

        Two MODEL inputs and the sampler reads the SECOND output: ComfyUI
        passes the second input through. "The first connected input of the
        right type" wires the other model and reports an exact rebuild (#1440).
        """
        graph = _graph(
            [
                _node(
                    4,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [1]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    42,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [5]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    7,
                    "LoraStub",
                    mode=4,
                    inputs=[
                        {"name": "model_a", "type": "MODEL", "link": 1},
                        {"name": "model_b", "type": "MODEL", "link": 5},
                    ],
                    outputs=[
                        {"name": "MODEL_A", "type": "MODEL", "links": []},
                        {"name": "MODEL_B", "type": "MODEL", "links": [2]},
                    ],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 2}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [
                [1, 4, 0, 7, 0, "MODEL"],
                [5, 42, 0, 7, 1, "MODEL"],
                [2, 7, 1, 3, 0, "MODEL"],
            ],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert prompt["3"]["inputs"]["model"] == ["42", 0]

    def test_a_wired_widget_input_still_holds_its_slot_in_the_array(self):
        """The rule most likely to shift a whole node's values.

        The editor keeps the last typed value behind a socket that has been
        wired up, so the array still carries it. Counting it as consumed is
        what keeps `weight` reading 0.5 rather than the leftover text.
        """
        graph = _graph(
            [
                _node(
                    6,
                    "CLIPTextEncode",
                    outputs=[{"name": "COND", "type": "STRING", "links": [1]}],
                    widgets=["feeds the socket"],
                ),
                _node(
                    8,
                    "CLIPTextEncodeForced",
                    inputs=[{"name": "text", "type": "STRING", "link": 1}],
                    widgets=[0.5],
                ),
            ],
            [[1, 6, 0, 8, 0, "STRING"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        # `text` is forceInput, so it takes NO slot and `weight` reads the
        # first and only value.
        assert prompt["8"]["inputs"] == {"text": ["6", 0], "weight": 0.5}

    def test_a_multi_type_input_takes_the_slot_of_its_widget_type(self):
        """A V3 multi-type input names the widget it draws in `widgetType`.

        `LTXVEmptyLatentAudio` declares `frame_rate` as `"FLOAT,INT"`, which is
        no widget type, and the editor draws a FLOAT box for it all the same.
        Read as a socket, `frame_rate` took no slot and every LTX-2 template
        was refused with three values for two inputs.
        """
        object_info = {
            "LTXVEmptyLatentAudio": {
                "input": {
                    "required": {
                        "frames_number": ["INT", {}],
                        "frame_rate": ["FLOAT,INT", {"widgetType": "FLOAT"}],
                        "batch_size": ["INT", {}],
                        "audio_vae": ["VAE", {}],
                    }
                },
                "input_order": {
                    "required": [
                        "frames_number",
                        "frame_rate",
                        "batch_size",
                        "audio_vae",
                    ]
                },
            }
        }
        graph = _graph([_node(5, "LTXVEmptyLatentAudio", widgets=[97, 25, 1])], [])
        prompt, problems = convert_ui_graph_to_api(graph, object_info)
        assert problems == []
        assert prompt["5"]["inputs"] == {
            "frames_number": 97,
            "frame_rate": 25,
            "batch_size": 1,
        }

    def test_a_custom_widget_type_keeps_its_slot(self):
        """`CameraAngle`'s `view` is a STRING the editor draws as its own widget.

        `widgetType` there names a frontend widget, not a value type, so the
        input is still the STRING widget it declares and takes its slot.
        """
        object_info = {
            "CameraAngle": {
                "input": {
                    "required": {
                        "view": ["STRING", {"widgetType": "CAMERA_ANGLE_VIEW"}],
                        "zoom": ["FLOAT", {}],
                    }
                },
                "input_order": {"required": ["view", "zoom"]},
            }
        }
        graph = _graph([_node(5, "CameraAngle", widgets=["front", 1.5])], [])
        prompt, problems = convert_ui_graph_to_api(graph, object_info)
        assert problems == []
        assert prompt["5"]["inputs"] == {"view": "front", "zoom": 1.5}

    def test_a_wired_WIDGET_input_keeps_the_slot_it_left_behind(self):
        """The rule the whole positional read turns on.

        `text` is an ordinary STRING widget that the owner has since wired a
        socket into. The editor keeps the last typed value in the array behind
        that socket, so the array is `["leftover", 0.7]` and `weight` is the
        SECOND entry. A converter that skipped the slot would read `weight` as
        the string, and every later value in the node with it.
        """
        graph = _graph(
            [
                _node(
                    6,
                    "CLIPTextEncode",
                    outputs=[{"name": "OUT", "type": "STRING", "links": [1]}],
                    widgets=["feeds the socket"],
                ),
                _node(
                    9,
                    "WidgetThenWeight",
                    inputs=[{"name": "text", "type": "STRING", "link": 1}],
                    widgets=["leftover", 0.7],
                ),
            ],
            [[1, 6, 0, 9, 0, "STRING"]],
        )
        object_info = dict(OBJECT_INFO)
        object_info["WidgetThenWeight"] = {
            "input": {
                "required": {
                    "text": ["STRING", {"multiline": True}],
                    "weight": ["FLOAT", {}],
                }
            },
            "input_order": {"required": ["text", "weight"]},
        }
        prompt, problems = convert_ui_graph_to_api(graph, object_info)
        assert problems == []
        assert prompt["9"]["inputs"] == {"text": ["6", 0], "weight": 0.7}

    def test_an_upload_button_consumes_a_slot_the_api_graph_has_no_input_for(self):
        """LoadImage: `["picture.png", "image"]` is one input and one button."""
        graph = _graph([_node(10, "LoadImage", widgets=["a.png", "image"])], [])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert prompt["10"]["inputs"] == {"image": "a.png"}

    def test_a_class_that_publishes_no_input_order_uses_its_declaration_order(self):
        """A refusal here would refuse every ComfyUI that omits the field."""
        graph = _graph([_node(11, "UnorderedLoader", widgets=["hello", 3])], [])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert prompt["11"]["inputs"] == {"first": "hello", "second": 3}

    def test_an_optional_widget_takes_its_slot_after_every_required_one(self):
        """Required first, optional second - the order `/object_info` gives.

        The fixtures' only optional input was a link, so nothing exercised an
        optional WIDGET holding a position; getting that order wrong shifts a
        node exactly as a miscounted extra widget does.
        """
        object_info = dict(OBJECT_INFO)
        object_info["WithAnOptionalWidget"] = {
            "input": {
                "required": {"name": ["STRING", {}]},
                "optional": {"scale": ["FLOAT", {}]},
            },
            "input_order": {"required": ["name"], "optional": ["scale"]},
        }
        graph = _graph(
            [_node(12, "WithAnOptionalWidget", widgets=["a name", 0.75])], []
        )
        prompt, problems = convert_ui_graph_to_api(graph, object_info)
        assert problems == []
        assert prompt["12"]["inputs"] == {"name": "a name", "scale": 0.75}

    def test_a_bypassed_node_whose_only_wire_is_the_wrong_type_stops_it(self):
        """The guard `_chase_through`'s docstring exists to justify.

        One connected input, of a type the asked-for output does not carry.
        "First connected input" would splice it and report an exact rebuild.
        """
        graph = _graph(
            [
                _node(
                    41,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "CLIP", "type": "CLIP", "links": [4]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    7,
                    "LoraStub",
                    mode=4,
                    inputs=[{"name": "clip", "type": "CLIP", "link": 4}],
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [2]}],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 2}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [[4, 41, 0, 7, 0, "CLIP"], [2, 7, 0, 3, 0, "MODEL"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert problems == [
            "KSampler (node 3) has its 'model' input wired to something that "
            "does not run"
        ]

    def test_the_dict_spelling_of_a_link_is_read_too(self):
        graph = {
            "nodes": [
                _node(
                    4,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [1]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 1}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            "links": [{"id": 1, "origin_id": 4, "origin_slot": 0}],
        }
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert prompt["3"]["inputs"]["model"] == ["4", 0]

    def test_a_muted_node_on_an_OPTIONAL_input_is_left_alone(self):
        """Muting a branch off is an ordinary gesture; the editor submits it.

        The control for `test_a_muted_node_on_a_required_input_is_refused`
        below: refusing this one would refuse a workflow that runs.
        """
        graph = _graph(
            [
                _node(
                    6,
                    "CLIPTextEncode",
                    mode=2,
                    outputs=[{"name": "COND", "type": "COND", "links": [1]}],
                    widgets=["off"],
                ),
                _node(
                    12,
                    "OptionalTaker",
                    inputs=[{"name": "extra", "type": "COND", "link": 1}],
                    widgets=[],
                ),
            ],
            [[1, 6, 0, 12, 0, "COND"]],
        )
        object_info = dict(OBJECT_INFO)
        object_info["OptionalTaker"] = {
            "input": {"optional": {"extra": ["COND", {}]}},
            "input_order": {"optional": ["extra"]},
        }
        prompt, problems = convert_ui_graph_to_api(graph, object_info)
        assert problems == []
        assert prompt["12"]["inputs"] == {}
        assert "6" not in prompt

    def test_a_getnode_fetches_what_its_setnode_was_given(self):
        """KJNodes `SetNode`/`GetNode` are a wire drawn in two halves.

        A `GetNode` has no input of its own, so the ordinary chase finds
        nothing and the sampler below would be left with no model at all. The
        editor pairs them by the name in their widget, and so does this.
        """
        graph = _graph(
            [
                _node(
                    4,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [1]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    20,
                    "SetNode",
                    inputs=[{"name": "MODEL", "type": "MODEL", "link": 1}],
                    outputs=[],
                    widgets=["the_model"],
                ),
                _node(
                    21,
                    "GetNode",
                    inputs=[],
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [2]}],
                    widgets=["the_model"],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 2}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [[1, 4, 0, 20, 0, "MODEL"], [2, 21, 0, 3, 0, "MODEL"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        # Neither half is a node ComfyUI would run.
        assert set(prompt) == {"4", "3"}
        assert prompt["3"]["inputs"]["model"] == ["4", 0]

    def test_a_getnode_that_pairs_with_nothing_stops_it(self):
        """Not "drop the edge": that is a graph with no model, run anyway."""
        graph = _graph(
            [
                _node(
                    21,
                    "GetNode",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [2]}],
                    widgets=["never_set"],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 2}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [[2, 21, 0, 3, 0, "MODEL"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert (
            "fetches 'never_set', which this editor graph files under 0"
            in (problems[0])
        )

    def test_a_setnode_with_nothing_wired_into_it_stops_it(self):
        """The name pairs, and there is still nothing behind it.

        Separate from the unpaired case: here the `SetNode` exists and is
        unique, so a converter that stopped at "one match" would go on to
        resolve an empty input list to nothing and drop the edge in silence.
        """
        graph = _graph(
            [
                _node(20, "SetNode", inputs=[], outputs=[], widgets=["the_model"]),
                _node(
                    21,
                    "GetNode",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [2]}],
                    widgets=["the_model"],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 2}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [[2, 21, 0, 3, 0, "MODEL"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert (
            "the node filing 'the_model' has 0 wires into it, so there is no "
            "one thing to fetch" in problems
        )

    def test_two_setnodes_under_one_name_stop_it(self):
        """First-wins would pick one of two wires and report an exact rebuild."""
        graph = _graph(
            [
                _node(
                    4,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [1]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    41,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [3]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    20,
                    "SetNode",
                    inputs=[{"name": "MODEL", "type": "MODEL", "link": 1}],
                    widgets=["the_model"],
                ),
                _node(
                    22,
                    "SetNode",
                    inputs=[{"name": "MODEL", "type": "MODEL", "link": 3}],
                    widgets=["the_model"],
                ),
                _node(
                    21,
                    "GetNode",
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [2]}],
                    widgets=["the_model"],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 2}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [
                [1, 4, 0, 20, 0, "MODEL"],
                [3, 41, 0, 22, 0, "MODEL"],
                [2, 21, 0, 3, 0, "MODEL"],
            ],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert "files under 2 matching nodes" in problems[0]

    def test_editor_annotations_are_dropped_rather_than_refused(self):
        graph = _graph(
            [
                _node(1, "MarkdownNote", widgets=["read me"]),
                _node(
                    4,
                    "CheckpointLoaderSimple",
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
            ],
            [],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert set(prompt) == {"4"}


class TestItRefusesRatherThanGuesses:
    def test_a_class_this_comfyui_does_not_have_stops_the_whole_conversion(self):
        """Not "convert the rest": a graph missing a node is a different graph."""
        graph = _graph(
            [
                _node(1, "SomeCustomPackNode", widgets=[1]),
                _node(
                    4,
                    "CheckpointLoaderSimple",
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
            ],
            [],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert problems == ["this ComfyUI has no node class 'SomeCustomPackNode'"]

    def test_a_value_of_the_wrong_type_stops_it_where_it_lands(self):
        """The check the arithmetic one cannot make.

        A pack that DROPS one widget and ADDS another leaves the count
        unchanged, so counting alone converts clean and every value after the
        change lands on the wrong input. Here the string reaches `steps`, which
        takes an INT, and that is caught at the slot rather than at the total.
        """
        graph = _graph(
            [_node(3, "KSampler", widgets=[1, "fixed", "extra", 20, 7.5])], []
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert problems == [
            "KSampler (node 3) has a text of 5 characters where its 'steps' input takes a "
            "INT, so its widget values do not line up with the node this "
            "ComfyUI has"
        ]

    def test_an_unexplained_widget_value_stops_it(self):
        """One value too many means every later value in the node is suspect.

        Every value here is of a type its input could hold, so the total is
        the only thing left to notice - which is why both checks exist.
        """
        graph = _graph([_node(3, "KSampler", widgets=[1, "fixed", 20, 7.5, 99])], [])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert problems == [
            "KSampler (node 3) carries 5 widget values, and its inputs account for 4"
        ]

    def test_a_same_type_swap_is_the_residual_this_cannot_catch(self):
        """Stated as a test so the limit is written down, not implied.

        `steps` and a hypothetical second INT trading places keeps the count
        and every type, and a positional array carries no names to tell them
        apart. Nothing here claims otherwise.
        """
        graph = _graph([_node(3, "KSampler", widgets=[1, "fixed", 7, 20.0])], [])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        # Read as declared, which is all the file allows.
        assert prompt["3"]["inputs"]["steps"] == 7
        assert prompt["3"]["inputs"]["cfg"] == 20.0

    def test_it_refuses_without_object_info(self):
        """ComfyUI unreachable is a refusal, not a licence to guess the order."""
        prompt, problems = convert_ui_graph_to_api(_graph([], []), None)
        assert prompt is None
        assert problems == ["PixlStash does not know which nodes ComfyUI has"]

    def test_an_api_graph_is_not_an_editor_graph(self):
        prompt, problems = convert_ui_graph_to_api(
            {"3": {"class_type": "KSampler", "inputs": {}}}, OBJECT_INFO
        )
        assert prompt is None
        assert problems == ["this is not a ComfyUI editor graph"]

    def test_the_class_is_the_node_type_and_never_a_litegraph_property(self):
        """`Node name for S&R` is attacker-authorable, so it is never read.

        The severe case: the editor graph is file metadata, the workflow box
        the owner reads shows `type`, and `class_type` is what gets submitted.
        If they could differ, a crafted picture would show one node and run
        another on the owner's ComfyUI.
        """
        node = _node(
            4, "CheckpointLoaderSimple", widgets=["sd_xl_base_1.0.safetensors"]
        )
        node["properties"] = {"Node name for S&R": "SomeOtherLoader"}
        prompt, problems = convert_ui_graph_to_api(_graph([node], []), OBJECT_INFO)
        assert problems == []
        assert prompt["4"]["class_type"] == "CheckpointLoaderSimple"

    def test_two_nodes_sharing_an_id_stop_it(self):
        """Keying by id would drop one and call the smaller graph exact."""
        graph = _graph(
            [
                _node(
                    4, "CheckpointLoaderSimple", widgets=["sd_xl_base_1.0.safetensors"]
                ),
                _node(4, "CLIPTextEncode", widgets=["a cat"]),
            ],
            [],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert problems == ["two nodes in this editor graph share the id 4"]

    def test_a_bypassed_node_that_does_not_say_what_it_carries_stops_it(self):
        """With no output type there is nothing to match, so nothing is picked.

        The inverse of `test_a_bypassed_node_hands_the_matching_input_straight_on`:
        the same two producers, and an `outputs` array the file does not carry.
        Taking the first connected input here is how the sampler's MODEL socket
        ends up on a CLIP producer.
        """
        graph = _graph(
            [
                _node(
                    41,
                    "CheckpointLoaderSimple",
                    outputs=[{"name": "CLIP", "type": "CLIP", "links": [4]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    7,
                    "LoraStub",
                    mode=4,
                    inputs=[{"name": "clip", "type": "CLIP", "link": 4}],
                    outputs=[],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 2}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [[4, 41, 0, 7, 0, "CLIP"], [2, 7, 0, 3, 0, "MODEL"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert "is bypassed and does not say what its output carries" in problems[0]

    def test_a_muted_node_on_a_required_input_is_refused(self):
        """ComfyUI would take this graph and reject it; saying so now is the
        same answer sooner, with the node named."""
        graph = _graph(
            [
                _node(
                    4,
                    "CheckpointLoaderSimple",
                    mode=2,
                    outputs=[{"name": "MODEL", "type": "MODEL", "links": [1]}],
                    widgets=["sd_xl_base_1.0.safetensors"],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 1}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [[1, 4, 0, 3, 0, "MODEL"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert problems == [
            "KSampler (node 3) has its 'model' input wired to something that "
            "does not run"
        ]

    def test_a_widget_value_keyed_by_a_name_the_node_does_not_have_stops_it(self):
        """The dict spelling gets the same accounting as the array.

        It cannot SHIFT, but a key this ComfyUI's version of the node does not
        declare still means the file and `/object_info` disagree - and the
        value would be dropped in silence.
        """
        graph = _graph(
            [
                _node(
                    3,
                    "KSampler",
                    widgets={"seed": 7, "steps": 30, "cfg": 4.0, "eta": 1},
                )
            ],
            [],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert problems == [
            "KSampler (node 3) carries a widget value for 'eta', which this "
            "ComfyUI's version of the node does not have"
        ]

    def test_a_widget_the_node_needs_and_the_dict_omits_stops_it(self):
        graph = _graph([_node(3, "KSampler", widgets={"seed": 7})], [])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert problems == [
            "KSampler (node 3) has no value for 'cfg', 'steps', which this "
            "ComfyUI's version of the node needs"
        ]

    def test_a_wire_that_runs_in_a_circle_stops_it(self):
        """Two reroutes feeding each other: the depth guard, not a hang."""
        graph = _graph(
            [
                _node(
                    50,
                    "Reroute",
                    inputs=[{"name": "", "type": "*", "link": 2}],
                    outputs=[{"name": "", "type": "MODEL", "links": [1]}],
                ),
                _node(
                    51,
                    "Reroute",
                    inputs=[{"name": "", "type": "*", "link": 1}],
                    outputs=[{"name": "", "type": "MODEL", "links": [2]}],
                ),
                _node(
                    3,
                    "KSampler",
                    inputs=[{"name": "model", "type": "MODEL", "link": 1}],
                    widgets=[1, "fixed", 20, 7.0],
                ),
            ],
            [[1, 50, 0, 3, 0, "MODEL"], [2, 51, 0, 50, 0, "MODEL"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert "a wire runs in a circle" in problems

    def test_a_graph_of_nothing_but_annotations_converts_to_nothing(self):
        graph = _graph([_node(1, "Note", widgets=["hello"])], [])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert problems == ["this editor graph has no nodes that would run"]


class TestIsUiGraph:
    def test_it_recognises_the_editor_serialisation(self, simple_editor_graph):
        assert is_ui_graph(simple_editor_graph) is True

    def test_it_rejects_an_api_graph_and_a_non_graph(self):
        assert is_ui_graph({"3": {"class_type": "KSampler"}}) is False
        assert is_ui_graph(None) is False
        assert is_ui_graph("{}") is False


def _node_id_a_list(graph, info):
    graph["nodes"][0]["id"] = [4]


def _inputs_a_number(graph, info):
    graph["nodes"][2]["inputs"] = 1


def _node_spec_a_string(graph, info):
    info["KSampler"] = "not a spec"


@pytest.mark.parametrize(
    "corrupt", [_node_id_a_list, _inputs_a_number, _node_spec_a_string]
)
def test_a_malformed_graph_is_refused_not_raised(simple_editor_graph, corrupt):
    """An imported file or a picture's chunk can hold any shape; Run must not 500."""
    info = {cls: dict(spec) for cls, spec in OBJECT_INFO.items()}
    corrupt(simple_editor_graph, info)
    assert convert_ui_graph_to_api(simple_editor_graph, info) == (
        None,
        ["this editor graph is malformed and cannot be read"],
    )


# ---------------------------------------------------------------------------
# Subgraphs: expanded into the graph, then converted as usual
# ---------------------------------------------------------------------------

SUBGRAPH = "8a6b5c4d-1e2f-4a3b-9c8d-7e6f5a4b3c2d"
INNER = "1b2c3d4e-5f6a-4b7c-8d9e-0f1a2b3c4d5e"

SUBGRAPH_OBJECT_INFO = {
    **OBJECT_INFO,
    "Scale": {
        "input": {"required": {"image": ["IMAGE", {}], "factor": ["FLOAT", {}]}},
        "input_order": {"required": ["image", "factor"]},
    },
    "FloatSource": {"input": {"required": {}}, "input_order": {"required": []}},
}


def _definition(definition_id=SUBGRAPH, *, inner_nodes=None, inner_links=None):
    """A Scale wrapped in a subgraph, in the shape ComfyUI writes one.

    Inside a definition links are objects and the two boundaries are nodes
    -10 (its inputs) and -20 (its outputs), matched to the instance BY NAME.
    """
    return {
        "id": definition_id,
        "inputs": [
            {"name": "image", "type": "IMAGE"},
            {"name": "factor", "type": "FLOAT"},
        ],
        "outputs": [{"name": "IMAGE", "type": "IMAGE"}],
        "nodes": inner_nodes
        or [
            _node(
                5,
                "Scale",
                inputs=[
                    {"name": "image", "type": "IMAGE", "link": 1},
                    {
                        "name": "factor",
                        "type": "FLOAT",
                        "link": 2,
                        "widget": {"name": "factor"},
                    },
                ],
                outputs=[{"name": "IMAGE", "type": "IMAGE", "links": [3]}],
                widgets=[1.5],
            )
        ],
        "links": inner_links
        or [
            {
                "id": 1,
                "origin_id": -10,
                "origin_slot": 0,
                "target_id": 5,
                "target_slot": 0,
                "type": "IMAGE",
            },
            {
                "id": 2,
                "origin_id": -10,
                "origin_slot": 1,
                "target_id": 5,
                "target_slot": 1,
                "type": "FLOAT",
            },
            {
                "id": 3,
                "origin_id": 5,
                "origin_slot": 0,
                "target_id": -20,
                "target_slot": 0,
                "type": "IMAGE",
            },
        ],
    }


def _subgraph_workflow(
    *, instance_values=None, factor_link=None, definitions=None, mode=0
):
    """LoadImage -> [subgraph: Scale] -> SaveImage."""
    nodes = [
        _node(
            1,
            "LoadImage",
            outputs=[{"name": "IMAGE", "type": "IMAGE", "links": [10]}],
            widgets=["a.png", "image"],
        ),
        {
            "id": 2,
            "type": SUBGRAPH,
            "mode": mode,
            # The instance lists its inputs in its own order, not the
            # definition's: matched by name, never by position.
            "inputs": [
                {
                    "name": "factor",
                    "type": "FLOAT",
                    "link": factor_link,
                    "widget": {"name": "factor"},
                },
                {"name": "image", "type": "IMAGE", "link": 10},
            ],
            "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [11]}],
            "widgets_values": [] if instance_values is None else instance_values,
        },
        _node(
            3,
            "SaveImage",
            inputs=[{"name": "images", "type": "IMAGE", "link": 11}],
            widgets=["out"],
        ),
    ]
    links = [[10, 1, 0, 2, 1, "IMAGE"], [11, 2, 0, 3, 0, "IMAGE"]]
    if factor_link is not None:
        nodes.append(
            _node(
                4,
                "FloatSource",
                outputs=[{"name": "FLOAT", "type": "FLOAT", "links": [factor_link]}],
            )
        )
        links.append([factor_link, 4, 0, 2, 0, "FLOAT"])
    graph = _graph(nodes, links)
    graph["definitions"] = {"subgraphs": definitions or [_definition()]}
    return graph


class TestSubgraphs:
    def test_an_instance_is_expanded_and_its_wires_cross_the_boundary(self):
        prompt, problems = convert_ui_graph_to_api(
            _subgraph_workflow(), SUBGRAPH_OBJECT_INFO
        )
        assert problems == []
        # Keyed the way ComfyUI's own export keys an inner node.
        assert prompt["2:5"]["class_type"] == "Scale"
        assert prompt["2:5"]["inputs"]["image"] == ["1", 0]
        assert prompt["3"]["inputs"]["images"] == ["2:5", 0]
        assert SUBGRAPH not in {node["class_type"] for node in prompt.values()}

    def test_with_no_value_of_its_own_the_inner_node_keeps_its_value(self):
        """A promoted widget's value is kept on the inner node."""
        prompt, problems = convert_ui_graph_to_api(
            _subgraph_workflow(), SUBGRAPH_OBJECT_INFO
        )
        assert problems == []
        assert prompt["2:5"]["inputs"]["factor"] == 1.5

    def test_the_instances_own_value_replaces_the_definitions(self):
        """One value per definition input that feeds a widget, in slot order."""
        prompt, problems = convert_ui_graph_to_api(
            _subgraph_workflow(instance_values=[3.0]), SUBGRAPH_OBJECT_INFO
        )
        assert problems == []
        assert prompt["2:5"]["inputs"]["factor"] == 3.0

    def test_a_wire_into_the_instance_wins_over_its_value(self):
        prompt, problems = convert_ui_graph_to_api(
            _subgraph_workflow(instance_values=[3.0], factor_link=12),
            SUBGRAPH_OBJECT_INFO,
        )
        assert problems == []
        assert prompt["2:5"]["inputs"]["factor"] == ["4", 0]

    def test_the_instances_value_fills_a_widget_its_inner_file_lacks(self):
        """An inner node saved before its widget existed takes the instance's value."""
        graph = _subgraph_workflow(instance_values=[3.0])
        graph["definitions"]["subgraphs"][0]["nodes"][0]["widgets_values"] = []
        prompt, problems = convert_ui_graph_to_api(graph, SUBGRAPH_OBJECT_INFO)
        assert problems == []
        assert prompt["2:5"]["inputs"]["factor"] == 3.0

    def test_the_instances_value_is_matched_by_the_input_name(self):
        """A widget named apart from its input still takes the instance's value."""
        graph = _subgraph_workflow(instance_values=[3.0])
        inner = graph["definitions"]["subgraphs"][0]["nodes"][0]
        inner["inputs"][1]["widget"] = {"name": "factor_widget"}
        prompt, problems = convert_ui_graph_to_api(graph, SUBGRAPH_OBJECT_INFO)
        assert problems == []
        assert prompt["2:5"]["inputs"]["factor"] == 3.0

    def test_an_instance_value_for_an_unnamed_input_is_refused(self):
        """Not dropped: the inner node's own value is not what was set."""
        graph = _subgraph_workflow(instance_values=[3.0])
        inner = graph["definitions"]["subgraphs"][0]["nodes"][0]["inputs"][1]
        # Still a widget input, so the instance's value reaches it; no name.
        del inner["name"]
        inner["widget"] = {"type": "FLOAT"}
        prompt, problems = convert_ui_graph_to_api(graph, SUBGRAPH_OBJECT_INFO)
        assert prompt is None
        assert any("unnamed input fed by a subgraph" in p for p in problems)

    def test_a_class_named_like_a_uuid_but_not_one_is_a_node(self):
        """Only the 8-4-4-4-12 hex shape is read as a missing subgraph."""
        lookalike = "abcdefgh-ijkl-mnop-qrst-uvwxyz012345"
        info = {
            **SUBGRAPH_OBJECT_INFO,
            lookalike: SUBGRAPH_OBJECT_INFO["SaveImage"],
        }
        graph = _subgraph_workflow()
        graph["nodes"][2]["type"] = lookalike
        prompt, problems = convert_ui_graph_to_api(graph, info)
        assert problems == []
        assert prompt["3"]["class_type"] == lookalike

    def test_a_slot_the_definition_does_not_declare_takes_no_unnamed_wire(self):
        """No name to match by is no match, not the first nameless input."""
        graph = _subgraph_workflow(factor_link=12)
        graph["definitions"]["subgraphs"][0]["inputs"] = [
            {"name": "image", "type": "IMAGE"}
        ]
        del graph["nodes"][1]["inputs"][0]["name"]
        prompt, problems = convert_ui_graph_to_api(graph, SUBGRAPH_OBJECT_INFO)
        assert problems == []
        assert prompt["2:5"]["inputs"]["factor"] == 1.5

    def test_a_subgraph_inside_a_subgraph_is_expanded_too(self):
        inner = _definition(INNER)
        outer = _definition(
            SUBGRAPH,
            inner_nodes=[
                {
                    "id": 7,
                    "type": INNER,
                    "mode": 0,
                    "inputs": [
                        {"name": "image", "type": "IMAGE", "link": 1},
                        {
                            "name": "factor",
                            "type": "FLOAT",
                            "link": 2,
                            "widget": {"name": "factor"},
                        },
                    ],
                    "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [3]}],
                    "widgets_values": [],
                }
            ],
            inner_links=[
                {
                    "id": 1,
                    "origin_id": -10,
                    "origin_slot": 0,
                    "target_id": 7,
                    "target_slot": 0,
                    "type": "IMAGE",
                },
                {
                    "id": 2,
                    "origin_id": -10,
                    "origin_slot": 1,
                    "target_id": 7,
                    "target_slot": 1,
                    "type": "FLOAT",
                },
                {
                    "id": 3,
                    "origin_id": 7,
                    "origin_slot": 0,
                    "target_id": -20,
                    "target_slot": 0,
                    "type": "IMAGE",
                },
            ],
        )
        prompt, problems = convert_ui_graph_to_api(
            _subgraph_workflow(instance_values=[2.5], definitions=[outer, inner]),
            SUBGRAPH_OBJECT_INFO,
        )
        assert problems == []
        assert prompt["2:7:5"]["inputs"]["image"] == ["1", 0]
        # The outermost instance's value reaches the innermost widget.
        assert prompt["2:7:5"]["inputs"]["factor"] == 2.5
        assert prompt["3"]["inputs"]["images"] == ["2:7:5", 0]

    def test_a_bypassed_instance_is_spliced_out_not_expanded(self):
        prompt, problems = convert_ui_graph_to_api(
            _subgraph_workflow(mode=4), SUBGRAPH_OBJECT_INFO
        )
        assert problems == []
        assert "2:5" not in prompt
        assert prompt["3"]["inputs"]["images"] == ["1", 0]

    def test_a_missing_definition_is_refused_by_name(self):
        """Refused for what it is, not as "no node class '<uuid>'"."""
        graph = _subgraph_workflow()
        graph["definitions"] = {"subgraphs": [_definition(INNER)]}
        prompt, problems = convert_ui_graph_to_api(graph, SUBGRAPH_OBJECT_INFO)
        assert prompt is None
        assert any(
            "subgraph whose definition is not in the file" in p for p in problems
        )

    def test_values_that_cannot_be_matched_to_inputs_are_refused(self):
        prompt, problems = convert_ui_graph_to_api(
            _subgraph_workflow(instance_values=[3.0, 4.0]), SUBGRAPH_OBJECT_INFO
        )
        assert prompt is None
        assert any("cannot be matched up" in p for p in problems)


# ---------------------------------------------------------------------------
# V3 dynamic combos: the chosen option's own inputs follow the combo
# ---------------------------------------------------------------------------

DYNAMIC_OBJECT_INFO = {
    **OBJECT_INFO,
    # The shape ComfyUI 0.38's TextGenerate declares, cut down.
    "TextGen": {
        "input": {
            "required": {
                "max_length": ["INT", {}],
                "sampling_mode": [
                    "COMFY_DYNAMICCOMBO_V3",
                    {
                        "options": [
                            {
                                "key": "on",
                                "inputs": {
                                    "required": {
                                        "temperature": ["FLOAT", {}],
                                        "top_k": ["INT", {}],
                                    },
                                    "optional": {"presence_penalty": ["FLOAT", {}]},
                                },
                            },
                            {"key": "off", "inputs": {"required": {}}},
                        ]
                    },
                ],
            },
            "optional": {"use_default_template": ["BOOLEAN", {}]},
        },
        "input_order": {
            "required": ["max_length", "sampling_mode"],
            "optional": ["use_default_template"],
        },
    },
}

# A paid node's choice of model, where only one model takes a seed.
_MODEL = [
    "COMFY_DYNAMICCOMBO_V3",
    {
        "options": [
            {
                "key": "new",
                "inputs": {
                    "required": {
                        "prompt": ["STRING", {}],
                        "seed": ["INT", {"control_after_generate": True}],
                    }
                },
            },
            {"key": "old", "inputs": {"required": {"prompt": ["STRING", {}]}}},
        ]
    },
]
PAID_OBJECT_INFO = {
    "PaidVideo": {"input": {"required": {"model": _MODEL}}},
    "PaidUpscale": {
        "input": {
            "required": {
                "model": _MODEL,
                "grain": ["INT", {}],
                "sharp": ["BOOLEAN", {}],
            }
        }
    },
    "PaidEdit": {"input": {"required": {"model": _MODEL, "note": ["STRING", {}]}}},
    "PaidBatch": {
        "input": {
            "required": {
                "model": _MODEL,
                "seeds": ["COMBO", {"options": ["random", "fixed"]}],
            }
        }
    },
}


def _textgen(values):
    return _graph([_node(1, "TextGen", widgets=values)], [])


class TestDynamicCombos:
    def test_the_chosen_options_inputs_take_the_values_after_it(self):
        prompt, problems = convert_ui_graph_to_api(
            _textgen([256, "on", 0.7, 64, 0.0, True]), DYNAMIC_OBJECT_INFO
        )
        assert problems == []
        # Named as ComfyUI's server reads them: `<combo>.<input>`.
        assert prompt["1"]["inputs"] == {
            "max_length": 256,
            "sampling_mode": "on",
            "sampling_mode.temperature": 0.7,
            "sampling_mode.top_k": 64,
            "sampling_mode.presence_penalty": 0.0,
            "use_default_template": True,
        }

    def test_an_option_with_no_inputs_takes_no_values(self):
        prompt, problems = convert_ui_graph_to_api(
            _textgen([256, "off", False]), DYNAMIC_OBJECT_INFO
        )
        assert problems == []
        assert prompt["1"]["inputs"] == {
            "max_length": 256,
            "sampling_mode": "off",
            "use_default_template": False,
        }

    def test_an_option_this_comfyui_does_not_offer_is_refused_by_name(self):
        prompt, problems = convert_ui_graph_to_api(
            _textgen([256, "turbo", 1.0, True]), DYNAMIC_OBJECT_INFO
        )
        assert prompt is None
        assert any("characters for its 'sampling_mode'" in p for p in problems)

    def test_a_combo_with_no_value_expands_no_option(self):
        """A null choice must not pick an option that has no key."""
        info = deepcopy(DYNAMIC_OBJECT_INFO)
        info["TextGen"]["input"]["required"]["sampling_mode"][1]["options"].insert(
            0, {"inputs": {"required": {"bogus": ["INT", {}]}}}
        )
        prompt, problems = convert_ui_graph_to_api(
            _textgen([256, None, 5, False]), info
        )
        assert prompt is None
        assert any("no value for its 'sampling_mode' choice" in p for p in problems)

    def test_values_keyed_by_name_use_the_prefixed_names(self):
        graph = _textgen(
            {
                "max_length": 256,
                "sampling_mode": "on",
                "sampling_mode.temperature": 0.5,
                "sampling_mode.top_k": 10,
                "sampling_mode.presence_penalty": 0.1,
                "use_default_template": True,
            }
        )
        prompt, problems = convert_ui_graph_to_api(graph, DYNAMIC_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"]["sampling_mode.temperature"] == 0.5

    @pytest.mark.parametrize(
        "values, model",
        [
            (["new", "a cat", 7, "randomize"], "new"),
            (["new", "a cat", 7, "randomize", "randomize"], "new"),
            (["new", "a cat", 7, "fixed", "fixed", "increment"], "new"),
            (["old", "a cat", "randomize"], "old"),
        ],
        ids=["never changed", "changed once", "changed twice", "to one with no seed"],
    )
    def test_controls_left_by_a_changed_choice_are_passed_over(self, values, model):
        """The editor of 2026 forgot to take the seed's control away."""
        graph = _graph([_node(1, "PaidVideo", widgets=values)], [])
        prompt, problems = convert_ui_graph_to_api(graph, PAID_OBJECT_INFO)
        assert problems == []
        seed = {"model.seed": 7} if model == "new" else {}
        assert prompt["1"]["inputs"] == {
            "model": model,
            "model.prompt": "a cat",
            **seed,
        }

    @pytest.mark.parametrize("wired", [False, True])
    def test_the_nodes_own_settings_come_after_the_controls_left(self, wired):
        values = ["new", "a cat", 7, "fixed", "randomize", "fixed", 3, True]
        entry = {"name": "grain", "type": "INT", "widget": {"name": "grain"}}
        upscale = _node(
            1,
            "PaidUpscale",
            inputs=[entry | {"link": 1}] if wired else [],
            widgets=values,
        )
        number = _node(2, "Number", outputs=[{"type": "INT", "links": [1]}])
        graph = _graph(
            [upscale, number] if wired else [upscale],
            [[1, 2, 0, 1, 0, "INT"]] if wired else [],
        )
        info = PAID_OBJECT_INFO | {"Number": {"input": {}, "output": ["INT"]}}
        prompt, problems = convert_ui_graph_to_api(graph, info)
        assert problems == []
        assert prompt["1"]["inputs"] == {
            "model": "new",
            "model.prompt": "a cat",
            "model.seed": 7,
            "grain": ["2", 0] if wired else 3,
            "sharp": True,
        }

    @pytest.mark.parametrize(
        "gained",
        [
            ["COMBO", {"options": ["disabled", "enabled"], "default": "disabled"}],
            [["disabled", "enabled"], {"default": "disabled"}],
            ["BOOLEAN", {"default": False}],
        ],
        ids=["a choice", "a choice in the older form", "a switch"],
    )
    def test_a_setting_the_model_gained_later_keeps_its_default(self, gained):
        info = deepcopy(PAID_OBJECT_INFO)
        model = info["PaidVideo"]["input"]["required"]["model"][1]["options"][0]
        model["inputs"]["required"]["audio"] = gained
        values = ["new", "a cat", 7, "fixed", "randomize", "randomize"]
        graph = _graph([_node(1, "PaidVideo", widgets=values)], [])
        prompt, problems = convert_ui_graph_to_api(graph, info)
        assert problems == []
        assert prompt["1"]["inputs"]["model.seed"] == 7
        assert prompt["1"]["inputs"]["model.audio"] == gained[1]["default"]

    @pytest.mark.parametrize(
        "node_type, setting", [("PaidEdit", "note"), ("PaidBatch", "seeds")]
    )
    def test_a_setting_that_can_hold_a_controls_word_keeps_it(self, node_type, setting):
        values = ["new", "a cat", 7, "randomize", "fixed"]
        graph = _graph([_node(1, node_type, widgets=values)], [])
        prompt, problems = convert_ui_graph_to_api(graph, PAID_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"][setting] == "fixed"

    @pytest.mark.parametrize(
        "node_type, values",
        [
            # Is "fixed" the note, or was it left behind?
            ("PaidEdit", ["new", "a cat", 7, "randomize", "fixed", "a note"]),
            # No model of this choice brings a control to leave behind.
            ("TextGen", [256, "on", 0.7, 64, 0.0, True, "fixed"]),
            ("TextGen", [256, "off", "fixed", True]),
            # Not a control's word.
            ("PaidVideo", ["new", "a cat", 7, "randomize", "a dog"]),
        ],
    )
    def test_any_other_value_too_many_is_still_refused(self, node_type, values):
        graph = _graph([_node(1, node_type, widgets=values)], [])
        prompt, problems = convert_ui_graph_to_api(
            graph, DYNAMIC_OBJECT_INFO | PAID_OBJECT_INFO
        )
        assert prompt is None
        assert problems


# ---------------------------------------------------------------------------
# Every wire is sent, as the editor sends it, whatever the class declares
# ---------------------------------------------------------------------------

WIRED_OBJECT_INFO = {
    **OBJECT_INFO,
    # ComfyUI's Math Expression as `/object_info` declares it, names cut down:
    # a V3 autogrow input, whose sockets are `values.a`, `values.b`, ...
    "ComfyMathExpression": {
        "input": {
            "required": {
                "expression": ["STRING", {"default": "a + b", "multiline": True}],
                "values": [
                    "COMFY_AUTOGROW_V3",
                    {
                        "template": {
                            "input": {"required": {"value": ["FLOAT,INT,BOOLEAN", {}]}},
                            "names": ["a", "b", "c"],
                            "min": 1,
                        }
                    },
                ],
            }
        },
    },
    "PrimitiveFloat": {"input": {"required": {"value": ["FLOAT", {}]}}},
}


def _seconds(mode=0):
    return _node(
        2,
        "PrimitiveFloat",
        mode=mode,
        outputs=[{"name": "FLOAT", "type": "FLOAT", "links": [1]}],
        widgets=[5],
    )


def _expression():
    """A Math Expression with its `a` wired to the primitive, as saved."""
    return _node(
        1,
        "ComfyMathExpression",
        inputs=[
            {"name": "values.a", "type": "FLOAT,INT,BOOLEAN", "link": 1},
            {"name": "values.b", "type": "FLOAT,INT,BOOLEAN", "link": None},
            {"name": "expression", "type": "STRING", "link": None},
        ],
        widgets=["a * 24"],
    )


class TestEveryWireIsSent:
    def test_a_socket_the_class_grows_is_sent_under_its_own_name(self):
        """A video's length is `seconds * fps` in a Math Expression; dropping
        the wire left ComfyUI refusing the run over a missing `a`."""
        graph = _graph([_expression(), _seconds()], [[1, 2, 0, 1, 0, "FLOAT"]])
        prompt, problems = convert_ui_graph_to_api(graph, WIRED_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"expression": "a * 24", "values.a": ["2", 0]}

    def test_a_wire_into_a_socket_the_class_never_declared_is_sent(self):
        # The editor queues `inputs[socket.name]` for every wire and consults
        # no declaration, so neither does this.
        graph = _graph(
            [
                _node(
                    1,
                    "PrimitiveFloat",
                    inputs=[{"name": "from_a_newer_pack", "type": "FLOAT", "link": 1}],
                    widgets=[3],
                ),
                _seconds(),
            ],
            [[1, 2, 0, 1, 0, "FLOAT"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, WIRED_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"value": 3, "from_a_newer_pack": ["2", 0]}

    def test_such_a_wire_from_a_muted_node_is_absent_as_the_editor_leaves_it(self):
        graph = _graph([_expression(), _seconds(mode=2)], [[1, 2, 0, 1, 0, "FLOAT"]])
        prompt, problems = convert_ui_graph_to_api(graph, WIRED_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"expression": "a * 24"}


# ---------------------------------------------------------------------------
# A widget the node gained after the file was saved gets its default
# ---------------------------------------------------------------------------

GROWN_OBJECT_INFO = {
    **OBJECT_INFO,
    "ShiftModel": {
        "input": {
            "required": {"model": ["MODEL", {}], "shift": ["FLOAT", {}]},
            # Added in a later ComfyUI: older files carry one value, not two.
            "optional": {
                "sampling": [["flow", "img_to_img_velocity"], {"default": "flow"}],
                "mode": [["a", "b"], {}],
            },
        },
        "input_order": {
            "required": ["model", "shift"],
            "optional": ["sampling", "mode"],
        },
    },
    "NoDefault": {
        "input": {"required": {"a": ["FLOAT", {}], "b": ["FLOAT", {}]}},
        "input_order": {"required": ["a", "b"]},
    },
}


class TestWidgetsAddedSinceTheFileWasSaved:
    def test_missing_trailing_widgets_take_their_defaults_as_comfyui_loads_them(self):
        graph = _graph([_node(1, "ShiftModel", widgets=[3.0])], [])
        prompt, problems = convert_ui_graph_to_api(graph, GROWN_OBJECT_INFO)
        assert problems == []
        # The declared default, else a combo's first choice.
        assert prompt["1"]["inputs"] == {
            "shift": 3.0,
            "sampling": "flow",
            "mode": "a",
        }

    def test_a_missing_widget_with_no_default_is_refused_by_name(self):
        graph = _graph([_node(1, "NoDefault", widgets=[1.0])], [])
        prompt, problems = convert_ui_graph_to_api(graph, GROWN_OBJECT_INFO)
        assert prompt is None
        assert any("no value for 'b'" in p for p in problems)

    def test_more_values_than_widgets_is_still_refused(self):
        """A removed or moved widget: which value is whose cannot be told."""
        graph = _graph([_node(1, "NoDefault", widgets=[1.0, 2.0, 3.0])], [])
        prompt, problems = convert_ui_graph_to_api(graph, GROWN_OBJECT_INFO)
        assert prompt is None
        assert any("carries 3 widget values" in p for p in problems)


# ---------------------------------------------------------------------------
# A seed gets its control widget by name, declared or not
# ---------------------------------------------------------------------------

SEED_OBJECT_INFO = {
    # A pack sampler that never declares `control_after_generate`: the editor
    # still draws the control after `seed`, because of the name.
    "PackSampler": {
        "input": {"required": {"seed": ["INT", {}], "steps": ["INT", {}]}},
        "input_order": {"required": ["seed", "steps"]},
    },
    # Declared off: no control, name or not.
    "NoControl": {
        "input": {
            "required": {
                "noise_seed": ["INT", {"control_after_generate": False}],
                "steps": ["INT", {}],
            }
        },
        "input_order": {"required": ["noise_seed", "steps"]},
    },
}


class TestSeedControlByName:
    def test_an_undeclared_seed_control_is_consumed(self):
        graph = _graph([_node(1, "PackSampler", widgets=[7, "randomize", 20])], [])
        prompt, problems = convert_ui_graph_to_api(graph, SEED_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"seed": 7, "steps": 20}

    def test_a_number_where_the_control_should_be_is_refused(self):
        """A file saved without the name rule: `steps` sits in the slot, and
        taking it for a control would shift every value after it."""
        graph = _graph([_node(1, "PackSampler", widgets=[7, 20])], [])
        prompt, problems = convert_ui_graph_to_api(graph, SEED_OBJECT_INFO)
        assert prompt is None
        assert any("control for its 'seed'" in p for p in problems)

    def test_a_declared_control_is_not_counted_twice(self, simple_editor_graph):
        # KSampler declares the flag on `seed`; one slot, not two.
        prompt, problems = convert_ui_graph_to_api(simple_editor_graph, OBJECT_INFO)
        assert problems == []
        assert prompt["3"]["inputs"]["steps"] == 20
        assert prompt["3"]["inputs"]["cfg"] == 7.5

    def test_a_control_declared_off_takes_no_slot(self):
        graph = _graph([_node(1, "NoControl", widgets=[7, 20])], [])
        prompt, problems = convert_ui_graph_to_api(graph, SEED_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"noise_seed": 7, "steps": 20}


# ---------------------------------------------------------------------------
# Widgets the editor adds that `/object_info` does not declare
# ---------------------------------------------------------------------------

EDITOR_WIDGET_OBJECT_INFO = {
    # The Browse button the pack's JS appends saves a `null` slot.
    "PixlStashPictureLoader": {
        "input": {"required": {"picture_ids": ["STRING", {}]}},
        "input_order": {"required": ["picture_ids"]},
    },
    # The text a run sends back is drawn as a widget, and older frontends
    # saved it.
    "GetImageSize": {
        "input": {"required": {"image": ["IMAGE", {}]}},
        "input_order": {"required": ["image"]},
    },
    # The player, then the upload button: both after the declared picker.
    "LoadAudio": {
        "input": {"required": {"audio": [["a.mp3"], {"audio_upload": True}]}},
        "input_order": {"required": ["audio"]},
    },
    # The upload button goes after EVERY declared widget, not after its
    # picker: the editor adds it outside `input_order`.
    "LoadImageMask": {
        "input": {
            "required": {
                "image": [["a.png"], {"image_upload": True}],
                "channel": [["alpha", "red", "image"], {}],
            }
        },
        "input_order": {"required": ["image", "channel"]},
    },
}


class TestWidgetsTheEditorAdds:
    def test_a_trailing_button_slot_is_consumed(self):
        graph = _graph([_node(1, "PixlStashPictureLoader", widgets=["7", None])], [])
        prompt, problems = convert_ui_graph_to_api(graph, EDITOR_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"picture_ids": "7"}

    def test_a_file_without_the_button_slot_still_converts(self):
        graph = _graph([_node(1, "PixlStashPictureLoader", widgets=["7"])], [])
        prompt, problems = convert_ui_graph_to_api(graph, EDITOR_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"picture_ids": "7"}

    def test_a_button_slot_holding_a_value_is_refused(self):
        """A STRING sitting where the button's `null` belongs: the layout is
        not the one in the table, so the node is not read through it."""
        graph = _graph(
            [_node(1, "PixlStashPictureLoader", widgets=["7", "library"])], []
        )
        prompt, problems = convert_ui_graph_to_api(graph, EDITOR_WIDGET_OBJECT_INFO)
        assert prompt is None
        assert any("keeps a widget of its own" in p for p in problems)

    def test_one_value_past_the_table_is_still_refused(self):
        graph = _graph(
            [_node(1, "PixlStashPictureLoader", widgets=["7", None, None])], []
        )
        prompt, problems = convert_ui_graph_to_api(graph, EDITOR_WIDGET_OBJECT_INFO)
        assert prompt is None
        assert any("carries 3 widget values" in p for p in problems)

    def test_a_display_slot_takes_any_value_and_sends_none(self):
        graph = _graph(
            [_node(1, "GetImageSize", widgets=["width: 64, height: 64"])], []
        )
        prompt, problems = convert_ui_graph_to_api(graph, EDITOR_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {}

    def test_the_audio_player_and_upload_button_are_consumed(self):
        graph = _graph([_node(1, "LoadAudio", widgets=["a.mp3", None, None])], [])
        prompt, problems = convert_ui_graph_to_api(graph, EDITOR_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"audio": "a.mp3"}

    def test_the_upload_button_comes_after_every_declared_widget(self):
        """Read as "after its picker", `channel` would get the button's
        "image" and the run would mask by the wrong channel."""
        graph = _graph(
            [_node(1, "LoadImageMask", widgets=["a.png", "red", "image"])], []
        )
        prompt, problems = convert_ui_graph_to_api(graph, EDITOR_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"image": "a.png", "channel": "red"}


# ---------------------------------------------------------------------------
# Custom widget types: sent as saved, sent unsaved, or made at queue time
# ---------------------------------------------------------------------------

CUSTOM_WIDGET_OBJECT_INFO = {
    "ColorToRGBInt": {
        "input": {"required": {"color": ["COLOR", {"default": "#ffffff"}]}},
        "input_order": {"required": ["color"]},
    },
    "CreateBoundingBoxes": {
        "input": {
            "required": {
                "width": ["INT", {}],
                "editor_state": ["BOUNDING_BOXES", {"default": []}],
            }
        },
        "input_order": {"required": ["width", "editor_state"]},
    },
    "ImageCompare": {
        "input": {
            "required": {"compare_view": ["IMAGECOMPARE", {}]},
            "optional": {"image_a": ["IMAGE", {}]},
        },
        "input_order": {"required": ["compare_view"], "optional": ["image_a"]},
    },
    "Preview3DAdvanced": {
        "input": {
            "required": {"viewport_state": ["LOAD_3D", {}], "width": ["INT", {}]}
        },
        "input_order": {"required": ["viewport_state", "width"]},
    },
    "CustomCombo": {
        "input": {"required": {"choice": ["COMBO", {"options": []}]}},
        "input_order": {"required": ["choice"]},
    },
    "ImageCrop": {
        "input": {
            "required": {
                "crop_region": ["BOUNDING_BOX", {"socketless": True}],
                "zoom": ["INT", {}],
            }
        },
        "input_order": {"required": ["crop_region", "zoom"]},
    },
    "CurveEditor": {
        "input": {"required": {"curve": ["CURVE", {}]}},
        "input_order": {"required": ["curve"]},
    },
}


class TestCustomWidgetTypes:
    def test_a_colour_is_a_widget_and_its_value_is_sent(self):
        graph = _graph([_node(1, "ColorToRGBInt", widgets=["#0a9299"])], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"color": "#0a9299"}

    def test_a_number_in_a_colour_slot_is_refused(self):
        graph = _graph([_node(1, "ColorToRGBInt", widgets=[3])], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert prompt is None
        assert any("takes a COLOR" in p for p in problems)

    def test_a_list_value_is_wrapped_so_it_is_not_read_as_a_wire(self):
        boxes = [{"x": 0, "y": 0, "width": 8, "height": 8}]
        graph = _graph([_node(1, "CreateBoundingBoxes", widgets=[64, boxes])], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {
            "width": 64,
            "editor_state": {"__value__": boxes},
        }

    def test_an_unsaved_widget_is_sent_with_the_value_it_is_made_with(self):
        """`compare_view` is required: without it ComfyUI refuses the run."""
        graph = _graph([_node(1, "ImageCompare", widgets=[])], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"compare_view": {"__value__": ["", ""]}}

    def test_a_file_from_when_it_was_saved_still_converts(self):
        saved = {"before": "/api/view?a", "after": "/api/view?b"}
        graph = _graph([_node(1, "ImageCompare", widgets=[saved])], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"compare_view": {"__value__": ["", ""]}}

    def test_a_value_rendered_at_queue_time_is_refused(self):
        graph = _graph([_node(1, "Preview3DAdvanced", widgets=["", 1024])], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert prompt is None
        assert any("'viewport_state' from the ComfyUI editor" in p for p in problems)

    def test_custom_combo_sends_the_choices_place_among_its_options(self):
        # The saved index is stale (0); the editor queues where the choice is.
        values = ["SFX", 0, "Music", "Instrument", "SFX", ""]
        graph = _graph([_node(1, "CustomCombo", widgets=values)], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"choice": "SFX", "index": 2}

    def test_custom_combo_with_a_non_string_option_is_refused(self):
        values = ["SFX", 0, "Music", 5, ""]
        graph = _graph([_node(1, "CustomCombo", widgets=values)], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert prompt is None
        assert any("options for it do not account" in p for p in problems)

    def test_a_box_is_sent_once_and_its_four_numbers_passed_over(self):
        """The four numbers can be older than the box: only the box is sent."""
        box = {"x": 0, "y": 0, "width": 1669, "height": 2688}
        values = [box, 0, 0, 512, 512, 2]
        graph = _graph([_node(1, "ImageCrop", widgets=values)], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"crop_region": box, "zoom": 2}

    @pytest.mark.parametrize(
        "box",
        [7, {"x": 0, "y": 0, "width": 8}, {"x": 0, "y": 0, "width": 8, "height": "8"}],
    )
    def test_half_a_box_is_refused(self, box):
        graph = _graph([_node(1, "ImageCrop", widgets=[box, 0, 0, 8, 8, 2])], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert prompt is None
        assert any("takes a BOUNDING_BOX" in p for p in problems)

    def test_a_box_pixlstash_writes_has_the_slots_the_editor_reads(self):
        box = {"x": 1, "y": 2, "width": 30, "height": 40}
        graph = {
            "1": {"class_type": "ImageCrop", "inputs": {"crop_region": box, "zoom": 2}}
        }
        layout, why = editor_graph(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert why is None
        assert layout["nodes"][0]["widgets_values"] == [box, 1, 2, 30, 40, 2]

    def test_a_curve_is_a_widget_and_its_value_is_sent(self):
        curve = {"points": [[0, 0], [1, 1]], "interpolation": "linear"}
        graph = _graph([_node(1, "CurveEditor", widgets=[curve])], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"curve": curve}

    def test_a_number_in_a_curves_slot_is_refused(self):
        graph = _graph([_node(1, "CurveEditor", widgets=[3])], [])
        prompt, problems = convert_ui_graph_to_api(graph, CUSTOM_WIDGET_OBJECT_INFO)
        assert prompt is None
        assert any("takes a CURVE" in p for p in problems)


# ---------------------------------------------------------------------------
# The deprecated PrimitiveNode writes its value into what it is wired to
# ---------------------------------------------------------------------------


def _primitive(value, *, node_id=9, mode=0, properties=None, links=(1,)):
    node = _node(
        node_id,
        "PrimitiveNode",
        mode=mode,
        outputs=[{"name": "STRING", "type": "STRING", "links": list(links)}],
        widgets=[value],
    )
    if properties is not None:
        node["properties"] = properties
    return node


def _encoder(node_id=6, stale="the encoder's own stale text"):
    return _node(
        node_id,
        "CLIPTextEncode",
        inputs=[
            {"name": "clip", "type": "CLIP", "link": None},
            {"name": "text", "type": "STRING", "link": 1, "widget": {"name": "text"}},
        ],
        widgets=[stale],
    )


_ROWS = {
    "template": {
        "required": {
            "lora_name": [["a.safetensors", "b.safetensors"], {}],
            "strength": ["FLOAT", {"default": 1.0}],
            "enabled": ["BOOLEAN", {"default": True}],
        }
    },
    "min": 1,
    "max": 3,
}
NAMED_OBJECT_INFO = {
    # As ComfyUI 0.50 declares it: ``chroma_subsampling`` is newer than the
    # file, and ``codec`` is a widget only the editor draws.
    "MakeVideo": {
        "input": {
            "required": {"fps": ["FLOAT", {"default": 30.0}]},
            "optional": {
                "bit_depth": [["auto", "8"], {"default": "auto"}],
                "chroma_subsampling": [["auto", "none"], {"default": "auto"}],
                "color_space": [["sRGB", "HDR"], {"default": "sRGB"}],
            },
        },
    },
    "Palette": {
        "input": {"required": {"palette": ["COLORS", {}], "count": ["INT", {}]}}
    },
    "LoadLoras": {
        "input": {
            "required": {
                "loras": ["COMFY_DYNAMICGROUP_V3", _ROWS],
                "note": ["STRING", {"default": ""}],
            }
        },
    },
}


def _named(node_type, values, named):
    """One node that holds its values in both of ComfyUI's forms."""
    node = _node(1, node_type, widgets=values) | {"widgets_values_named": named}
    prompt, problems = convert_ui_graph_to_api(_graph([node], []), NAMED_OBJECT_INFO)
    return prompt and prompt["1"]["inputs"], problems


class TestValuesSavedByName:
    """ComfyUI saves each setting by position and, since 1.59, by name too.

    It restores a file by name, so a file reads here as it opens there.
    """

    def test_a_setting_the_node_gained_since_does_not_shift_the_others(self):
        named = {
            "fps": 24,
            "bit_depth": "8",
            "color_space": "sRGB",
            "codec": "none",
        }
        inputs, problems = _named("MakeVideo", [24, "8", "sRGB", "none"], named)
        assert problems == []
        assert inputs == {
            "fps": 24,
            "bit_depth": "8",
            "chroma_subsampling": "auto",
            "color_space": "sRGB",
        }

    def test_a_name_the_file_lacks_takes_its_default_and_not_its_position(self):
        inputs, problems = _named("MakeVideo", [24, "8", "none", "HDR"], {"fps": 12})
        assert problems == []
        assert inputs == {
            "fps": 12,
            "bit_depth": "auto",
            "chroma_subsampling": "auto",
            "color_space": "sRGB",
        }

    def test_a_value_only_the_editor_can_draw_is_sent(self):
        colors = ["#102030", "#405060"]
        inputs, problems = _named(
            "Palette", [colors, 2], {"palette": colors, "count": 2}
        )
        assert problems == []
        # A list would read as a wire, so ComfyUI wraps one.
        assert inputs == {"palette": {"__value__": colors}, "count": 2}

    def test_a_subgraph_reads_its_own_values_by_name(self):
        graph = _subgraph_workflow(instance_values=["gone", 9.0])
        graph["nodes"][1]["widgets_values_named"] = {"factor": 2.5}
        prompt, problems = convert_ui_graph_to_api(graph, SUBGRAPH_OBJECT_INFO)
        assert problems == []
        assert prompt["2:5"]["inputs"]["factor"] == 2.5

    def test_a_custom_combo_reads_its_options_by_name(self):
        named = {"choice": "Music", "index": 0, "option1": "SFX", "option2": "Music"}
        node = _node(1, "CustomCombo", widgets=["SFX", 0, "SFX", "Music", ""])
        prompt, problems = convert_ui_graph_to_api(
            _graph([node | {"widgets_values_named": named}], []),
            CUSTOM_WIDGET_OBJECT_INFO,
        )
        assert problems == []
        assert prompt["1"]["inputs"] == {"choice": "Music", "index": 1}

    def test_a_custom_combo_takes_its_options_by_their_number(self):
        named = {"option2": "Music", "option1": "SFX", "choice": "Music", "index": 0}
        node = _node(1, "CustomCombo", widgets=["Music", 0, "SFX", "Music", ""])
        prompt, problems = convert_ui_graph_to_api(
            _graph([node | {"widgets_values_named": named}], []),
            CUSTOM_WIDGET_OBJECT_INFO,
        )
        assert problems == []
        assert prompt["1"]["inputs"] == {"choice": "Music", "index": 1}

    def test_a_subgraph_keeps_its_value_by_name_only(self):
        """A value typed on the instance is read without the array beside it."""
        graph = _subgraph_workflow(instance_values=[])
        graph["nodes"][1]["widgets_values_named"] = {"factor": 2.5}
        prompt, problems = convert_ui_graph_to_api(graph, SUBGRAPH_OBJECT_INFO)
        assert problems == []
        assert prompt["2:5"]["inputs"]["factor"] == 2.5

    def test_a_persons_lora_named_only_by_name_refuses_the_export(self):
        """What is converted here is what was checked for people's LoRAs."""
        node = _node(1, "LoraLoader", widgets=["style.safetensors", 1])
        named = {"lora_name": "Ann.safetensors", "strength_model": 1}
        graph = _graph([node | {"widgets_values_named": named}], [])
        with pytest.raises(HTTPException) as refused:
            without_peoples_picks(graph, {"0" * 64}, filenames={"ann.safetensors"})
        assert refused.value.status_code == 409


class TestSubgraphValueOnAPlainSocket:
    """A subgraph's setting that also goes to a socket with no setting of its own.

    Here *factor* goes to ``Scale``, which has a widget for it, and to
    ``Compare``, which only has a socket.
    """

    OBJECT_INFO = SUBGRAPH_OBJECT_INFO | {
        "Compare": {
            "input": {"required": {"image": ["IMAGE"], "value": ["*"]}},
            "output": ["IMAGE"],
        },
    }

    def _workflow(self, *, socket="value", scale=True, **instance):
        """The subgraph, and the key its ``Compare`` has once it is expanded."""
        definition = _definition()
        scaled = definition["nodes"][0]
        compare = _node(
            6,
            "Compare",
            inputs=[
                {"name": "image", "type": "IMAGE", "link": 4},
                {"name": socket, "type": "*", "link": 5},
            ],
            outputs=[{"name": "IMAGE", "type": "IMAGE", "links": [3]}],
        )
        scaled["outputs"][0]["links"] = [4]
        definition["nodes"].append(compare)
        link = {"type": "*", "target_id": 6}
        definition["links"][2] |= {"origin_id": 6, "origin_slot": 0}
        definition["links"] += [
            link | {"id": 4, "origin_id": 5, "origin_slot": 0, "target_slot": 0},
            link | {"id": 5, "origin_id": -10, "origin_slot": 1, "target_slot": 1},
        ]
        if not scale:
            # Only the plain socket is left on the subgraph's *factor*.
            definition["links"] = [e for e in definition["links"] if e["id"] != 2]
            scaled["inputs"][1]["link"] = None
        return _subgraph_workflow(definitions=[definition], **instance)

    def _sent(self, graph):
        prompt, problems = convert_ui_graph_to_api(graph, self.OBJECT_INFO)
        assert problems == []
        return prompt["2:5"]["inputs"]["factor"], prompt["2:6"]["inputs"]

    @pytest.mark.parametrize("socket", ["value", "values.b"])
    def test_the_value_typed_on_the_subgraph_is_sent(self, socket):
        """*values.b* is a socket the editor added, which no server declares."""
        factor, sent = self._sent(self._workflow(socket=socket, instance_values=[2.5]))
        assert factor == 2.5
        assert sent == {"image": ["2:5", 0], socket: 2.5}

    def test_a_value_kept_by_name_reaches_the_socket(self):
        graph = self._workflow(scale=False)
        graph["nodes"][1]["widgets_values_named"] = {"factor": 2.5}
        factor, sent = self._sent(graph)
        assert factor == 1.5
        assert sent["value"] == 2.5

    @pytest.mark.parametrize("socket", ["value", "values.b"])
    def test_without_one_the_inner_settings_value_is_sent(self, socket):
        """The subgraph shows ``Scale``'s own setting, so that is its value."""
        factor, sent = self._sent(self._workflow(socket=socket))
        assert factor == 1.5
        assert sent == {"image": ["2:5", 0], socket: 1.5}

    def test_a_setting_the_node_no_longer_has_is_not_sent(self):
        graph = self._workflow(socket="old", instance_values=[2.5])
        compare = graph["definitions"]["subgraphs"][0]["nodes"][-1]
        compare["inputs"][1]["widget"] = {"name": "old"}
        factor, sent = self._sent(graph)
        assert factor == 2.5
        assert sent == {"image": ["2:5", 0]}

    def test_a_wire_into_the_subgraph_comes_first(self):
        factor, sent = self._sent(self._workflow(instance_values=[2.5], factor_link=9))
        assert factor == ["4", 0]
        assert sent["value"] == ["4", 0]

    def test_a_file_cannot_write_the_expanded_form_itself(self):
        """The marks an expanded node carries mean nothing in a file."""
        source = _node(
            4, "Scale", inputs=[{"name": "image", "link": None}], widgets=[1]
        )
        node = _node(5, "Scale", inputs=[{"name": "image", "link": 9}], widgets=[1])
        node["_pixlstash_widget_overrides"] = {"image": 123, "factor": 7}
        graph = _graph([source, node], [[9, 4, 0, 5, 0, "IMAGE"]])
        prompt, _ = convert_ui_graph_to_api(graph, self.OBJECT_INFO)
        assert prompt["5"]["inputs"] == {"image": ["4", 0], "factor": 1}


class TestRowsOfSettings:
    """``COMFY_DYNAMICGROUP_V3``: a count, then that many rows of settings."""

    VALUES = [2, "a.safetensors", 0.5, True, "b.safetensors", 1, False, "hi"]
    SENT = {
        "loras.0.lora_name": "a.safetensors",
        "loras.0.strength": 0.5,
        "loras.0.enabled": True,
        "loras.1.lora_name": "b.safetensors",
        "loras.1.strength": 1,
        "loras.1.enabled": False,
        "note": "hi",
    }

    def test_rows_are_read_by_name(self):
        # By position every value here is wrong.
        inputs, problems = _named("LoadLoras", [1, "x"], {"loras": 2, **self.SENT})
        assert problems == []
        assert inputs == self.SENT

    def test_rows_are_read_by_position_in_an_older_file(self):
        inputs, problems = _named("LoadLoras", self.VALUES, None)
        assert problems == []
        assert inputs == self.SENT

    @pytest.mark.parametrize("count", [4, 10**9, 1.5, "2", None, True])
    def test_a_number_of_rows_the_node_cannot_have_is_refused(self, count):
        for named in (None, {"loras": count, "note": ""}):
            inputs, problems = _named("LoadLoras", [count, "a.safetensors"], named)
            assert inputs is None
            assert "loras" in problems[0]

    def test_a_node_without_its_count_has_the_fewest_rows(self):
        given = {"loras.0.lora_name": "b.safetensors", "note": "hi"}
        for count in ({}, {"loras": 0}):
            inputs, problems = _named("LoadLoras", [], given | count)
            assert problems == []
            assert inputs == given | {
                "loras.0.strength": 1.0,
                "loras.0.enabled": True,
            }

    def test_a_graph_with_rows_is_laid_out_and_reads_back_the_same(self):
        graph = {"1": {"class_type": "LoadLoras", "inputs": self.SENT}}
        layout, why = editor_graph(graph, NAMED_OBJECT_INFO)
        assert why is None
        assert layout["nodes"][0]["widgets_values"] == self.VALUES
        prompt, problems = convert_ui_graph_to_api(layout, NAMED_OBJECT_INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == self.SENT


class TestPrimitiveNode:
    def test_its_value_lands_on_the_widget_and_it_is_not_sent(self):
        graph = _graph(
            [_primitive("a cat in a hat"), _encoder()], [[1, 9, 0, 6, 1, "STRING"]]
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        # The primitive's value, not the stale copy the encoder keeps.
        assert prompt["6"]["inputs"]["text"] == "a cat in a hat"
        assert "9" not in prompt

    def test_an_unwired_primitive_is_dropped(self):
        graph = _graph([_primitive("unused", links=()), _encoder()], [])
        graph["nodes"][1]["inputs"][1]["link"] = None
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert prompt["6"]["inputs"]["text"] == "the encoder's own stale text"
        assert "9" not in prompt

    def test_one_behind_a_reroute_is_refused(self):
        """The editor fills only the widgets the primitive is wired to; behind
        a reroute the target keeps its own value, which this does not guess."""
        reroute = _node(
            7,
            "Reroute",
            inputs=[{"name": "", "type": "*", "link": 2}],
            outputs=[{"name": "", "type": "STRING", "links": [1]}],
        )
        graph = _graph(
            [_primitive("a cat", links=(2,)), reroute, _encoder()],
            [[2, 9, 0, 7, 0, "STRING"], [1, 7, 0, 6, 1, "STRING"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert any("through a reroute" in p for p in problems)

    def test_a_muted_primitive_is_refused(self):
        graph = _graph(
            [_primitive("a cat", mode=2), _encoder()], [[1, 9, 0, 6, 1, "STRING"]]
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert any("muted or bypassed" in p for p in problems)

    def test_a_value_of_the_wrong_type_is_refused(self):
        graph = _graph([_primitive(12), _encoder()], [[1, 9, 0, 6, 1, "STRING"]])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert any("takes a STRING" in p for p in problems)

    def test_one_with_no_value_is_refused_and_says_so(self):
        """Refused by name: a None value would otherwise end the conversion
        with no problem recorded."""
        graph = _graph([_primitive(None), _encoder()], [[1, 9, 0, 6, 1, "STRING"]])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert any("has no value to give" in p for p in problems)

    def test_a_value_the_editor_rewrites_is_refused(self):
        primitive = _primitive(
            "out/%date:yyyy%", properties={"Run widget replace on values": True}
        )
        graph = _graph([primitive, _encoder()], [[1, 9, 0, 6, 1, "STRING"]])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert any("text replacements" in p for p in problems)

    def test_one_across_a_subgraph_boundary_is_refused(self):
        # As inlined: the encoder sits inside instance 5, the primitive outside.
        graph = _graph(
            [_primitive("a cat"), _encoder(node_id="5:6")],
            [[1, 9, 0, "5:6", 1, "STRING"]],
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert any("across a subgraph boundary" in p for p in problems)

    def test_one_feeding_a_socket_the_node_does_not_declare_is_refused(self):
        """The editor fills only a widget the node has; an undeclared name has
        none, so it sends nothing there rather than the primitive's value."""
        encoder = _encoder()
        encoder["inputs"][1].update(name="test-gone", widget={"name": "test-gone"})
        encoder["widgets_values"] = ["the encoder's own stale text"]
        graph = _graph([_primitive("a cat"), encoder], [[1, 9, 0, 6, 1, "STRING"]])
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        assert any("no such widget for it to fill" in p for p in problems)


# ---------------------------------------------------------------------------
# Node packs' editor-only nodes, and legacy group nodes
# ---------------------------------------------------------------------------


class TestPackEditorNodes:
    def test_a_virtual_pack_node_is_dropped(self, simple_editor_graph):
        graph = deepcopy(simple_editor_graph)
        graph["nodes"].append(
            _node(50, "Fast Groups Muter (rgthree)", widgets=[None, None])
        )
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert problems == []
        assert "50" not in prompt

    def test_a_server_class_of_the_same_name_is_not_dropped(self, simple_editor_graph):
        graph = deepcopy(simple_editor_graph)
        graph["nodes"].append(_node(50, "Fast Groups Muter (rgthree)", widgets=[3]))
        info = {
            **OBJECT_INFO,
            "Fast Groups Muter (rgthree)": {
                "input": {"required": {"n": ["INT", {}]}},
                "input_order": {"required": ["n"]},
            },
        }
        prompt, problems = convert_ui_graph_to_api(graph, info)
        assert problems == []
        assert prompt["50"]["inputs"] == {"n": 3}

    def test_a_legacy_group_node_is_named_as_one_once(self, simple_editor_graph):
        """Refused for what it is, and once: the node itself and the wire out
        of it give the same sentence."""
        graph = deepcopy(simple_editor_graph)
        graph["nodes"].append(
            _node(
                50,
                "workflow>MAKE_BASIC_PIPE",
                outputs=[{"name": "CLIP", "type": "CLIP", "links": [9]}],
            )
        )
        graph["links"].append([9, 50, 0, 6, 0, "CLIP"])
        graph["nodes"][1]["inputs"][0]["link"] = 9
        prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
        assert prompt is None
        group = [p for p in problems if "legacy group node" in p]
        assert group == [
            "'workflow>MAKE_BASIC_PIPE' is a legacy group node, which PixlStash "
            "cannot expand: ungroup it in ComfyUI and save the workflow again"
        ]
        assert not any("no node class" in p for p in problems)


class TestPackDomWidgetSlots:
    INFO = {
        "PixlStashVAELoader": {
            "input": {"required": {"vae_sha256": ["STRING", {}]}},
            "input_order": {"required": ["vae_sha256"]},
        },
    }

    @pytest.mark.parametrize("saved", [None, ""])
    def test_a_shelf_row_saves_null_or_empty_by_frontend_version(self, saved):
        graph = _graph([_node(1, "PixlStashVAELoader", widgets=["abc", saved])], [])
        prompt, problems = convert_ui_graph_to_api(graph, self.INFO)
        assert problems == []
        assert prompt["1"]["inputs"] == {"vae_sha256": "abc"}

    def test_a_shelf_row_holding_text_is_refused(self):
        graph = _graph([_node(1, "PixlStashVAELoader", widgets=["abc", "vae"])], [])
        prompt, problems = convert_ui_graph_to_api(graph, self.INFO)
        assert prompt is None
        assert any("keeps a widget of its own" in p for p in problems)


def test_an_upload_slot_holding_anything_but_the_buttons_value_is_refused():
    graph = _graph([_node(1, "LoadImage", widgets=["a.png", "b.png"])], [])
    prompt, problems = convert_ui_graph_to_api(graph, OBJECT_INFO)
    assert prompt is None
    assert any("keeps a widget of its own" in p for p in problems)


# ── The other way: an API graph laid out as an editor document ───────────────

_SHIPPED = sorted(
    (Path(__file__).parent.parent / "pixlstash/data/comfyui-workflows").rglob("*.json")
)


@pytest.mark.parametrize("path", _SHIPPED, ids=lambda path: path.stem)
@pytest.mark.parametrize("known", [True, False], ids=["known", "all-missing"])
def test_a_shipped_workflow_is_laid_out_and_reads_back_the_same(path, known):
    """`editor_graph` refuses a document that does not read back as the graph."""
    stages = Path(__file__).parent / "comfyui_object_info_stages.json"
    info = json.loads(stages.read_text()) if known else {"Unused": {}}
    graph = json.loads(path.read_text(encoding="utf-8"))
    graph = graph.get("prompt", graph)
    document, why = editor_graph(graph, info)
    assert why is None
    assert is_ui_graph(document)
    # Two nodes in one place would hide one of them.
    places = [tuple(node["pos"]) for node in document["nodes"]]
    assert len(set(places)) == len(places)


def test_a_layout_is_kept_until_the_graph_says_something_else():
    graph = {
        "1": {"class_type": "Text", "inputs": {"text": "a"}},
        "2": {"class_type": "Show", "inputs": {"source": ["1", 0]}},
    }
    info = {
        "Text": {
            "input": {"required": {"text": ["STRING", {}]}},
            "output": ["STRING"],
        },
        "Show": {"input": {"required": {"source": ["IMAGE", {}]}}, "output": []},
    }
    layout, _why = editor_graph(graph, info)
    layout["nodes"][0]["pos"] = [900, 901]
    layout["nodes"].append({"id": 7, "type": "Note", "pos": [0, 0]})
    assert editor_graph(graph, info, layout) == (layout, None)

    graph["1"]["inputs"]["text"] = "b"
    changed, _why = editor_graph(graph, info, layout)
    first = next(node for node in changed["nodes"] if node["id"] == 1)
    assert (first["pos"], first["widgets_values"]) == ([900, 901], ["b"])
    assert "Note" in [node["type"] for node in changed["nodes"]]


def test_a_wire_from_an_output_the_node_lacks_is_refused():
    graph = {
        "1": {"class_type": "Text", "inputs": {}},
        "2": {"class_type": "Show", "inputs": {"source": ["1", 3]}},
    }
    info = {
        "Text": {"input": {}, "output": ["STRING"]},
        "Show": {"input": {"required": {"source": ["IMAGE", {}]}}, "output": []},
    }
    document, why = editor_graph(graph, info)
    assert document is None
    assert "no output 3" in why


def test_a_graph_naming_a_huge_output_is_refused_at_once():
    graph = {
        "1": {"class_type": "Gone", "inputs": {}},
        "2": {"class_type": "Gone", "inputs": {"source": ["1", 10**9]}},
    }
    started = time.monotonic()
    document, why = editor_graph(graph, {"Unused": {}})
    assert document is None
    assert "no output 1000000000" in why
    assert time.monotonic() - started < 5


def test_a_ring_of_nodes_is_laid_out_in_reasonable_time():
    size = 4000
    graph = {
        str(i): {"class_type": "Gone", "inputs": {"s": [str((i + 1) % size), 0]}}
        for i in range(size)
    }
    started = time.monotonic()
    _depths(graph)
    assert time.monotonic() - started < 5


def test_an_odd_place_on_the_canvas_is_not_kept():
    graph = {"1": {"class_type": "Text", "inputs": {"text": "a"}}}
    info = {
        "Text": {
            "input": {"required": {"text": ["STRING", {}]}},
            "output": ["STRING"],
            "output_node": True,
        }
    }
    layout, _why = editor_graph(graph, info)
    layout["nodes"][0]["pos"] = ["x", None]
    graph["1"]["inputs"]["text"] = "b"
    document, why = editor_graph(graph, info, layout)
    assert why is None
    assert document["nodes"][0]["pos"] == [0, 0]


_STRING = ["STRING", {}]
_KEYED = {
    "Keyed": {
        "input": {"required": {"name": _STRING, "api_key": _STRING}},
        "output": ["STRING"],
    },
    "Text": {"input": {"required": {"text": _STRING}}, "output": ["STRING"]},
    "Show": {
        "input": {"required": {"source": ["STRING", {"forceInput": True}]}},
        "output": [],
        "output_node": True,
    },
}
SECRET = "test-secret-value"
_RUNS = {
    "1": {"class_type": "Text", "inputs": {"text": "a cat"}},
    "2": {"class_type": "Show", "inputs": {"source": ["1", 0]}},
}


def _sent(*extra, graph=_RUNS, **top):
    """What goes to Comfy Cloud for *graph* whose layout has *extra* nodes."""
    layout, why = editor_graph(_RUNS, _KEYED)
    assert why is None
    layout["nodes"] += extra
    layout |= top
    document, why, removed = cloud_document(
        graph, _KEYED, layout, SECRET_FIELD_RE.search
    )
    assert why is None
    return layout, document, removed


def _bypassed(**node):
    return {"id": 9, "type": "Keyed", "mode": 4, "inputs": []} | node


_PRIMITIVE = {
    "id": 8,
    "type": "PrimitiveNode",
    "mode": 0,
    "outputs": [{"name": "STRING", "links": [50], "widget": {"name": "text"}}],
    "widgets_values": [SECRET, "fixed"],
}
_TARGET = _bypassed(inputs=[{"name": "api_key", "link": 50}], widgets_values=["n", ""])
HIDDEN = {
    "bypassed": [_bypassed(widgets_values=["mine", SECRET])],
    "muted": [_bypassed(mode=2, widgets_values=["mine", SECRET])],
    "primitive": [_PRIMITIVE, _TARGET],
    "unknown": [_bypassed(type="Gone", widgets_values=[SECRET])],
    "unknown running": [_bypassed(type="Gone", mode=0, widgets_values=[SECRET])],
    "nested": [_bypassed(type="Gone", widgets_values=[[{"a": SECRET}]])],
    "by name": [_bypassed(widgets_values={"x": {"token": SECRET}})],
    "properties": [_bypassed(widgets_values=[], properties={"kept": SECRET})],
    "through a reroute": [
        _PRIMITIVE | {"type": "Text", "widgets_values": [SECRET]},
        {
            "id": 7,
            "type": "Reroute",
            "mode": 0,
            "inputs": [{"name": "", "link": 50}],
            "outputs": [{"name": "", "links": [51]}],
        },
        _bypassed(inputs=[{"name": "api_key", "link": 51}], widgets_values=["n", ""]),
    ],
    "named only once": [
        _bypassed(
            type="Gone",
            inputs=[{"name": "a", "widget": {"name": "a"}}],
            widgets_values=["b", SECRET],
            properties={"proxyWidgets": [["1", "a"]]},
        )
    ],
    "in a slot": [
        _bypassed(
            inputs=[{"name": "a", "x": SECRET, "widget": {"name": "a", "x": SECRET}}],
            outputs=[{"name": "o", "x": SECRET}],
            flags={"collapsed": True, "x": SECRET},
            order=SECRET,
            widgets_values=[],
        )
    ],
    "a key's name": [_bypassed(widgets_values={SECRET: 1, "o": {SECRET: 1}})],
    "by set and get": [
        _PRIMITIVE | {"type": "Text", "widgets_values": [SECRET]},
        {"id": 6, "type": "SetNode", "mode": 0, "inputs": [{"name": "", "link": 50}]}
        | {"widgets_values": ["k"]},
        {"id": 7, "type": "GetNode", "mode": 0, "outputs": [{"links": [51]}]}
        | {"widgets_values": ["k"]},
        _bypassed(inputs=[{"name": "api_key", "link": 51}], widgets_values=["n", ""]),
    ],
    "by another pack's set and get": [
        _PRIMITIVE | {"type": "Text", "widgets_values": [SECRET]},
        {"id": 6, "type": "easy setNode", "mode": 0, "inputs": [{"link": 50}]},
        {"id": 7, "type": "easy getNode", "mode": 0, "outputs": [{"links": [51]}]},
        _bypassed(inputs=[{"name": "api_key", "link": 51}], widgets_values=["n", ""]),
    ],
    "by a name of another node": [
        _bypassed(type="Gone", widgets_values={"text": SECRET})
    ],
    "slots of one name": [
        _bypassed(outputs=[{"name": "o"}, {"name": "o", "x": SECRET}])
    ],
    "own key": [_bypassed(widgets_values=[], mine={"x": SECRET})],
    "odd": [_bypassed(type=["Gone"], inputs=5, widgets_values=[SECRET])],
}


@pytest.mark.parametrize("nodes", HIDDEN.values(), ids=HIDDEN)
@pytest.mark.parametrize("graph", [_RUNS, None], ids=["workflow", "draft"])
def test_no_text_leaves_that_nothing_vouches_for(nodes, graph):
    layout, document, removed = _sent(
        *deepcopy(nodes),
        graph=graph,
        extra={"groupNodes": {"g": {"nodes": [{"widgets_values": [SECRET]}]}}},
        config={"x": SECRET},
        state={"lastNodeId": 9, "x": SECRET},
        groups=[{"id": 1, "title": "g", "bounding": [0, 0, 1, 1], "x": SECRET}],
        models=[{"url": SECRET}],
        floatingLinks=[{"id": 1, "x": SECRET}],
        mine=SECRET,
        definitions={"other": SECRET},
    )
    assert SECRET not in json.dumps(document)
    assert "a cat" in json.dumps(document), "what the workflow says goes along"
    if "rebuilt" in removed:
        return
    # As it was, once it is back: through JSON, as the hub keeps it.
    back, apart = put_back(document, json.loads(json.dumps(removed)), _KEYED)
    assert apart is None
    for key, value in layout.items():
        if key != "nodes":
            assert back[key] == value, key
    by_id = {node["id"]: node for node in back["nodes"]}
    assert len(by_id) == len(layout["nodes"])
    for node in layout["nodes"]:
        assert {k: by_id[node["id"]].get(k) for k in node} == node


def _subgraph(*nodes, inputs=(), links=()):
    return {
        "subgraphs": [
            {
                "id": "sub",
                "name": "Sub",
                "inputNode": {"id": -10},
                "outputNode": {"id": -20},
                "inputs": list(inputs),
                "outputs": [],
                "nodes": list(nodes),
                "links": list(links),
                "extra": {"kept": SECRET},
            }
        ]
    }


@pytest.mark.parametrize("fed", ["by its own widget", "by a node outside"])
def test_a_credential_fed_into_a_subgraph_stays(fed):
    """Its input is called something else than the widget it ends in."""
    link = {"id": 1, "origin_id": -10, "origin_slot": 0, "target_id": 9}
    outside = {
        "id": 20,
        "type": "Text",
        "mode": 0,
        "inputs": [],
        "outputs": [{"name": "STRING", "links": [60]}],
        "widgets_values": [SECRET],
    }
    layout, document, removed = _sent(
        {
            "id": 21,
            "type": "sub",
            "mode": 4,
            "inputs": [{"name": "login", "widget": {"name": "login"}, "link": 60}],
            "outputs": [],
            "widgets_values": [SECRET, "x"],
        },
        *([outside] if fed == "by a node outside" else []),
        graph=None,
        definitions=_subgraph(
            _bypassed(inputs=[{"name": "api_key", "link": 1}], widgets_values=[]),
            inputs=[{"id": "i", "name": "login", "linkIds": [1]}],
            links=[link],
        ),
    )
    assert SECRET not in json.dumps(document)
    back, apart = put_back(document, json.loads(json.dumps(removed)), _KEYED)
    assert apart is None
    assert back["definitions"] == layout["definitions"] | {
        "subgraphs": [
            d | {"nodes": back["definitions"]["subgraphs"][0]["nodes"]}
            for d in layout["definitions"]["subgraphs"]
        ]
    }


_CHOICE = {
    "Choice": {
        "input": {
            "required": {
                "way": [
                    "COMFY_DYNAMICCOMBO_V3",
                    {
                        "options": [
                            {"key": "A", "inputs": {"required": {"api_key": _STRING}}},
                            {"key": "B", "inputs": {"required": {"prompt": _STRING}}},
                        ]
                    },
                ]
            }
        },
        "output": [],
    }
}


def _value_node(target):
    """A primitive whose text goes into *target* of a bypassed node."""
    inputs = [{"name": n, "link": 50 if n == target else None} for n in _TARGET_NAMES]
    outputs = [{"name": "S", "links": [50], "widget": {"name": target}}]
    return [
        _PRIMITIVE | {"outputs": outputs},
        _bypassed(inputs=inputs, widgets_values=["n", ""]),
    ], None


_TARGET_NAMES = ("name", "api_key")


def _instance(target, nested=False):
    """A subgraph whose one widget goes into *target* of the node inside."""
    inner = _bypassed(inputs=[{"name": target, "link": 1}], widgets_values=["n", ""])
    definitions = _subgraph(inner, inputs=[{"name": "value", "linkIds": [1]}])
    if nested:
        [outer] = _subgraph(
            _bypassed(type="sub", inputs=[{"name": "value", "link": 1}]),
            inputs=[{"name": "value", "linkIds": [1]}],
        )["subgraphs"]
        definitions["subgraphs"].append(outer | {"id": "outer", "name": "Outer"})
    kind = "outer" if nested else "sub"
    return [_bypassed(type=kind, widgets_values=[SECRET])], definitions


def _nested(target):
    return _instance(target, nested=True)


def _swapped(target):
    """Two widgets, whose values trade fields inside the subgraph."""
    names = ("api_key", "name") if target == "api_key" else ("name", "api_key")
    inner = _bypassed(
        inputs=[{"name": n, "link": i + 1} for i, n in enumerate(names)],
        widgets_values=["n", ""],
    )
    inputs = [{"name": n, "linkIds": [i + 1]} for i, n in enumerate("ab")]
    links = [
        {"id": i + 1, "origin_id": -10, "origin_slot": i, "target_id": 9}
        | {"target_slot": i}
        for i in range(2)
    ]
    return [_bypassed(type="sub", widgets_values=[SECRET, "x"])], _subgraph(
        inner, inputs=inputs, links=links
    )


@pytest.mark.parametrize("build", [_value_node, _instance, _nested, _swapped])
def test_a_credential_does_not_follow_its_node_into_another_field(build):
    """The node and its values are the same; what they go into is not."""
    nodes, definitions = build("api_key")
    more = {"definitions": definitions} if definitions else {}
    _layout, document, removed = _sent(*nodes, **more)
    assert SECRET not in json.dumps(document)
    removed = json.loads(json.dumps(removed))
    back, apart = put_back(document, removed, _KEYED)
    assert SECRET in json.dumps(back)
    assert apart is None
    nodes, definitions = build("name")
    new = {n["id"]: n for n in nodes}
    for node in document["nodes"]:
        for side in ("inputs", "outputs"):
            if node["id"] in new and side in new[node["id"]]:
                node[side] = new[node["id"]][side]
    if definitions:
        for old, now in zip(
            document["definitions"]["subgraphs"], definitions["subgraphs"]
        ):
            old["nodes"][0]["inputs"] = now["nodes"][0]["inputs"]
    back, apart = put_back(document, removed, _KEYED)
    assert SECRET not in json.dumps(back["nodes"])
    assert not [entry for entry in apart["left"] if entry[4] == SECRET]
    # Stored beside it once: its next changes go over the new one.
    assert put_back(document, json.loads(json.dumps(apart)), _KEYED)[1] is None


def _choice(info, values=("A", SECRET)):
    layout, _why = editor_graph(_RUNS, _KEYED)
    layout["nodes"].append(_bypassed(type="Choice", widgets_values=list(values)))
    document, _why, removed = cloud_document(
        _RUNS, info, layout, SECRET_FIELD_RE.search
    )
    assert SECRET not in json.dumps(document)
    return document, removed


@pytest.mark.parametrize("info", [_KEYED | _CHOICE, _KEYED], ids=["read", "unknown"])
@pytest.mark.parametrize("values", [["B", ""], ["B", "typed"], ["B"]])
def test_a_text_whose_field_is_gone_stays_with_the_workflow_here(info, values):
    document, removed = _choice(info)
    node = document["nodes"][-1]
    node["title"] = "renamed"
    back, apart = put_back(document, removed, info)
    assert (back["nodes"][-1]["widgets_values"], apart) == (["A", SECRET], None)
    node["widgets_values"] = values
    back, apart = put_back(document, removed, info)
    assert back["nodes"][-1]["widgets_values"] == values
    assert SECRET not in json.dumps(apart)
    assert apart is not None


def test_a_text_goes_with_a_deleted_node_but_not_with_a_moved_one():
    _layout, document, removed = _sent(_bypassed(widgets_values=["mine", SECRET]))
    node = document["nodes"].pop()
    assert node["id"] == 9
    back, apart = put_back(document, removed, _KEYED)
    assert SECRET not in json.dumps(back)
    assert apart is None
    document["nodes"].append(node | {"id": 5})
    back, apart = put_back(document, removed, _KEYED)
    assert SECRET not in json.dumps([back, apart])
    assert apart is not None


@pytest.mark.parametrize("as_object", [True, False])
def test_a_key_typed_in_a_plain_field_too_stays_here(as_object):
    keyed = {"name": SECRET, "api_key": SECRET}
    values = keyed if as_object else list(keyed.values())
    _layout, document, _removed = _sent(_bypassed(widgets_values=values))
    assert SECRET not in json.dumps(document)


@pytest.mark.parametrize("moved", [0, 10])
def test_settings_with_no_place_to_go_are_kept_with_the_workflow_here(moved):
    _layout, document, removed = _sent(
        _bypassed(widgets_values=[], properties={"kept": SECRET})
    )
    document["nodes"][-1] |= {"id": 9 + moved, "properties": None}
    _back, apart = put_back(document, removed, _KEYED)
    assert apart is not None and SECRET not in json.dumps(apart)
    _layout, document, removed = _sent(extra={"kept": "x"})
    document["extra"] = None
    assert put_back(document, removed, _KEYED)[1] is not None


def test_what_a_deleted_slot_held_goes_with_it():
    slots = [{"name": n, "type": "STRING", "link": None, "odd": 1} for n in "ab"]
    _layout, document, removed = _sent(_bypassed(type="Gone", inputs=slots))
    assert [e for e in removed["left"] if e[3][0] == "inputs"]
    del document["nodes"][-1]["inputs"][1]
    back, apart = put_back(document, removed, _KEYED)
    assert apart is None
    assert [s["odd"] for s in back["nodes"][-1]["inputs"]] == [1]


def test_the_settings_of_a_moved_node_follow_it():
    """Unknown properties: many nodes have some, and most have the same."""
    ones = [_bypassed(id=i, widgets_values=[], properties={"p": "x"}) for i in (8, 9)]
    _layout, document, removed = _sent(*ones)
    for node in document["nodes"][-2:]:
        node["id"] += 10
    back, apart = put_back(document, removed, _KEYED)
    assert apart is None
    assert [n["properties"].get("p") for n in back["nodes"][-2:]] == ["x", "x"]
    # Which of two is not told: kept with the workflow here.
    ones[0]["properties"] = {"p": "y"}
    _layout, document, removed = _sent(*ones)
    for node in document["nodes"][-2:]:
        node["id"] += 10
    assert put_back(document, removed, _KEYED)[1] is not None


def test_switching_a_node_on_keeps_its_text_and_switching_another_does_not():
    nodes, definitions = _instance("name")
    _layout, document, removed = _sent(*nodes, definitions=definitions)
    [node] = [n for n in document["nodes"] if n["id"] == 9]
    node["mode"] = 0
    back, apart = put_back(document, removed, _KEYED)
    assert apart is None
    assert [n["widgets_values"] for n in back["nodes"] if n["id"] == 9] == [[SECRET]]
    # Bypassed, it hands on what it is given: the value may go elsewhere.
    document["definitions"]["subgraphs"][0]["nodes"][0]["mode"] = 0
    assert put_back(document, removed, _KEYED)[1] is not None


def test_what_a_rebuilt_document_lacks_stays_with_the_workflow_here():
    """Its layout only opens while the wires are as they were."""
    nodes = [_bypassed(widgets_values=["mine", SECRET])]
    graph = _RUNS | {"3": {"class_type": "Text", "inputs": {"text": "new"}}}
    _layout, document, removed = _sent(*nodes, graph=graph)
    assert removed["rebuilt"]
    assert put_back(document, removed, _KEYED)[1] is None
    document["nodes"] = [n for n in document["nodes"] if n["id"] != 3]
    assert put_back(document, removed, _KEYED)[1] == {}


def test_a_bypassed_lora_stack_goes_along_and_comes_back():
    row = {"on": True, "lora": "one.safetensors", "strength": 1, "strengthTwo": None}
    values = [{}, {"type": "PowerLoraLoaderHeaderWidget"}, row, {"api_key": SECRET}, ""]
    _layout, document, removed = _sent(_bypassed(type="Gone", widgets_values=values))
    node = document["nodes"][-1]
    assert node["widgets_values"] == [*values[:3], {}, ""]
    _layout, no_row, _removed = _sent(
        _bypassed(type="Gone", widgets_values=[{"type": SECRET}, {"on": SECRET}]),
        _bypassed(id=10, widgets_values=["n", {"on": True, "lora": SECRET}]),
    )
    assert SECRET not in json.dumps(no_row)
    # Its rows are its own to drop: the one kept here has no sure place then.
    assert put_back(document, removed, _KEYED)[1] is None
    node["widgets_values"].pop(2)
    assert put_back(document, removed, _KEYED)[1] is not None


def test_a_copy_from_before_places_were_kept_is_no_crash():
    _layout, document, removed = _sent(_bypassed(widgets_values=["mine", SECRET]))
    removed["left"] = [entry[:5] for entry in removed["left"]]
    del removed["skeleton"]
    back, apart = put_back(document, removed, _KEYED)
    assert SECRET not in json.dumps(back)
    assert apart is not None


def test_a_value_that_does_not_fit_is_never_quoted(caplog):
    """It may be a credential, and the sentence is shown and logged."""
    node = _bypassed(mode=0, type="KSampler", widgets_values=[SECRET] * 7)
    with caplog.at_level("INFO"):
        graph, problems = convert_ui_graph_to_api(
            {"nodes": [node], "links": []},
            {"KSampler": {"input": {"required": {"steps": ["INT", {}]}}}},
        )
    assert graph is None
    assert SECRET not in caplog.text + " ".join(problems)


def test_a_text_typed_over_an_emptied_one_stands():
    _layout, document, removed = _sent(_bypassed(widgets_values=["mine", SECRET]))
    [node] = [n for n in document["nodes"] if n["id"] == 9]
    assert node["widgets_values"] == ["mine", ""]
    node["widgets_values"] = ["theirs", "typed"]
    [now] = [n for n in put_back(document, removed, _KEYED)[0]["nodes"] if n["id"] == 9]
    assert now["widgets_values"] == ["theirs", "typed"]


def test_a_value_changed_here_goes_into_the_layout_and_keeps_the_rest():
    """A bypassed node, and an inner node of a subgraph, are still there."""
    graph = deepcopy(_RUNS)
    graph["1"]["inputs"]["text"] = "a dog"
    _layout, document, removed = _sent(
        _bypassed(widgets_values=["mine", ""]), graph=graph
    )
    assert "rebuilt" not in removed
    assert {n["id"] for n in document["nodes"]} == {1, 2, 9}
    back, _problems = convert_ui_graph_to_api(document, _KEYED)
    assert back["1"]["inputs"] == {"text": "a dog"}

    inner = {
        "id": 6,
        "type": "Text",
        "mode": 0,
        "inputs": [],
        "outputs": [{"name": "STRING", "type": "STRING", "links": [1]}],
        "widgets_values": ["a cat"],
    }
    layout = {
        "nodes": [
            {
                "id": 30,
                "type": "sub",
                "mode": 0,
                "inputs": [],
                "outputs": [{"name": "o", "type": "STRING", "links": [5]}],
            },
            {
                "id": 2,
                "type": "Show",
                "mode": 0,
                "inputs": [{"name": "source", "type": "STRING", "link": 5}],
                "outputs": [],
            },
        ],
        "links": [[5, 30, 0, 2, 0, "STRING"]],
        "definitions": {
            "subgraphs": [
                {
                    "id": "sub",
                    "inputs": [],
                    "outputs": [{"name": "o", "type": "STRING", "linkIds": [1]}],
                    "inputNode": {"id": -10},
                    "outputNode": {"id": -20},
                    "nodes": [inner],
                    "links": [
                        {
                            "id": 1,
                            "origin_id": 6,
                            "origin_slot": 0,
                            "target_id": -20,
                            "target_slot": 0,
                            "type": "STRING",
                        }
                    ],
                }
            ]
        },
    }
    graph, problems = convert_ui_graph_to_api(layout, _KEYED)
    assert not problems
    assert graph["30:6"]["inputs"]["text"] == "a cat"
    graph["30:6"]["inputs"]["text"] = "a dog"
    document, why, removed = cloud_document(
        graph, _KEYED, layout, SECRET_FIELD_RE.search
    )
    assert (why, "rebuilt" in removed) == (None, False)
    assert convert_ui_graph_to_api(document, _KEYED)[0] == graph


def test_nodes_numbered_anew_come_back_under_their_own_ids():
    graph = {
        "30:6": {"class_type": "Text", "inputs": {"text": "a"}},
        "2": {"class_type": "Show", "inputs": {"source": ["30:6", 0]}},
    }
    document, why, removed = cloud_document(graph, _KEYED, None, SECRET_FIELD_RE.search)
    assert (why, removed) == (None, {"rebuilt": True})
    back, _problems = convert_ui_graph_to_api(document, _KEYED)
    assert "30:6" not in back
    back = with_own_ids(back, document)
    assert set(back) == {"30:6", "2"}
    assert back["2"]["inputs"]["source"] == ["30:6", 0]


def _by_name(node, **named):
    return node | {"widgets_values_named": named}


def test_a_value_changed_here_wins_over_the_name_the_layout_saved_it_under():
    """The layout's copy by name is from before; the graph is what runs."""
    layout, why = editor_graph(_RUNS, _KEYED)
    assert why is None
    layout["nodes"] = [
        _by_name(node, text="a cat") if node["type"] == "Text" else node
        for node in layout["nodes"]
    ]
    graph = deepcopy(_RUNS)
    graph["1"]["inputs"]["text"] = "a dog"
    document, why, removed = cloud_document(
        graph, _KEYED, layout, SECRET_FIELD_RE.search
    )
    assert why is None
    assert "rebuilt" not in removed, "the saved layout is not used"
    assert "a cat" not in json.dumps(document)
    back, _ = put_back(document, json.loads(json.dumps(removed)), _KEYED)
    prompt, problems = convert_ui_graph_to_api(back, _KEYED)
    assert problems == []
    assert prompt["1"]["inputs"] == {"text": "a dog"}


def _key_back(saved):
    """A bypassed node's key after Comfy Cloud saved the node as *saved*."""
    _, document, removed = _sent(
        _by_name(
            _bypassed(widgets_values=["mine", SECRET]), name="mine", api_key=SECRET
        )
    )
    assert SECRET not in json.dumps(document)
    sent = next(node for node in document["nodes"] if node["id"] == 9)
    assert "widgets_values_named" not in sent
    sent |= saved
    back, _ = put_back(document, json.loads(json.dumps(removed)), _KEYED)
    return next(node for node in back["nodes"] if node["id"] == 9)


def test_a_key_comes_back_under_its_name_too():
    """Comfy Cloud writes its own copy by name, with the key left empty."""
    node = _key_back({"widgets_values_named": {"name": "mine", "api_key": ""}})
    assert node["widgets_values"] == ["mine", SECRET]
    assert node["widgets_values_named"] == {"name": "mine", "api_key": SECRET}


def test_a_key_typed_on_comfy_cloud_stands_under_its_name_too():
    node = _key_back(
        {
            "widgets_values": ["mine", "typed there"],
            "widgets_values_named": {"name": "mine", "api_key": "typed there"},
        }
    )
    assert node["widgets_values"] == ["mine", "typed there"]
    assert node["widgets_values_named"] == {"name": "mine", "api_key": "typed there"}


def test_a_key_whose_name_the_node_lost_is_still_read():
    """Without a place by name, the copy by name would hide the key."""
    node = _key_back({"widgets_values_named": {"name": "mine"}})
    assert node["widgets_values"] == ["mine", SECRET]
    assert "widgets_values_named" not in node
