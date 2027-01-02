"""Tests for ComfyUI workflow extraction utilities.

Reads all workflow JSON files from tests/comfyui_workflows/ and compares
extracted generation info against tests/comfyui_workflows/expected_results.csv.

Run with: python -m pytest -s tests/test_comfyui_workflow_extraction.py
"""

import csv
import json
import pathlib

import pytest

from pixlstash.services.comfyui_recipe_service import MODEL_FILENAME_FIELDS
from pixlstash.services.workflow_card_service import slot_kind
from pixlstash.services.workflow_identity import is_lora_widget
from pixlstash.utils.comfyui_utilities import _NOT_A_MODEL_WIDGET
from pixlstash.services.workflow_identity import CHECKPOINT_WIDGETS
from pixlstash.services.workflow_io import detect_workflow_io
from pixlstash.utils.comfyui_utilities import (
    extract_comfy_workflow_info,
    extract_generation_info,
    extract_recipe_extras,
    find_comfy_workflow,
    loaded_model_widgets,
)
from tests.workflow_graphs import advanced_sampler, make_graph, make_node, sampler_fed

WORKFLOWS_DIR = pathlib.Path(__file__).parent / "comfyui_workflows"
EXPECTED_CSV = WORKFLOWS_DIR / "expected_results.csv"


def _workflow_files() -> list[pathlib.Path]:
    return sorted(WORKFLOWS_DIR.glob("*.json"))


def _load_fixture(name: str) -> dict:
    return json.loads((WORKFLOWS_DIR / name).read_text())


def _load_expected() -> dict[str, dict]:
    """Return expected results keyed by filename."""
    with EXPECTED_CSV.open(newline="") as f:
        return {row["filename"]: row for row in csv.DictReader(f)}


@pytest.mark.parametrize("workflow_file", _workflow_files(), ids=lambda p: p.name)
def test_extract_generation_info(workflow_file: pathlib.Path) -> None:
    """Compare extraction output against expected_results.csv."""
    expected_all = _load_expected()
    expected = expected_all.get(workflow_file.name)
    assert expected is not None, (
        f"{workflow_file.name} has no entry in expected_results.csv - "
        "run the extraction, verify the output, and add a row to the CSV."
    )

    workflow = json.loads(workflow_file.read_text())
    result = extract_generation_info(workflow)

    actual_models = "|".join(result["models"])
    actual_loras = "|".join(result["loras"])
    actual_seed = str(result["seed"]) if result["seed"] is not None else ""
    actual_prompt = (
        (result["positive_prompt"] or "").replace("\n", " ").replace("\r", "")
    )

    assert actual_models == expected["models"], (
        f"models mismatch for {workflow_file.name}"
    )
    assert actual_loras == expected["loras"], f"loras mismatch for {workflow_file.name}"
    assert actual_seed == expected["seed"], f"seed mismatch for {workflow_file.name}"
    assert actual_prompt == expected["positive_prompt"], (
        f"positive_prompt mismatch for {workflow_file.name}"
    )


@pytest.mark.parametrize("workflow_file", _workflow_files(), ids=lambda p: p.name)
def test_loaded_model_widgets_agrees_with_the_csv_and_keeps_the_widget(
    workflow_file: pathlib.Path,
) -> None:
    """The same names as the CSV, each still saying which loader it came off.

    `extract_generation_info` folds checkpoints and UNETs into one `models`
    list; a workflow card built out of these has to tell a `checkpoint` slot
    from a `unet` one (#1466), so this reader keeps the widget. The names must
    not drift from the ones already pinned in `expected_results.csv`, which is
    what the two halves of this assertion hold together.
    """
    expected = _load_expected()[workflow_file.name]
    found = loaded_model_widgets(json.loads(workflow_file.read_text()))

    loras = [name for widget, name in found if widget == "lora_name"]
    base = [name for widget, name in found if widget in CHECKPOINT_WIDGETS]
    assert "|".join(base) == expected["models"]
    assert "|".join(loras) == expected["loras"]
    # Every widget is one `slot_kind` turns into a real slot kind, rather
    # than falling through to its own raw name - which a card row branches on
    # and `cardAccessibleName` reads out loud ("model_path Krea 2").
    #
    # Asserted against `slot_kind` and NOT against `MODEL_FILENAME_FIELDS`:
    # the widgets come off that map, so a subset relation to it holds by
    # construction for every possible input and says nothing. `lora_name` is
    # excluded because a LoRA is not a slot kind - it is its own list.
    assert all(
        slot_kind(widget) != widget for widget, _ in found if widget != "lora_name"
    )


def test_every_widget_recovery_can_emit_has_a_slot_kind() -> None:
    """No recovered slot reaches a card under its own raw widget name.

    ``_describe_slots`` falls through to the widget's own name (``slot_kind``),
    and ``kind`` is not internal: ``cardAccessibleName`` renders it, so a
    widget missing from that map is read out loud - "model_path Krea 2" (#1483).

    This is the class, not the corpus. The parametrised test above can only
    see widgets the sample workflows happen to contain, and none of them
    carries a Diffusers or PhotoMaker loader, so five widgets went unmapped
    with every sample green. The two sets here have different sources - the
    pre-flight map plus ``CHECKPOINT_WIDGETS`` on one side, the kind map on
    the other - so this is an agreement between them and not a restatement of
    either.

    LoRA widgets are excluded on purpose: a LoRA is not a slot kind, it is its
    own list on the card.
    """
    emittable = {
        field
        for fields in MODEL_FILENAME_FIELDS.values()
        for field in fields
        if field not in _NOT_A_MODEL_WIDGET
    } | set(CHECKPOINT_WIDGETS)
    unmapped = sorted(
        widget
        for widget in emittable
        if slot_kind(widget) == widget and not is_lora_widget(widget)
    )
    assert not unmapped, (
        f"{unmapped} can be recovered off a workflow file but has no "
        "slot kind, so the slot reaches the card - and a screen "
        "reader - under its raw widget name."
    )


def test_loaded_model_widgets_reads_the_accessory_loaders_too() -> None:
    """Not only the base model and the LoRAs.

    `extract_generation_info` reports those two and nothing else, which is all
    a picture's recipe line needs. A card drawn out of its models shows what
    the cached slot list would have shown, and that list covers the VAE, the
    CLIP, the ControlNet and the upscaler too - so the two paths describe one
    workflow the same way rather than two.
    """
    found = loaded_model_widgets(_load_fixture("image_z_image.json"))
    assert {widget for widget, _ in found} == {
        "unet_name",
        "vae_name",
        "clip_name",
    }


def test_loaded_model_widgets_says_nothing_rather_than_guessing() -> None:
    """A template-style export, and the shapes a malformed file can take.

    An editor-format loader whose widget was never filled in carries no value
    at all, and this reader must come back EMPTY rather than inventing one:
    the caller reads empty as "this document did not say", which is a
    different answer from "this workflow loads no models".
    """
    template = {
        "nodes": [
            {"id": 1, "type": "CheckpointLoaderSimple", "widgets_values": []},
            {"id": 2, "type": "LoraLoader", "widgets_values": []},
        ],
        "links": [],
    }
    assert loaded_model_widgets(template) == []

    # A muted (2) and a bypassed (4) loader load nothing when the graph runs.
    silenced = {
        "nodes": [
            {
                "id": 1,
                "type": "CheckpointLoaderSimple",
                "mode": 0,
                "widgets_values": ["base.safetensors"],
            }
        ],
        "links": [],
    }
    for mode in (2, 4):
        silenced["nodes"][0]["mode"] = mode
        assert loaded_model_widgets(silenced) == []

    # API format, where the value is a named input rather than a position.
    assert loaded_model_widgets(
        {"1": {"class_type": "UNETLoader", "inputs": {"unet_name": "flux.safetensors"}}}
    ) == [("unet_name", "flux.safetensors")]

    # And nothing that is not a graph at all.
    assert loaded_model_widgets({}) == []
    assert loaded_model_widgets({"nodes": [None, 7]}) == []
    assert loaded_model_widgets([]) == []


def test_loaded_model_widgets_leaves_out_a_loader_wired_into_nothing() -> None:
    """A leftover second checkpoint loader never runs, so a card read off the
    graph named it in place of the model the sampler uses."""
    api = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "live.safetensors"}},
        "2": {"class_type": "UNETLoader", "inputs": {"unet_name": "left.safetensors"}},
        "3": {"class_type": "KSampler", "inputs": {"model": ["1", 0]}},
    }
    assert loaded_model_widgets(api) == [("unet_name", "live.safetensors")]
    # Nothing wired at all says nothing about which is used.
    del api["3"]
    assert len(loaded_model_widgets(api)) == 2

    def loader(node_id, name, links):
        return {
            "id": node_id,
            "type": "UNETLoader",
            "mode": 0,
            "outputs": [{"name": "MODEL", "type": "MODEL", "links": links}],
            "widgets_values": [name, "default"],
        }

    editor = {
        "nodes": [
            loader(1, "live.safetensors", [5]),
            loader(2, "left.safetensors", None),
        ],
        "links": [[5, 1, 0, 3, 0, "MODEL"]],
    }
    assert loaded_model_widgets(editor) == [("unet_name", "live.safetensors")]
    # An empty `outputs` declares nothing either, and is read.
    editor["nodes"][1]["outputs"] = []
    assert len(loaded_model_widgets(editor)) == 2


def test_loaded_model_widgets_reads_a_numeric_shelf_id() -> None:
    """The shelf loader runs `str(checkpoint_id)`, so `77` is the id `"77"`."""
    api = {
        "1": {
            "class_type": "PixlStashCheckpointLoader",
            "inputs": {"checkpoint_id": 77},
        }
    }
    ui = {
        "nodes": [
            {
                "id": 1,
                "type": "PixlStashCheckpointLoader",
                "inputs": [
                    {"name": "checkpoint_id", "widget": {"name": "checkpoint_id"}}
                ],
                "widgets_values": [77],
            }
        ],
        "links": [],
    }
    assert loaded_model_widgets(api) == [("checkpoint_id", "77")]
    assert loaded_model_widgets(ui) == [("checkpoint_id", "77")]
    # A boolean is not an id.
    api["1"]["inputs"]["checkpoint_id"] = True
    assert loaded_model_widgets(api) == []


def test_loaded_model_widgets_reads_the_pack_loaders_digests() -> None:
    """The pack's ControlNet and upscale loaders name their file by digest
    (#1939), in both serialisations, under the digest widget."""
    cn, up = "a" * 64, "b" * 64
    api = {
        "1": {
            "class_type": "PixlStashControlNetLoader",
            "inputs": {"control_net_sha256": cn},
        },
        "2": {
            "class_type": "PixlStashUpscaleModelLoader",
            "inputs": {"upscale_model_sha256": up},
        },
    }
    ui = {
        "nodes": [
            {
                "id": int(node_id),
                "type": node["class_type"],
                "inputs": [{"name": widget, "widget": {"name": widget}}],
                "widgets_values": [value],
            }
            for node_id, node in api.items()
            for widget, value in node["inputs"].items()
        ],
        "links": [],
    }
    expected = [("control_net_sha256", cn), ("upscale_model_sha256", up)]
    assert loaded_model_widgets(api) == expected
    assert loaded_model_widgets(ui) == expected
    # A node that is not an object names nothing and stops nothing.
    assert loaded_model_widgets({**api, "3": "junk"}) == expected
    # Only a digest names a model there, as the structural hash reads it.
    api["1"]["inputs"]["control_net_sha256"] = "canny.safetensors"
    assert loaded_model_widgets(api) == expected[1:]
    api["1"]["inputs"]["control_net_sha256"] = cn + "\n"
    assert loaded_model_widgets(api) == expected[1:]
    api["1"]["inputs"]["control_net_sha256"] = cn
    # An editor file that declares no inputs: the digest is the loader's only
    # widget, so it is slot 0.
    for node in ui["nodes"]:
        del node["inputs"]
    assert loaded_model_widgets(ui) == expected


def test_a_one_widget_loader_is_read_from_a_bare_array() -> None:
    """Core ControlNet, upscale and style loaders have one widget, the model
    (#1939), so an editor file that declares no inputs still names it."""
    nodes = [
        ("ControlNetLoader", ["canny.safetensors"]),
        ("DiffControlNetLoader", ["depth.safetensors"]),
        ("UpscaleModelLoader", ["4x.pth"]),
        ("StyleModelLoader", ["redux.safetensors"]),
    ]
    ui = {
        "nodes": [
            {"id": i, "type": cls, "widgets_values": values}
            for i, (cls, values) in enumerate(nodes, start=1)
        ],
        "links": [],
    }
    assert loaded_model_widgets(ui) == [
        ("control_net_name", "canny.safetensors"),
        ("control_net_name", "depth.safetensors"),
        ("model_name", "4x.pth"),
        ("style_model_name", "redux.safetensors"),
    ]


def test_a_subgraph_loader_reads_the_file_its_instance_names() -> None:
    """The instance's value, not the definition's default.

    ComfyUI's Krea 2 templates keep their loaders in a subgraph whose inner
    ``UNETLoader`` still holds the file the template shipped with, wired to a
    subgraph input; the instance's own ``widgets_values`` holds the file that
    runs. Read off the definition, the card named a file the shelf did not
    have, and the people loader said the base model was not known.
    """
    definition_id = "b0e5ca93-2731-42b9-8e0a-d28ea851ff81"
    unet = {"name": "unet_name", "widget": {"name": "unet_name"}, "link": 1}
    lora = {"name": "lora_name", "widget": {"name": "lora_name"}, "link": 2}
    workflow = {
        "nodes": [
            {
                "id": 30,
                "type": definition_id,
                "mode": 0,
                "inputs": [
                    {"name": "unet_name_1", "widget": {"name": "unet_name_1"}},
                    {"name": "lora_name_1", "widget": {"name": "lora_name_1"}},
                ],
                "widgets_values": ["Mixed_Case_Pick.safetensors", "own.safetensors"],
            }
        ],
        "links": [],
        "definitions": {
            "subgraphs": [
                {
                    "id": definition_id,
                    "inputs": [{"name": "unet_name_1"}, {"name": "lora_name_1"}],
                    "nodes": [
                        {
                            "id": 10,
                            "type": "UNETLoader",
                            "mode": 0,
                            "inputs": [unet],
                            "widgets_values": ["template.safetensors", "default"],
                        },
                        {
                            "id": 15,
                            "type": "LoraLoaderModelOnly",
                            "mode": 0,
                            "inputs": [lora],
                            "widgets_values": ["template_lora.safetensors", 1],
                        },
                    ],
                    "links": [
                        {"id": 1, "origin_id": -10, "origin_slot": 0},
                        {"id": 2, "origin_id": -10, "origin_slot": 1},
                    ],
                }
            ]
        },
    }
    for link, (target, slot) in zip(
        workflow["definitions"]["subgraphs"][0]["links"], ((10, 0), (15, 0))
    ):
        link.update(target_id=target, target_slot=slot)

    assert loaded_model_widgets(workflow) == [
        ("unet_name", "Mixed_Case_Pick.safetensors"),
        ("lora_name", "own.safetensors"),
    ]
    info = extract_generation_info(workflow)
    assert info["models"] == ["Mixed_Case_Pick.safetensors"]
    assert info["loras"] == ["own.safetensors"]

    # A bypassed instance loads nothing, whatever its definition holds.
    workflow["nodes"][0]["mode"] = 4
    assert loaded_model_widgets(workflow) == []


@pytest.mark.parametrize("workflow_file", _workflow_files(), ids=lambda p: p.name)
def test_extract_comfy_workflow_info(workflow_file: pathlib.Path) -> None:
    """Smoke test: top-level extraction runs without errors and returns expected keys."""
    metadata = {"workflow": workflow_file.read_text()}
    result = extract_comfy_workflow_info(metadata)

    assert "workflow" in result
    assert "is_api_format" in result
    assert "summary" in result
    assert "models" in result
    assert "loras" in result
    assert "positive_prompt" in result
    assert "seed" in result


# Minimal API-format graph, as ComfyUI writes into the PNG ``prompt`` chunk.
_API_GRAPH = {
    "3": {
        "class_type": "KSampler",
        "inputs": {"seed": 12345, "steps": 20, "model": ["4", 0]},
    },
    "4": {
        "class_type": "CheckpointLoaderSimple",
        "inputs": {"ckpt_name": "sd_xl_base_1.0.safetensors"},
    },
}

# Minimal UI-format graph, as the ComfyUI frontend writes into the
# ``workflow`` chunk.
_UI_GRAPH = {
    "last_node_id": 4,
    "last_link_id": 1,
    "nodes": [
        {"id": 3, "type": "KSampler", "widgets_values": [12345, "randomize", 20]},
    ],
    "links": [[1, 4, 0, 3, 0, "MODEL"]],
}


class TestFindComfyWorkflowPromptFallback:
    """Display fallback to the PNG ``prompt`` chunk (issue #628).

    PixlStash-generated PNGs no longer carry a ``workflow`` chunk, so the
    ``prompt`` chunk ComfyUI writes is the only displayable graph left. It
    must be picked up, but only at lower priority than any real ``workflow``
    candidate, and never when the ``prompt`` value is plain text.
    """

    def test_falls_back_to_the_png_prompt_chunk(self):
        # A newly generated PixlStash file: prompt chunk only, no workflow.
        metadata = {"png": {"prompt": json.dumps(_API_GRAPH)}}
        assert find_comfy_workflow(metadata) == _API_GRAPH

    def test_falls_back_to_top_level_and_comfyui_block_prompt(self):
        assert find_comfy_workflow({"prompt": json.dumps(_API_GRAPH)}) == _API_GRAPH
        assert (
            find_comfy_workflow({"comfyui": {"prompt": json.dumps(_API_GRAPH)}})
            == _API_GRAPH
        )

    def test_a_genuine_ui_workflow_chunk_still_wins(self):
        # A normal ComfyUI-frontend PNG has both chunks; the UI graph is the
        # one meant for display and must keep priority.
        metadata = {
            "png": {
                "workflow": json.dumps(_UI_GRAPH),
                "prompt": json.dumps(_API_GRAPH),
            }
        }
        assert find_comfy_workflow(metadata) == _UI_GRAPH

    def test_old_pixlstash_files_with_api_graph_in_workflow_chunk_still_resolve(self):
        # Files generated before issue #628 embedded the API graph in the
        # workflow chunk; they must continue to display.
        metadata = {"png": {"workflow": json.dumps(_API_GRAPH)}}
        assert find_comfy_workflow(metadata) == _API_GRAPH

    def test_plain_text_prompt_is_not_misdetected_as_a_workflow(self):
        # Other tools store the literal text prompt under "prompt".
        text = "a cat riding a bicycle, masterpiece, 8k"
        assert find_comfy_workflow({"png": {"prompt": text}}) is None
        assert find_comfy_workflow({"prompt": text}) is None

    def test_json_but_non_workflow_prompt_value_is_rejected(self):
        # Even valid JSON under "prompt" is not a workflow unless it passes
        # is_comfy_workflow.
        metadata = {"png": {"prompt": json.dumps({"text": "a cat", "steps": 20})}}
        assert find_comfy_workflow(metadata) is None


# ===========================================================================
# What `extract_comfy_workflow_info` surfaces for the Recipe tab (#1313)
#
# The negative prompt itself is `extract_recipe_extras`' job, added and unit
# tested by B5 (`tests/test_comfyui_recipe_preflight.py`). What is asserted here
# is only what this branch added on top: that the workflow read SURFACES it, and
# that the seed is carried as text so a 64-bit one survives a JS `Number`.
# ===========================================================================

_SAMPLER_GRAPH = {
    "3": {
        "class_type": "KSampler",
        "inputs": {
            "seed": 18446744073709551615,
            "positive": ["6", 0],
            "negative": ["7", 0],
        },
    },
    "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "a castle on a hill"}},
    "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "blurry, watermark"}},
}


def test_the_workflow_read_surfaces_both_prompts():
    info = extract_comfy_workflow_info({"prompt": json.dumps(_SAMPLER_GRAPH)})
    assert info["positive_prompt"] == "a castle on a hill"
    assert info["negative_prompt"] == "blurry, watermark"


def test_a_ui_only_workflow_surfaces_no_negative_prompt():
    """`extract_recipe_extras` reads the API format only, so a UI graph has to
    report None rather than reach it with the wrong shape."""
    ui = {"nodes": [], "links": [], "last_node_id": 1}
    info = extract_comfy_workflow_info({"workflow": json.dumps(ui)})
    assert info["is_api_format"] is False
    assert info["negative_prompt"] is None


def test_the_seed_is_carried_as_text_so_a_64_bit_one_survives_javascript():
    """`2**64-1` through a JS Number comes back 18446744073709552000."""
    info = extract_comfy_workflow_info({"prompt": json.dumps(_SAMPLER_GRAPH)})
    assert info["seed_text"] == "18446744073709551615"
    assert int(info["seed_text"]) == info["seed"]


def test_a_loader_wired_into_nothing_is_not_credited():
    """A left-over UNET and LoRA no output reads never ran, so the picture was
    not made with them: crediting them showed a LoRA on a look that never
    loaded one."""
    graph = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "live.safetensors"}},
        "2": {
            "class_type": "KSampler",
            "inputs": {"seed": 1, "model": ["1", 0], "positive": ["6", 0]},
        },
        "3": {"class_type": "VAEDecode", "inputs": {"samples": ["2", 0]}},
        # A numeric pair is a widget value, not a link to node 8.
        "4": {
            "class_type": "SaveImage",
            "inputs": {"images": ["3", 0], "size": [8, 8]},
        },
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "a castle"}},
        "8": {"class_type": "UNETLoader", "inputs": {"unet_name": "dead.safetensors"}},
        "9": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "unused.safetensors", "model": ["8", 0]},
        },
    }
    result = extract_generation_info(graph)
    assert result["models"] == ["live.safetensors"]
    assert result["loras"] == []
    # The same LoRA wired into the sampler is credited.
    graph["2"]["inputs"]["model"] = ["9", 0]
    result = extract_generation_info(graph)
    assert result["models"] == ["dead.safetensors"]
    assert result["loras"] == ["unused.safetensors"]


def test_a_lora_feeding_an_unnamed_saver_is_still_credited():
    """A sampler that saves its own picture (Easy-Use's, with image_output
    "Save") is read by nothing and is named like no saver; beside a live
    branch, its LoRA must still count."""
    graph = {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "a.ckpt"},
        },
        "2": {"class_type": "KSampler", "inputs": {"seed": 1, "model": ["1", 0]}},
        "3": {"class_type": "PreviewImage", "inputs": {"images": ["2", 0]}},
        "4": {
            "class_type": "LoraLoader",
            "inputs": {"lora_name": "style.safetensors", "model": ["1", 0]},
        },
        "5": {"class_type": "easy kSampler", "inputs": {"model": ["4", 0]}},
    }
    assert extract_generation_info(graph)["loras"] == ["style.safetensors"]


def test_a_graph_of_loaders_alone_credits_them_all():
    """Nothing in it says what ran, so nothing is taken out."""
    graph = {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "a.ckpt"},
        },
        "2": {
            "class_type": "LoraLoader",
            "inputs": {"lora_name": "b.safetensors", "model": ["1", 0]},
        },
    }
    result = extract_generation_info(graph)
    assert result["models"] == ["a.ckpt"]
    assert result["loras"] == ["b.safetensors"]


def test_a_graph_with_no_seed_has_no_seed_text_rather_than_the_string_none():
    graph = {"9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "x"}}}
    info = extract_comfy_workflow_info({"prompt": json.dumps(graph)})
    assert info["seed"] is None and info["seed_text"] is None


# ===========================================================================
# The facts come from the graph that RAN, not the editor's view
#
# Reported against the shipped Recipe tab: "the prompt has nothing to do with
# reality, but Generate variants shows the correct one". Generate variants reads
# `GET /comfyui/pictures/{id}/recipe`, which uses the API `prompt` chunk; this
# read preferred the UI `workflow` chunk, whose text is recovered by mapping
# named inputs onto positional `widgets_values` and, failing that, taking the
# longest string in the node. A custom prompt-builder feeding the encoder is
# enough to make the two disagree completely.
# ===========================================================================

_EXECUTED = {
    "3": {
        "class_type": "KSampler",
        "inputs": {
            "seed": 777,
            "positive": ["6", 0],
            "negative": ["7", 0],
            "model": ["4", 0],
        },
    },
    "4": {
        "class_type": "CheckpointLoaderSimple",
        "inputs": {"ckpt_name": "realvisXL_v5.safetensors"},
    },
    "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "a castle on a hill"}},
    "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "blurry"}},
}

# The same graph as the editor stores it: the encoder's text arrives over a link
# from a builder node, so the encoder's own widget is empty and the only string
# to be found on the builder is its template.
_EDITOR_VIEW = {
    "last_node_id": 9,
    "last_link_id": 5,
    "nodes": [
        {
            "id": 3,
            "type": "KSampler",
            "inputs": [{"name": "positive", "link": 2, "type": "CONDITIONING"}],
            "widgets_values": [777, "randomize", 25],
        },
        {
            "id": 6,
            "type": "CLIPTextEncode",
            "inputs": [
                {"name": "clip", "link": 4},
                {"name": "text", "link": 5, "type": "STRING"},
            ],
            "widgets_values": [""],
        },
        {
            "id": 9,
            "type": "LoRACharacterPromptBuilder",
            "inputs": [],
            "widgets_values": ["wildcards_v3", "a template, not the prompt", "off"],
        },
    ],
    "links": [[5, 9, 0, 6, 1, "STRING"], [2, 6, 0, 3, 1, "CONDITIONING"]],
}

_BOTH_CHUNKS = {
    "png": {
        "workflow": json.dumps(_EDITOR_VIEW),
        "prompt": json.dumps(_EXECUTED),
    }
}


def test_the_prompt_is_the_one_that_ran_not_the_editors_longest_string():
    info = extract_comfy_workflow_info(_BOTH_CHUNKS)
    assert info["positive_prompt"] == "a castle on a hill"
    assert info["negative_prompt"] == "blurry"


def test_a_prompt_wired_from_a_builder_is_the_builders_own_text():
    """The executed graph of a builder-fed encoder holds a link, not a literal:
    the builder's text is all the file says, and the Recipe tab showed nothing."""
    executed = json.loads(json.dumps(_EXECUTED))
    executed["6"]["inputs"]["text"] = ["9", 0]
    executed["9"] = {
        "class_type": "LoRACharacterPromptBuilder",
        "inputs": {
            "seed": 5,
            "character_trigger_word": "",
            "character_description": "a plump gnome in a garden",
            "facial_expression": "Random",
            "outfit": ["7", 0],
        },
    }
    info = extract_comfy_workflow_info({"png": {"prompt": json.dumps(executed)}})
    assert info["positive_prompt"] == "a plump gnome in a garden"
    assert info["negative_prompt"] == "blurry"

    # A node whose only strings are a file and a choice says nothing: its
    # longest string is a path, and that would be stored as the prompt.
    executed["9"] = {
        "class_type": "LoadTextFile",
        "inputs": {
            "file_path": "prompts/portraits/long_list_v3.txt",
            "mode": "Random",
            # Several words, and still a file.
            "lora_name": "Realistic Vision v5 detail.safetensors",
        },
    }
    info = extract_comfy_workflow_info({"png": {"prompt": json.dumps(executed)}})
    assert info["positive_prompt"] is None


def test_the_models_and_seed_come_from_the_executed_graph_too():
    """The same defect, and the reason the fix is not scoped to the prompt: the
    editor's view surrenders these entirely."""
    info = extract_comfy_workflow_info(_BOTH_CHUNKS)
    assert info["models"] == ["realvisXL_v5.safetensors"]
    assert info["seed"] == 777


def test_the_graph_shown_is_still_the_editors_view():
    """Copy and Download exist so a workflow can be pasted back into ComfyUI,
    and the API graph is not what the editor opens."""
    info = extract_comfy_workflow_info(_BOTH_CHUNKS)
    assert info["is_api_format"] is False
    assert info["workflow"] == _EDITOR_VIEW


def test_a_file_with_only_an_editor_view_still_reads_what_it_can():
    """No `prompt` chunk: the editor's view is genuinely all there is, so the
    read falls back to it rather than reporting nothing.

    Drawn with the text on the encoder's own widget, which is where the UI walk
    is reliable - the point is that the fallback still runs, not that the
    heuristic behind it is good.
    """
    ui_only = {
        "last_node_id": 6,
        "last_link_id": 2,
        "nodes": [
            {
                "id": 3,
                "type": "KSampler",
                "inputs": [{"name": "positive", "link": 2, "type": "CONDITIONING"}],
                "widgets_values": [4242, "randomize", 25],
            },
            {
                "id": 6,
                "type": "CLIPTextEncode",
                "inputs": [{"name": "clip", "link": 1, "widget": {"name": "text"}}],
                "widgets_values": ["a lighthouse in fog"],
            },
        ],
        "links": [[2, 6, 0, 3, 1, "CONDITIONING"]],
    }
    info = extract_comfy_workflow_info({"png": {"workflow": json.dumps(ui_only)}})
    assert info["workflow"] == ui_only
    assert info["positive_prompt"] == "a lighthouse in fog"
    # `extract_recipe_extras` reads the API format only, so there is none.
    assert info["negative_prompt"] is None


# ===========================================================================
# The recipe finds a prompt wherever the Run popup would write one
#
# The recipe's reader and `workflow_io`'s detector used to disagree: a video
# graph (a `BasicGuider` fed by an encoder that is not a `CLIPTextEncode`) ran
# with a prompt the Run popup could set and the recipe then reported none, and
# a look with no prompt and no LoRA is listed nowhere.
# ===========================================================================

_VIDEO_GRAPH = {
    "14": {"class_type": "SamplerCustomAdvanced", "inputs": {"guider": ["16", 0]}},
    "16": {
        "class_type": "BasicGuider",
        "inputs": {"model": ["6", 0], "conditioning": ["104", 0]},
    },
    "104": {
        "class_type": "MiniMaxH3ImageToVideo",
        "inputs": {
            "prompt": "a lighthouse turning in fog",
            "width": 640,
            "clip": ["13", 0],
            "vae": ["11", 0],
            "first_frame": ["114", 0],
        },
    },
}


def test_a_video_graphs_prompt_is_read_off_its_own_encoder():
    info = extract_generation_info(_VIDEO_GRAPH)
    assert info["positive_prompt"] == "a lighthouse turning in fog"
    # The node the Run popup writes a prompt into is the one read back.
    assert detect_workflow_io(_VIDEO_GRAPH).positive_prompts == ("104",)


def test_an_edit_encoder_keeps_its_prompt_in_a_field_of_its_own():
    graph = {
        "3": {
            "class_type": "KSampler",
            "inputs": {"positive": ["6", 0], "negative": ["6", 1]},
        },
        "6": {
            "class_type": "TextEncodeBooguEdit",
            "inputs": {
                "prompt": "make it night",
                "negative_prompt": "daylight",
                "clip": ["1", 0],
            },
        },
    }
    assert extract_generation_info(graph)["positive_prompt"] == "make it night"
    # Never its positive: that is what the negative walk would otherwise find.
    assert extract_recipe_extras(graph)["negative_prompt"] == "daylight"


# A model with no negative prompt, wired as the MiniMax H3 Image graphs are: the
# guider's negative is a ConditioningZeroOut of the positive encoder's output.
_ZEROED_NEGATIVE = {
    "1": {
        "class_type": "CLIPLoader",
        "inputs": {"clip_name": "encoder.safetensors", "type": "minimax"},
    },
    "2": {"class_type": "VAELoader", "inputs": {"vae_name": "vae.safetensors"}},
    "3": {
        "class_type": "MiniMaxH3ImageConditioning",
        "inputs": {"clip": ["1", 0], "vae": ["2", 0], "prompt": "a red fox"},
    },
    "4": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["3", 0]}},
    "5": {
        "class_type": "CFGGuider",
        "inputs": {"positive": ["3", 0], "negative": ["4", 0], "cfg": 1.0},
    },
}


def test_a_zeroed_negative_reads_no_negative_prompt():
    """A negative that is ConditioningZeroOut is no negative prompt.

    The walk used to pass through the zeroing node, which takes the positive
    encoder's output, and report the positive text as the negative. The
    positive side reads as it did, and the run's own detection agrees that the
    graph has no negative prompt to write into.
    """
    graph = json.loads(json.dumps(_ZEROED_NEGATIVE))
    assert extract_generation_info(graph)["positive_prompt"] == "a red fox"
    assert extract_recipe_extras(graph)["negative_prompt"] is None
    assert detect_workflow_io(graph).negative_prompts == ()


def test_a_node_that_takes_clip_and_conditioning_is_walked_through_not_read():
    graph = {
        "3": {"class_type": "KSampler", "inputs": {"positive": ["8", 0]}},
        "8": {
            "class_type": "SomePackStyleApply",
            "inputs": {
                "text": "the style, not the prompt",
                "clip": ["1", 0],
                "conditioning": ["6", 0],
            },
        },
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "a castle"}},
    }
    assert extract_generation_info(graph)["positive_prompt"] == "a castle"


def test_the_editor_view_of_a_video_graph_reads_the_same_prompt():
    ui_only = {
        "last_node_id": 104,
        "last_link_id": 2,
        "nodes": [
            {
                "id": 16,
                "type": "BasicGuider",
                "inputs": [
                    {"name": "model", "link": 1, "type": "MODEL"},
                    {"name": "conditioning", "link": 2, "type": "CONDITIONING"},
                ],
            },
            {
                "id": 104,
                "type": "MiniMaxH3ImageToVideo",
                "inputs": [
                    {"name": "clip", "link": 3, "type": "CLIP"},
                    {"name": "prompt", "type": "STRING", "widget": {"name": "prompt"}},
                    {"name": "width", "type": "INT", "widget": {"name": "width"}},
                ],
                "widgets_values": ["a lighthouse turning in fog", 640],
            },
        ],
        "links": [[2, 104, 0, 16, 1, "CONDITIONING"]],
    }
    info = extract_generation_info(ui_only)
    assert info["positive_prompt"] == "a lighthouse turning in fog"


# ===========================================================================
# A recipe reads the prompt of a combine only where its branches agree
#
# A ConditioningCombine of two encoders used to read as no prompt at all, since
# the recipe's walk never followed conditioning_1 / conditioning_2. Branches
# carrying one prompt are that prompt; branches that disagree are none, and
# never the first branch's text picked over the second's.
# ===========================================================================


def _api_combine_recipe(first: dict, second: dict) -> dict:
    """An API graph whose sampler's positive is a combine of two encoders."""
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "m"}},
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": first["text"], "clip": ["1", 1]},
        },
        "3": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": second["text"], "clip": ["1", 1]},
        },
        "4": {
            "class_type": "ConditioningCombine",
            "inputs": {"conditioning_1": ["2", 0], "conditioning_2": ["3", 0]},
        },
        "5": {
            "class_type": "KSampler",
            "inputs": {"model": ["1", 0], "positive": ["4", 0], "seed": 1},
        },
        "6": {"class_type": "SaveImage", "inputs": {"images": ["5", 0]}},
    }


def test_a_combine_of_one_prompt_is_the_recipe_prompt():
    graph = _api_combine_recipe({"text": "a cat"}, {"text": "a cat"})
    assert extract_generation_info(graph)["positive_prompt"] == "a cat"


def test_a_combine_of_one_primitive_is_the_recipe_prompt():
    graph = _api_combine_recipe({"text": ["7", 0]}, {"text": ["7", 0]})
    graph["7"] = {
        "class_type": "PrimitiveStringMultiline",
        "inputs": {"value": "a cat"},
    }
    assert extract_generation_info(graph)["positive_prompt"] == "a cat"


def test_a_combine_of_different_prompts_is_no_recipe_prompt():
    graph = _api_combine_recipe({"text": "a cat"}, {"text": "oil painting"})
    assert extract_generation_info(graph)["positive_prompt"] is None


def test_a_ui_combine_of_one_prompt_is_the_recipe_prompt_and_disagreement_is_none():
    """The UI-format walk: a combine's branches agree, or the prompt is none."""
    from pixlstash.utils.comfyui_utilities import _follow_positive_ui

    def encoder(node_id, text_link):
        return {
            "id": node_id,
            "type": "CLIPTextEncode",
            "inputs": [{"name": "text", "type": "STRING", "link": text_link}],
            "widgets_values": [""],
        }

    def combine(branches):
        return {
            "id": 9,
            "type": "ConditioningCombine",
            "inputs": [
                {"name": f"conditioning_{i}", "type": "CONDITIONING", "link": link}
                for i, link in enumerate(branches, start=1)
            ],
            "widgets_values": [],
        }

    primitive = {
        "id": 1,
        "type": "PrimitiveStringMultiline",
        "inputs": [],
        "widgets_values": ["a cat"],
    }
    other = {
        "id": 3,
        "type": "PrimitiveStringMultiline",
        "inputs": [],
        "widgets_values": ["oil painting"],
    }
    node_map = {
        "1": primitive,
        "2": encoder(2, 10),
        "3": encoder(3, 11),
        "4": encoder(4, 12),
        "5": combine([20, 21]),
        "6": combine([22, 23]),
        "7": other,
    }
    link_map = {
        "10": "1",
        "11": "1",
        "12": "7",
        "20": "2",
        "21": "3",
        "22": "2",
        "23": "4",
    }
    # Both branches of "5" carry the primitive's text: one prompt.
    assert _follow_positive_ui("5", node_map, link_map) == "a cat"
    # "6": one branch is "a cat" and the other is "oil painting": no prompt.
    assert _follow_positive_ui("6", node_map, link_map) is None


def test_a_sampler_node_names_the_sampler_in_the_recipe_settings():
    """SamplerLCM has no `sampler_name` input: the class is the sampler, so a
    SamplerCustomAdvanced graph has to be read for it, or the recipe's Settings
    list shows no sampler (MiniMax H3 Image's built-ins)."""
    graph = json.loads(json.dumps(_ZEROED_NEGATIVE))
    graph["6"] = {
        "class_type": "SamplerLCM",
        "inputs": {"s_noise": 1.1, "s_noise_end": 0.9, "noise_clip_std": 0.0},
    }
    graph["7"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {"guider": ["5", 0], "sampler": ["6", 0]},
    }
    assert extract_recipe_extras(graph)["settings"]["sampler_name"] == "lcm"
    # A KSamplerSelect still names its own choice.
    graph["6"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    assert extract_recipe_extras(graph)["settings"]["sampler_name"] == "euler"
    # And wins over a sampler node that comes before it in the graph.
    graph = {"0": {"class_type": "SamplerLCM", "inputs": {}}, **graph}
    assert extract_recipe_extras(graph)["settings"]["sampler_name"] == "euler"


# ── what ComfyUI's own templates put between the words and the encoder ────────

_WORDS = "a red fox in fresh snow"
# The pieces those templates are built of, by the ids the cases below link to.
_TEMPLATE_NODES = {
    "words": make_node("PrimitiveStringMultiline", value=_WORDS),
    "style": make_node("PrimitiveStringMultiline", value="Pixel art,"),
    "system": make_node("PrimitiveStringMultiline", value="You rewrite a prompt."),
    "on": make_node("PrimitiveBoolean", value=True),
    "off": make_node("PrimitiveBoolean", value=False),
    # The words as they are, and inside the enhancer's instructions.
    "rewrite": make_node(
        "TextGenerateV2", prompt=["words", 0], system_prompt=["system", 0]
    ),
    "instructions": make_node(
        "StringReplace",
        string="Rewrite this: {prompt}",
        find="{prompt}",
        replace=["words", 0],
    ),
    "instructed": make_node("TextGenerate", prompt=["instructions", 0]),
    "joined": make_node(
        "StringConcatenate",
        string_a=["system", 0],
        string_b=["words", 0],
        delimiter=" ",
    ),
    "rewrite-joined": make_node("TextGenerate", prompt=["joined", 0]),
    "rewrite-nothing": make_node("TextGenerateV2", prompt="", image=["10", 0]),
    "styled": make_node(
        "StringConcatenate",
        string_a=["style", 0],
        string_b=["words", 0],
        delimiter=" ",
    ),
    "picked-line": make_node(
        "RegexExtract", string="You are one.\nYou are two.", regex_pattern="two"
    ),
    # What a model says of the picture, tidied as the face detailers do.
    "describe": make_node("TextGenerateV2", prompt="Describe it.", image=["10", 0]),
    "field": make_node("JsonExtractString", json_string=["describe", 0], key="a"),
    "lowered": make_node("CaseConverter", string=["field", 0], mode="lowercase"),
    "trimmed": make_node("StringTrim", string=["lowered", 0], mode="Both"),
    "reworded": make_node(
        "RegexReplace", string=["trimmed", 0], regex_pattern="her", replace="their"
    ),
}


def _switch(switch, on_true: str, on_false: str, kind="ComfySwitchNode") -> dict:
    return make_node(kind, switch=switch, on_true=[on_true, 0], on_false=[on_false, 0])


def _styled(half: str) -> dict:
    return make_node(
        "StringConcatenate",
        string_a=["style", 0],
        string_b=[half, 0],
        delimiter=" ",
    )


@pytest.mark.parametrize(
    "nodes, prompt",
    [
        pytest.param(
            {"text": make_node("PreviewAny", source=["words", 0])}, _WORDS, id="preview"
        ),
        pytest.param(
            {"text": _switch(True, "styled", "words")},
            f"Pixel art, {_WORDS}",
            id="style-joined-on",
        ),
        pytest.param(
            {"text": _switch(["off", 0], "styled", "words")}, _WORDS, id="switch-off"
        ),
        pytest.param(
            {"text": _switch(False, "style", "words", "ComfySoftSwitchNode")},
            _WORDS,
            id="soft-switch",
        ),
        # An enhancer that is on: the words, not its instructions.
        pytest.param(
            {
                "text": make_node("PreviewAny", source=["switch", 0]),
                "switch": _switch(["on", 0], "rewrite", "words"),
            },
            _WORDS,
            id="enhancer-on",
        ),
        pytest.param(
            {"text": _switch(True, "instructed", "words")}, _WORDS, id="instructed"
        ),
        pytest.param(
            {"text": _switch(True, "rewrite-joined", "words")},
            _WORDS,
            id="instructions-joined-on",
        ),
        # No side to tell the words from the instructions, or no words at all.
        pytest.param(
            {"text": make_node("PreviewAny", source=["rewrite-joined", 0])},
            None,
            id="instructions-alone",
        ),
        pytest.param(
            {
                "text": make_node("TextGenerate", prompt=["shown", 0]),
                "shown": make_node("PreviewAny", source=["joined", 0]),
            },
            None,
            id="instructions-behind-a-preview",
        ),
        pytest.param(
            {"text": _switch(True, "rewrite-nothing", "words")},
            None,
            id="enhancer-without-words",
        ),
        # A switch the file does not say the state of: only where both agree.
        pytest.param(
            {"text": _switch(["6", 0], "rewrite", "words")}, _WORDS, id="both-agree"
        ),
        pytest.param(
            {"text": _switch(["6", 0], "style", "words")}, None, id="sides-differ"
        ),
        # The words with a text the file does not hold: the words alone.
        pytest.param(
            {
                "text": make_node(
                    "StringConcatenate",
                    string_a=["picked-line", 0],
                    string_b=["words", 0],
                )
            },
            _WORDS,
            id="joined-to-a-regex-result",
        ),
        pytest.param(
            {"text": _styled("reworded")}, "Pixel art,", id="joined-to-a-description"
        ),
        pytest.param(
            {
                "text": _styled("firm"),
                "firm": _switch(True, "reworded", "trimmed"),
            },
            "Pixel art,",
            id="joined-to-either-description",
        ),
        # No model on either side: what the switch turned on changes the words.
        pytest.param(
            {
                "text": _switch(True, "painted", "words"),
                "painted": make_node(
                    "StringReplace", string=["words", 0], find="red", replace="blue"
                ),
            },
            _WORDS.replace("red", "blue"),
            id="switched-to-a-replacement",
        ),
        # A model on one side only is an enhancer, and the words are the text.
        pytest.param(
            {"text": _styled("either"), "either": _switch(True, "rewrite", "words")},
            f"Pixel art, {_WORDS}",
            id="joined-to-enhanced-words",
        ),
        pytest.param(
            {
                "text": make_node(
                    "StringReplace",
                    string="a <animal> in fresh snow",
                    find="<animal>",
                    replace="red fox",
                )
            },
            _WORDS,
            id="replace",
        ),
    ],
)
def test_the_prompt_is_read_through_what_comfyui_templates_wire_it_with(nodes, prompt):
    """ComfyUI's templates put a switch and a preview between the words and the
    encoder, for a prompt enhancer that can be turned on and off. The recipe
    shows the person's words, never the enhancer's instructions."""
    encoder = make_node("CLIPTextEncode", text=["text", 0], clip=["1", 1])
    graph = make_graph(extra={**_TEMPLATE_NODES, **nodes, "2": encoder})
    assert extract_generation_info(graph)["positive_prompt"] == prompt


@pytest.mark.parametrize(
    "extra, seed",
    [
        pytest.param(sampler_fed("seed", "90", node), 7, id=node["class_type"])
        for node in (
            make_node("PrimitiveInt", value=7),
            make_node("SeedNode", seed=7),
            make_node("Seed (rgthree)", seed=7),
            make_node("easy seed", seed=7),
        )
    ]
    + [
        # What a calculation makes of a number is not in the file.
        pytest.param(
            sampler_fed("seed", "90", make_node("ComfyMathExpression", value=7)),
            None,
            id="calculated",
        ),
        pytest.param(
            {"5": advanced_sampler(noise_seed=7) | {"class_type": "SamplerCustom"}},
            7,
            id="SamplerCustom",
        ),
        # Wan 2.2: two samplers, and the one that goes on from the other's
        # latent comes first in the file.
        pytest.param(
            {
                "5": advanced_sampler(
                    add_noise="disable", noise_seed=0, latent_image=["70", 0]
                ),
                "70": advanced_sampler(noise_seed=7),
            },
            7,
            id="second-sampler-first",
        ),
        # LTX-2: an upscale pass of its own, with noise and a fixed seed.
        pytest.param(
            {
                "5": make_node(
                    "SamplerCustomAdvanced", noise=["71", 0], latent_image=["72", 0]
                ),
                "71": make_node("RandomNoise", noise_seed=42),
                "72": make_node("LTXVLatentUpsampler", samples=["73", 0]),
                "73": make_node("SamplerCustomAdvanced", noise=["74", 0]),
                "74": make_node("RandomNoise", noise_seed=7),
            },
            7,
            id="upscale-noise-first",
        ),
        # The first sampler takes its noise from elsewhere: the second's seed.
        pytest.param(
            {
                "5": advanced_sampler(noise_seed=7, latent_image=["70", 0]),
                "70": make_node("SamplerCustomAdvanced", noise=["71", 0]),
                "71": make_node("DisableNoise"),
            },
            7,
            id="only-the-second-has-a-seed",
        ),
    ],
)
def test_the_seed_is_the_one_the_picture_was_made_with(extra, seed):
    """A seed can be wired in from a seed node, and a sampler that goes on from
    another one's latent holds a seed nothing was made with."""
    assert extract_generation_info(make_graph(extra=extra))["seed"] == seed


def _paid(**inputs) -> dict:
    """A paid node that turns words into a picture, and the node that saves it."""
    return {
        "1": {"class_type": "GeminiNanoBanana2V2", "inputs": inputs},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
    }


_LOADED = {"class_type": "LoadImage", "inputs": {"image": "a.png"}}


@pytest.mark.parametrize(
    "graph, prompt, seed",
    [
        (_paid(prompt="a red kite", seed=7), "a red kite", 7),
        (
            _paid(**{"model": "m", "model.prompt": "a red kite", "model.seed": 7}),
            "a red kite",
            7,
        ),
        # Instructions for the picture model are not the prompt.
        (_paid(prompt="a red kite", system_prompt="be bold"), "a red kite", None),
        # The saved picture is also compared with the one it was made from.
        (
            {
                **_paid(**{"prompt": "a red kite", "images.image_1": ["2", 0]}),
                "2": _paid(prompt="a plain sky")["1"],
                "3": {
                    "class_type": "ImageCompare",
                    "inputs": {"image_a": ["2", 0], "image_b": ["9", 0]},
                },
            },
            "a red kite",
            None,
        ),
        # A picture node before it only made its reference.
        (
            {
                **_paid(**{"prompt": "a red kite", "seed": 7, "image": ["2", 0]}),
                "2": _paid(prompt="a plain sky", seed=3)["1"],
            },
            "a red kite",
            7,
        ),
        # Resized on the way to the save node, and a video.
        (
            {
                "1": _paid(prompt="a red kite", seed=7)["1"],
                "2": {"class_type": "ImageScaleBy", "inputs": {"image": ["1", 0]}},
                "3": {"class_type": "CreateVideo", "inputs": {"images": ["2", 0]}},
                "9": {"class_type": "SaveVideo", "inputs": {"video": ["3", 0]}},
            },
            "a red kite",
            7,
        ),
        # Nothing is saved: the picture shown is the one, and a text about it
        # is none.
        (
            {
                **_paid(prompt="a red kite", seed=7),
                "9": {"class_type": "PreviewImage", "inputs": {"images": ["1", 0]}},
                "3": {"class_type": "ClaudeNode", "inputs": {"image": ["1", 0]}},
            },
            "a red kite",
            7,
        ),
        # Shown on the way, which is not the picture that is saved.
        (
            {
                **_paid(**{"prompt": "a red kite", "seed": 7, "image": ["2", 0]}),
                "2": _paid(prompt="a plain sky", seed=3)["1"],
                "3": {"class_type": "PreviewImage", "inputs": {"images": ["2", 0]}},
            },
            "a red kite",
            7,
        ),
        # The same, resized before it is shown.
        (
            {
                **_paid(**{"prompt": "a red kite", "seed": 7, "image": ["2", 0]}),
                "2": _paid(prompt="a plain sky", seed=3)["1"],
                "3": {"class_type": "ImageScaleBy", "inputs": {"image": ["2", 0]}},
                "4": {"class_type": "PreviewImage", "inputs": {"images": ["3", 0]}},
            },
            "a red kite",
            7,
        ),
        # Made as large as another picture, which gives it only its size.
        (
            {
                "1": _paid(prompt="a red kite", seed=7)["1"],
                "2": _paid(prompt="a plain sky", seed=3)["1"],
                "3": {"class_type": "GetImageSize", "inputs": {"image": ["2", 0]}},
                "4": {
                    "class_type": "ImageScale",
                    "inputs": {"image": ["1", 0], "width": ["3", 0], "height": 512},
                },
                "9": {"class_type": "SaveImage", "inputs": {"images": ["4", 0]}},
            },
            "a red kite",
            7,
        ),
        # A pack's size node gives the size and the picture itself.
        (
            {
                "1": _paid(prompt="a red kite", seed=7)["1"],
                "2": {
                    "class_type": "GetImageSizeAndCount",
                    "inputs": {"image": ["1", 0]},
                },
                "9": {"class_type": "SaveImage", "inputs": {"images": ["2", 0]}},
            },
            "a red kite",
            7,
        ),
        # Nothing is saved, and a size nobody asks for is no picture either.
        (
            {
                **_paid(prompt="a red kite", seed=7),
                "9": {"class_type": "PreviewImage", "inputs": {"images": ["1", 0]}},
                "3": {"class_type": "GetImageSize", "inputs": {"image": ["1", 0]}},
            },
            "a red kite",
            7,
        ),
        # Two pictures from two prompts: the file does not say which it is.
        (
            {
                **_paid(prompt="a red kite", seed=7),
                "2": _paid(prompt="a plain sky", seed=3)["1"],
                "8": {"class_type": "SaveImage", "inputs": {"images": ["2", 0]}},
            },
            None,
            None,
        ),
        # The same, where the first save node hands its picture on.
        (
            {
                **_paid(**{"prompt": "a red kite", "seed": 7, "image": ["8", 0]}),
                "2": _paid(prompt="a plain sky", seed=3)["1"],
                "8": {"class_type": "SaveImage", "inputs": {"images": ["2", 0]}},
            },
            None,
            None,
        ),
        # A sampler made the picture, and its words are not in the file.
        (
            {
                **_paid(prompt="a red kite", seed=7, image=["2", 0]),
                "2": {"class_type": "KSampler", "inputs": {"positive": ["5", 0]}},
            },
            None,
            None,
        ),
    ],
    ids=[
        "prompt",
        "model-prompt",
        "instructions",
        "compared",
        "reference",
        "video",
        "only-shown",
        "shown-on-the-way",
        "shown-after-a-resize",
        "size-of-another",
        "size-and-picture",
        "shown-and-measured",
        "two-pictures",
        "saved-on-the-way",
        "sampler",
    ],
)
def test_a_paid_node_s_own_prompt_and_seed_are_the_picture_s(graph, prompt, seed):
    info = extract_generation_info(graph)
    assert (info["positive_prompt"], info["seed"]) == (prompt, seed)


@pytest.mark.parametrize(
    "asked, prompt",
    [
        ({"prompt": "a kite", "system_prompt": "Write a prompt."}, "a kite"),
        (
            {"model.prompt": "a kite", "model.system_prompt": "Write a prompt."},
            "a kite",
        ),
        # With no instructions beside it the prompt can hold them.
        ({"prompt": "Write a prompt about a kite.", "system_prompt": ""}, None),
        ({"prompt": "Write a prompt about a kite."}, None),
    ],
)
@pytest.mark.parametrize("writer", ["ClaudeNode", "GeminiNodeV3", "OpenAIChatNodeV2"])
def test_what_a_paid_language_model_is_told_is_not_the_prompt(writer, asked, prompt):
    graph = _paid(prompt=["2", 0])
    graph["2"] = {"class_type": writer, "inputs": {**asked, "image": ["3", 0]}}
    graph["3"] = _LOADED
    # Its answer is also shown, and the answer is no picture.
    graph["4"] = {"class_type": "PreviewAny", "inputs": {"source": ["2", 0]}}
    assert extract_generation_info(graph)["positive_prompt"] == prompt

    # Put behind typed words, those are what the file says.
    graph["1"]["inputs"]["prompt"] = ["5", 0]
    graph["5"] = {
        "class_type": "StringConcatenate",
        "inputs": {"string_a": "a red kite", "string_b": ["2", 0], "delimiter": ", "},
    }
    assert extract_generation_info(graph)["positive_prompt"] == "a red kite"


@pytest.mark.parametrize(
    "declared",
    [("add_noise", "noise_seed"), ("noise_seed",), ()],
    ids=["declared", "seed-declared", "bare-array"],
)
def test_the_editor_view_skips_the_seed_of_a_sampler_that_adds_no_noise(declared):
    def sampler(node_id: int, add_noise: str, seed: int) -> dict:
        return {
            "id": node_id,
            "type": "KSamplerAdvanced",
            "inputs": [{"name": n, "widget": {"name": n}} for n in declared],
            "widgets_values": [add_noise, seed, "fixed", 20],
        }

    nodes = [sampler(1, "disable", 0), sampler(2, "enable", 7)]
    graph = {"nodes": nodes, "links": []}
    assert extract_generation_info(graph)["seed"] == 7
    # With no other sampler its seed is all there is to show.
    lone = {"nodes": [sampler(1, "disable", 3)], "links": []}
    assert extract_generation_info(lone)["seed"] == 3


def test_the_editor_view_reads_the_picture_s_sampler_before_a_decoder_s():
    seed = {"name": "seed", "widget": {"name": "seed"}}
    nodes = [
        {"id": 1, "type": "SamplerCustom", "widgets_values": [True, 3, "fixed", 1]},
        {"id": 2, "type": "KSampler", "inputs": [seed], "widgets_values": [7]},
    ]
    assert extract_generation_info({"nodes": nodes, "links": []})["seed"] == 7
    # On its own it is the picture's.
    assert extract_generation_info({"nodes": nodes[:1], "links": []})["seed"] == 3
