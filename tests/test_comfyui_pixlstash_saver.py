"""Handling of graphs that end in a ComfyUI-PixlStash saver node.

``PixlStashPictureSaver`` does not write a file for PixlStash to collect: it
uploads straight into the vault over the API and reports the picture ids it
created in its history entry, alongside ``type: "temp"`` previews of images
that are, by then, already imported.

Treating it as "no save node" made Generate Variants refuse the whole class of
workflows built around the node pack. Treating its previews as ordinary outputs
would re-download and re-import pictures the node had just imported, which
dedups to nothing and so loses the stack placement, the source lineage and the
import event. Both are covered here.
"""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import pixlstash.services.comfyui_service as comfyui_service
from pixlstash.services import comfyui_recipe_service
from pixlstash.services import face_passes
from pixlstash.services import workflow_run_service
from pixlstash.event_types import EventType
from pixlstash.scoring.likeness_ranking_cache import LikenessRankingCache

CKPT = "PixlStashCheckpointLoader"
BUILT_IN_WORKFLOWS = (
    Path(__file__).resolve().parents[1] / "pixlstash/data/comfyui-workflows/built-in"
)

SAVER_GRAPH = {
    "3": {"class_type": "KSampler", "inputs": {"seed": 1}},
    "9": {"class_type": "PixlStashPictureSaver", "inputs": {"filename_prefix": "v"}},
}


def _history(outputs: dict) -> dict:
    return {"prompt-1": {"outputs": outputs, "status": {"status_str": "success"}}}


class TestGraphInspection:
    def test_the_saver_counts_as_an_output_node(self):
        assert comfyui_service._extract_output_node_ids(SAVER_GRAPH, {}) == ["9"]

    def test_the_advanced_saver_is_collected_beside_a_plain_one(self):
        graph = {
            "9": _node("SaveImage", images=["5", 0], filename_prefix="x"),
            "10": _node(
                "SaveImageAdvanced",
                images=["6", 0],
                filename_prefix="x",
                format="png",
                **{"format.bit_depth": "8-bit"},
            ),
        }
        assert comfyui_service._extract_output_node_ids(graph, {}) == ["9", "10"]


def _node(class_type: str, **inputs) -> dict:
    return {"class_type": class_type, "inputs": inputs}


def _why(graph: dict, **run) -> dict:
    """``{node_id: why}`` for every node the policy refuses."""
    return {
        entry["node_id"]: entry["why"]
        for entry in comfyui_service.pixlstash_node_refusals(graph, **run)
    }


# The strictest run and the most permissive one. A node allowed under STRICT is
# allowed everywhere; one refused under OPEN is refused everywhere.
STRICT: dict = {}
OPEN = {
    "library_ids": {
        "project": {3: "Holiday"},
        "set": {4: "Holiday"},
        "character": {5: "Holiday"},
    },
    "picture_loader": True,
    "from_file": True,
}


class TestNodePolicy:
    """Each ComfyUI-PixlStash class has its own answer (#1521), both ways."""

    def test_digest_loaders_searches_and_gates_run_everywhere(self):
        for cls in (
            "PixlStashAdapterLoader",
            "PixlStashVAELoader",
            "PixlStashCLIPLoader",
            "PixlStashLikenessSearch",
            "PixlStashSemanticSearch",
            "PixlStashFaceLikenessGate",
            "PixlStashPictureLikenessGate",
        ):
            assert _why({"9": _node(cls)}, **STRICT) == {}, cls

    def test_a_library_loader_runs_when_its_id_is_in_this_library(self):
        for cls, field, kind, library_id in (
            ("PixlStashProjectLoader", "pixlstash_project", "project", 3),
            ("PixlStashSetLoader", "pixlstash_set", "set", 4),
            ("PixlStashCharacterLoader", "pixlstash_character", "character", 5),
        ):
            graph = {"9": _node(cls, **{field: f"Holiday #{library_id}"})}
            assert comfyui_service.library_ids_named(graph) == {kind: {library_id}}
            assert _why(graph, library_ids={kind: {library_id: "Holiday"}}) == {}
            # The same id under another kind is no answer, and nor is the same
            # id under another name: ids start at 1 in every library.
            other = "set" if kind != "set" else "project"
            for present in (
                {other: {library_id: "Holiday"}},
                {kind: {library_id: "Portraits"}},
            ):
                refused = comfyui_service.pixlstash_node_refusals(
                    graph, library_ids=present
                )
                assert [(e["why"], e["kind"], e["id"]) for e in refused] == [
                    ("not_in_library", kind, library_id)
                ], (cls, present)

    def test_a_library_loader_with_no_choice_names_nothing_to_check(self):
        graph = {"9": _node("PixlStashSetLoader", pixlstash_set="(loading…)")}
        assert comfyui_service.library_ids_named(graph) == {}
        assert _why(graph, **STRICT) == {}

    def test_a_wired_library_choice_cannot_be_checked_so_is_refused(self):
        graph = {"9": _node("PixlStashProjectLoader", pixlstash_project=["1", 0])}
        assert _why(graph, **OPEN) == {"9": "unreadable_id"}

    def test_the_picture_loader_runs_only_where_the_run_feeds_it(self):
        graph = {"9": _node("PixlStashPictureLoader", picture_ids="1,2")}
        assert _why(graph, picture_loader=True) == {}
        assert _why(graph, **{**OPEN, "picture_loader": False}) == {
            "9": "picks_its_own_picture"
        }
        # The run's half: a loader it did not write ids into is refused.
        assert [
            e["why"] for e in comfyui_service.unfed_picture_loaders(graph, set())
        ] == ["picks_its_own_picture"]
        assert comfyui_service.unfed_picture_loaders(graph, {"9"}) == []

    def test_the_checkpoint_loader_runs_only_from_a_stored_file(self):
        graph = {"9": _node("PixlStashCheckpointLoader", checkpoint_id="12")}
        assert _why(graph, from_file=True) == {}
        assert _why(graph, **{**OPEN, "from_file": False}) == {
            "9": "per_hub_checkpoint"
        }

    def test_a_picture_loader_runs_on_ids_that_say_they_are_this_librarys(self):
        # Unfed, from any source: what Open in ComfyUI and the node's picker
        # write, read back out of a picture (#1912).
        def loader(**inputs):
            return {"9": _node("PixlStashPictureLoader", **inputs)}

        own = loader(picture_ids="7, 12", library="lib-here")
        assert comfyui_service.own_picture_ids(own["9"], "lib-here") == [7, 12]
        assert _why(own, library_uuid="lib-here") == {}
        refused = {"9": "picks_its_own_picture"}
        # Another library's ids, ids that name no library, and no library to
        # be: an id alone starts at 1 everywhere.
        assert _why(own, library_uuid="lib-other") == refused
        assert _why(loader(picture_ids="7"), library_uuid="lib-here") == refused
        assert _why(loader(picture_ids="7", library=""), library_uuid="") == refused
        assert _why(own, library_uuid=None) == refused
        # No id at all picks pictures by the loader's own sort, whoever's.
        for ids in ("", " , ", "7,x", "-3", ["4", 0], None):
            graph = loader(picture_ids=ids, library="lib-here")
            assert comfyui_service.own_picture_ids(graph["9"], "lib-here") == [], ids
            assert _why(graph, library_uuid="lib-here") == refused, ids

    def test_a_checkpoint_loader_runs_on_an_id_that_says_it_is_this_shelfs(self):
        def loader(**inputs):
            return {"9": _node("PixlStashCheckpointLoader", **inputs)}

        own = loader(checkpoint_id="12", shelf="shelf-here")
        assert comfyui_service.own_checkpoint_id(own["9"], "shelf-here") == "12"
        assert _why(own, shelf_uuid="shelf-here") == {}
        refused = {"9": "per_hub_checkpoint"}
        assert _why(own, shelf_uuid="shelf-other") == refused
        assert _why(own) == refused
        assert _why(loader(checkpoint_id="12"), shelf_uuid="shelf-here") == refused
        assert _why(loader(checkpoint_id="12", shelf=""), shelf_uuid="") == refused
        for row in ("", "x", "1 2", "007", "0", ["4", 0]):
            graph = loader(checkpoint_id=row, shelf="shelf-here")
            assert _why(graph, shelf_uuid="shelf-here") == refused, row

    def test_the_saver_is_refused_until_swapped_and_runs_as_save_image(self):
        graph = {
            "9": {
                **_node(
                    "PixlStashPictureSaver",
                    images=["3", 0],
                    filename_prefix="v",
                    save_workflow=True,
                    pixlstash_set=["8", 1],
                ),
                "_meta": {"title": "Keep"},
            }
        }
        assert _why(graph, **OPEN) == {"9": "imports_itself"}
        assert comfyui_service.swap_pixlstash_savers(graph) == ["9"]
        assert graph["9"] == {
            "class_type": "SaveImage",
            "inputs": {"images": ["3", 0], "filename_prefix": "v"},
            "_meta": {"title": "Keep"},
        }
        assert _why(graph, **STRICT) == {}

    def test_a_saver_whose_output_is_read_is_not_swapped(self):
        # SaveImage has no output to hand on, so the swap would break the link.
        graph = {
            "9": _node("PixlStashPictureSaver", images=["3", 0]),
            "10": _node("ShowText", text=["9", 0]),
        }
        assert comfyui_service.swap_pixlstash_savers(graph) == []
        assert _why(graph, **OPEN) == {"9": "imports_itself"}

    def test_a_saver_with_no_images_is_not_swapped(self):
        graph = {"9": _node("PixlStashPictureSaver", filename_prefix="v")}
        assert comfyui_service.swap_pixlstash_savers(graph) == []
        assert _why(graph, **OPEN) == {"9": "imports_itself"}

    def test_a_pack_node_without_an_entry_stays_refused(self):
        graph = {"9": _node("PixlStashSomethingNew")}
        assert _why(graph, **OPEN) == {"9": "no_policy"}

    @pytest.mark.parametrize(
        "path",
        sorted(BUILT_IN_WORKFLOWS.glob("*.json")),
        ids=lambda path: path.stem,
    )
    def test_every_built_in_workflow_may_run_its_pack_nodes(self, path):
        # A built-in that uses a pack node the policy does not know shows
        # "Will not run" on every machine.
        graph = json.loads(path.read_text(encoding="utf-8"))
        assert _why(graph, **STRICT) == {}

    @pytest.mark.parametrize(
        "class_type", ["PixlStashLocalLightnessMatch", "PixlStashLayoutTextEncode"]
    )
    def test_image_and_text_pack_nodes_run_anywhere(self, class_type):
        assert _why({"9": _node(class_type)}, **STRICT) == {}

    def test_an_ordinary_graph_and_a_lookalike_are_not_pack_nodes(self):
        graph = {
            "3": _node("KSampler"),
            "8": _node("NotPixlStashSaver"),
            "9": _node("SaveImage"),
        }
        assert _why(graph, **STRICT) == {}
        assert comfyui_service.swap_pixlstash_savers(graph) == []


class TestOpeningWithPackNodes:
    """``swap_in_pack_nodes``: what Open in ComfyUI puts in a graph."""

    INFO = {
        "SaveImage": {"display_name": "Save Image"},
        "PixlStashPictureSaver": {
            "input": {
                "required": {
                    "images": ["IMAGE"],
                    "filename_prefix": ["STRING", {"default": "comfyui"}],
                    "save_workflow": ["BOOLEAN", {"default": True}],
                },
                "optional": {"pixlstash_set": ["PIXLSTASH_SET", {}]},
            },
            "display_name": "PixlStash Picture Saver",
        },
        "PixlStashVideoSaver": {
            "input": {
                "required": {
                    "video": ["VIDEO", {}],
                    "filename_prefix": ["STRING", {"default": "video/comfyui"}],
                    "format": ["COMFY_DYNAMICCOMBO_V3", {}],
                    "save_workflow": ["BOOLEAN", {"default": True}],
                }
            },
        },
        "PixlStashAdapterLoader": {
            "input": {
                "required": {"model": ["MODEL", {}], "adapter_sha256": ["STRING", {}]},
                "optional": {"strength_model": ["FLOAT", {"default": 1.0}]},
            },
            "output": ["MODEL", "CLIP", "STRING"],
        },
    }

    @staticmethod
    def _swap(graph, info=None, digests=None):
        return comfyui_recipe_service.swap_in_pack_nodes(
            graph,
            TestOpeningWithPackNodes.INFO if info is None else info,
            (digests or {}).get,
        )

    def test_a_save_image_becomes_the_picture_saver_on_the_same_inputs(self):
        graph = {
            "9": {
                **_node("SaveImage", images=["3", 0], filename_prefix="v"),
                "_meta": {"title": "Save Image"},
            }
        }
        assert self._swap(graph) == [
            {"node_id": "9", "was": "SaveImage", "now": "PixlStashPictureSaver"}
        ]
        assert graph["9"] == {
            "class_type": "PixlStashPictureSaver",
            "inputs": {
                "filename_prefix": "v",
                "save_workflow": True,
                "images": ["3", 0],
            },
            # The stock node's own name gives way; a title the owner wrote stays.
            "_meta": {"title": "PixlStash Picture Saver"},
        }
        # And a run of it submits the stock saver again: one import, not two.
        assert comfyui_service.swap_pixlstash_savers(graph) == ["9"]
        assert graph["9"]["class_type"] == "SaveImage"
        assert graph["9"]["inputs"] == {"filename_prefix": "v", "images": ["3", 0]}

    def test_a_title_the_owner_wrote_is_kept(self):
        graph = {
            "9": {**_node("SaveImage", images=["3", 0]), "_meta": {"title": "Keep"}}
        }
        self._swap(graph)
        assert graph["9"]["_meta"] == {"title": "Keep"}

    def test_a_save_video_becomes_the_video_saver_and_runs_as_save_video(self):
        inputs = {
            "video": ["7", 0],
            "filename_prefix": "video/v",
            "format": "mp4",
            "format.codec": "h264",
        }
        graph = {"9": _node("SaveVideo", **inputs)}
        assert [s["now"] for s in self._swap(graph)] == ["PixlStashVideoSaver"]
        assert graph["9"]["inputs"] == {**inputs, "save_workflow": True}
        assert _why(graph, **OPEN) == {"9": "imports_itself"}
        assert comfyui_service.swap_pixlstash_savers(graph) == ["9"]
        assert graph["9"] == _node("SaveVideo", **inputs)
        assert _why(graph, **STRICT) == {}

    def test_a_setting_the_video_saver_lacks_takes_its_default(self):
        # A current ComfyUI's Save Video has a `codec` the pack's saver does
        # not: the saver encodes with its own default rather than staying out.
        graph = {
            "9": _node(
                "SaveVideo",
                video=["7", 0],
                format="auto",
                **{"format.codec": "auto", "codec": "auto", "codec.crf": 23},
            )
        }
        assert [s["now"] for s in self._swap(graph)] == ["PixlStashVideoSaver"]
        assert graph["9"]["inputs"] == {
            "video": ["7", 0],
            "filename_prefix": "video/comfyui",
            "format": "auto",
            "format.codec": "auto",
            "save_workflow": True,
        }

    def test_a_saver_is_left_where_the_pack_cannot_stand_in_for_it(self):
        # A wire the pack's saver has no place for, nothing wired in to save,
        # and a ComfyUI without the pack.
        old = _node("SaveVideo", video=["7", 0], codec=["6", 0])
        unwired = _node("SaveImage", filename_prefix="v")
        graph = {"8": dict(old), "9": dict(unwired)}
        assert self._swap(graph) == []
        assert graph == {"8": old, "9": unwired}
        wired = {"9": _node("SaveImage", images=["3", 0])}
        assert self._swap(wired, info={"SaveImage": {}}) == []
        assert wired["9"]["class_type"] == "SaveImage"

    def test_a_lora_loader_loads_by_digest_only_a_file_the_shelf_can_name(self):
        graph = {
            "2": _node(
                "LoraLoaderModelOnly", lora_name="a.safetensors", model=["1", 0]
            ),
            "5": _node(
                "LoraLoaderModelOnly", lora_name="b.safetensors", model=["2", 0]
            ),
            "6": _node("LoraLoaderModelOnly", lora_name=["4", 0], model=["5", 0]),
        }
        untouched = {key: dict(graph[key]) for key in ("5", "6")}
        swapped = self._swap(graph, digests={"a.safetensors": "d" * 64})
        assert [(s["node_id"], s["now"]) for s in swapped] == [
            ("2", "PixlStashAdapterLoader")
        ]
        assert graph["2"]["inputs"] == {
            "strength_model": 1.0,
            "adapter_sha256": "d" * 64,
            "model": ["1", 0],
        }
        assert {key: graph[key] for key in ("5", "6")} == untouched

    ID_LOADERS = {
        "LoadImage": {"display_name": "Load Image"},
        "PixlStashPictureLoader": {
            "input": {
                "required": {"picture_ids": ["STRING", {"default": ""}]},
                "optional": {
                    "library": ["STRING", {"default": ""}],
                    "pixlstash_set": ["PIXLSTASH_SET", {"forceInput": True}],
                },
            },
            "output": ["IMAGE", "MASK", "PIXLSTASH_PROJECT"],
            "display_name": "PixlStash Picture Loader",
        },
        "PixlStashCheckpointLoader": {
            "input": {
                "required": {"checkpoint_id": ["STRING", {"default": ""}]},
                "optional": {"shelf": ["STRING", {"default": ""}]},
            },
            "output": ["MODEL", "CLIP", "VAE"],
        },
    }

    def test_a_diffusion_model_loads_off_the_shelf_as_a_checkpoint(self):
        """The pack's checkpoint loader hands on MODEL first, so it stands in
        for Load Diffusion Model on the shelf's row, but not where the stock
        loader casts the weights and this pack's loader has no cast."""
        info = {**self.INFO, **self.ID_LOADERS}
        known = {"checkpoint_id": {"u.safetensors": "8"}.get, "shelf_uuid": "s"}
        unet = _node("UNETLoader", unet_name="u.safetensors", weight_dtype="default")
        graph = {"1": dict(unet), "5": _node("KSampler", model=["1", 0])}
        swapped = comfyui_recipe_service.swap_in_pack_nodes(
            graph, info, {}.get, **known
        )
        assert [(s["was"], s["now"]) for s in swapped] == [("UNETLoader", CKPT)]
        assert graph["1"] == _node(CKPT, checkpoint_id="8", shelf="s")
        assert graph["5"]["inputs"] == {"model": ["1", 0]}
        cast = {"1": _node("UNETLoader", unet_name="u.safetensors", weight_dtype="fp8")}
        assert (
            comfyui_recipe_service.swap_in_pack_nodes(cast, info, {}.get, **known) == []
        )

    def test_a_cast_goes_with_the_file_onto_a_pack_loader_that_can_cast(self):
        """Wrong if the owner's fp8 choice is dropped, or if an uncast loader
        gains a cast it never had."""
        loader = json.loads(json.dumps(self.ID_LOADERS[CKPT]))
        loader["input"]["optional"]["weight_dtype"] = [
            ["default", "fp8_e4m3fn", "fp8_e4m3fn_fast", "fp8_e5m2"],
            {"default": "default"},
        ]
        info = {**self.INFO, **self.ID_LOADERS, CKPT: loader}
        known = {"checkpoint_id": {"u.safetensors": "8"}.get, "shelf_uuid": "s"}
        cast = {
            "1": _node(
                "UNETLoader", unet_name="u.safetensors", weight_dtype="fp8_e4m3fn_fast"
            )
        }
        swapped = comfyui_recipe_service.swap_in_pack_nodes(cast, info, {}.get, **known)
        assert [(s["was"], s["now"]) for s in swapped] == [("UNETLoader", CKPT)]
        assert cast["1"]["inputs"] == {
            "checkpoint_id": "8",
            "shelf": "s",
            "weight_dtype": "fp8_e4m3fn_fast",
        }
        plain = {
            "1": _node("UNETLoader", unet_name="u.safetensors", weight_dtype="default")
        }
        comfyui_recipe_service.swap_in_pack_nodes(plain, info, {}.get, **known)
        assert plain["1"]["inputs"]["weight_dtype"] == "default"
        # A cast wired in from another node has nowhere to go: stock it stays.
        wired = {
            "1": _node("UNETLoader", unet_name="u.safetensors", weight_dtype=["5", 0])
        }
        assert (
            comfyui_recipe_service.swap_in_pack_nodes(wired, info, {}.get, **known)
            == []
        )

    @staticmethod
    def _stock():
        return {
            "1": _node("CheckpointLoaderSimple", ckpt_name="a.safetensors"),
            "2": {
                **_node("LoadImage", image="a.png", upload="image"),
                "_meta": {"title": "Load Image"},
            },
            "3": _node("VAEEncode", pixels=["2", 0], vae=["1", 2]),
        }

    def _swap_ids(self, graph, info=None, **known):
        known = {
            "pictures": {"2": 41},
            "library_uuid": "lib-here",
            "checkpoint_id": {"a.safetensors": "7"}.get,
            "shelf_uuid": "shelf-here",
            **known,
        }
        return comfyui_recipe_service.swap_in_pack_nodes(
            graph,
            {**self.INFO, **self.ID_LOADERS} if info is None else info,
            {}.get,
            **known,
        )

    def test_the_id_loaders_are_swapped_in_with_whose_the_id_is(self):
        graph = self._stock()
        assert self._swap_ids(graph) == [
            {"node_id": "1", "was": "CheckpointLoaderSimple", "now": CKPT},
            {"node_id": "2", "was": "LoadImage", "now": "PixlStashPictureLoader"},
        ]
        assert graph["1"] == _node(CKPT, checkpoint_id="7", shelf="shelf-here")
        # The file it named and its upload widget go; the wired filters the
        # pack's loader also takes are not made up.
        assert graph["2"] == {
            **_node("PixlStashPictureLoader", picture_ids="41", library="lib-here"),
            "_meta": {"title": "PixlStash Picture Loader"},
        }
        # What read them reads them where it did.
        assert graph["3"] == self._stock()["3"]
        # And what was put in is what a run accepts back.
        assert (
            comfyui_service.pixlstash_node_refusals(
                graph, library_uuid="lib-here", shelf_uuid="shelf-here"
            )
            == []
        )

    def test_an_id_loader_is_never_swapped_in_without_what_it_needs(self):
        stock = self._stock()
        # Not asked to swap either, or with no library or shelf to say whose
        # an id is.
        for known in (
            {"pictures": None, "checkpoint_id": None},
            {"library_uuid": None, "shelf_uuid": None},
            {"library_uuid": "", "shelf_uuid": ""},
        ):
            graph = self._stock()
            assert self._swap_ids(graph, **known) == [], known
            assert graph == stock
        # A pack from before the widget that says whose the id is: the id
        # would not be trusted again, so the stock node stays.
        old_pack = json.loads(json.dumps({**self.INFO, **self.ID_LOADERS}))
        del old_pack["PixlStashPictureLoader"]["input"]["optional"]["library"]
        del old_pack["PixlStashCheckpointLoader"]["input"]["optional"]
        # One whose outputs are not the stock node's, and a ComfyUI without.
        other = json.loads(json.dumps({**self.INFO, **self.ID_LOADERS}))
        other["PixlStashPictureLoader"]["output"] = ["MASK", "IMAGE"]
        other["PixlStashCheckpointLoader"]["output"] = ["MODEL"]
        for info in (old_pack, other, self.INFO):
            graph = self._stock()
            assert self._swap_ids(graph, info=info) == []
            assert graph == stock

    def test_a_load_image_the_library_holds_no_picture_of_opens_empty(self):
        """A Load Image whose picture the library is not known to hold opens
        as an empty Picture Loader to browse in, whether or not ComfyUI holds
        its file. Wrong if it stays a Load Image."""
        info = json.loads(json.dumps({**self.INFO, **self.ID_LOADERS}))
        for listed in ([["a.png"], {}], [["b.png"], {}], None):
            if listed is None:
                info["LoadImage"].pop("input", None)
            else:
                info["LoadImage"]["input"] = {"required": {"image": listed}}
            for image in ("a.png", "a.png [output]", "a.png [temp]"):
                graph = self._stock()
                graph["2"]["inputs"]["image"] = image
                assert self._swap_ids(graph, info=info, pictures={})[1] == {
                    "node_id": "2",
                    "was": "LoadImage",
                    "now": "PixlStashPictureLoader",
                }, (listed, image)
                assert graph["2"]["inputs"] == {
                    "picture_ids": "",
                    "library": "lib-here",
                }
        # Not asked to swap pictures at all: no Load Image is.
        graph = self._stock()
        assert len(self._swap_ids(graph, info=info, pictures=None)) == 1
        assert graph["2"] == self._stock()["2"]
        # A file name wired in from another node would be dropped: it stays,
        # unless the library's picture is known.
        wired = self._stock()
        wired["2"]["inputs"]["image"] = ["9", 0]
        graph = json.loads(json.dumps(wired))
        assert len(self._swap_ids(graph, info=info, pictures={})) == 1
        assert graph["2"] == wired["2"]
        self._swap_ids(graph, info=info)
        assert graph["2"]["inputs"]["picture_ids"] == "41"

    def test_every_swap_reads_as_the_stock_node_for_a_layout(self):
        # A layout is matched on the stock classes, so which of a pair the
        # graph holds on the day does not drop it.
        stock = {
            **self._stock(),
            "4": _node("LoraLoader", lora_name="x.safetensors", model=["1", 0]),
            "9": _node("SaveImage", images=["3", 0], filename_prefix="v"),
            "m1": _node("UNETLoader", unet_name="u.safetensors"),
        }
        swapped = json.loads(json.dumps(stock))
        info = {**self.INFO, **self.ID_LOADERS}
        done = comfyui_recipe_service.swap_in_pack_nodes(
            swapped,
            info,
            {"x.safetensors": "d" * 64}.get,
            pictures={"2": 41},
            library_uuid="lib-here",
            checkpoint_id={"a.safetensors": "7", "u.safetensors": "8"}.get,
            shelf_uuid="shelf-here",
        )
        assert {s["node_id"] for s in done} == {"1", "2", "4", "9", "m1"}
        classes = comfyui_recipe_service.SWAPPED_CLASSES
        structure = workflow_run_service.graph_structure
        assert structure(swapped) != structure(stock)
        assert structure(swapped, classes) == structure(stock, classes)
        # Wired another way it is another layout, whatever the classes.
        swapped["3"]["inputs"]["vae"] = ["1", 0]
        assert structure(swapped, classes) != structure(stock, classes)


class TestReadingPackLoadersAsStock:
    """A graph saved from ComfyUI holds the pack's model loaders; the screens
    that change models read each as the stock loader of its file."""

    ROWS = {("130", "this-shelf"): "unet.safetensors"}
    DIGESTS = {
        "a" * 64: "vae.safetensors",
        "b" * 64: "t5.safetensors",
        "c" * 64: "clip_l.safetensors",
    }

    def _read(self, graph):
        return comfyui_recipe_service.as_stock_loaders(
            graph,
            lambda row, shelf: self.ROWS.get((row, shelf)),
            self.DIGESTS.get,
        )

    def test_each_model_loader_reads_as_the_stock_one_of_its_file(self):
        graph = {
            "1": {
                "class_type": CKPT,
                "inputs": {"checkpoint_id": "130", "shelf": "this-shelf"},
            },
            "2": {
                "class_type": "PixlStashVAELoader",
                "inputs": {"vae_sha256": "A" * 64},
            },
            "3": {
                "class_type": "PixlStashCLIPLoader",
                "inputs": {
                    "clip_sha256": "b" * 64,
                    "clip_sha256_2": "c" * 64,
                    "type": "flux",
                },
            },
            "4": {"class_type": "KSampler", "inputs": {"model": ["1", 0]}},
        }
        read, done = self._read(graph)
        # Only its MODEL is read: a diffusion model's loader.
        assert read["1"] == {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": "unet.safetensors", "weight_dtype": "default"},
        }
        assert read["2"]["inputs"] == {"vae_name": "vae.safetensors"}
        assert read["3"] == {
            "class_type": "DualCLIPLoader",
            "inputs": {
                "clip_name1": "t5.safetensors",
                "clip_name2": "clip_l.safetensors",
                "type": "flux",
            },
        }
        assert read["4"] is graph["4"]
        assert {d["node_id"] for d in done} == {"1", "2", "3"}
        # The graph it was handed is left as it was.
        assert graph["1"]["class_type"] == CKPT

        # Its CLIP read too: the whole checkpoint's loader.
        graph["5"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": ["1", 1]}}
        assert self._read(graph)[0]["1"] == {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "unet.safetensors"},
        }

    def test_a_cast_the_swap_carried_reads_back_onto_the_stock_loader(self):
        """Wrong if an fp8 pack loader reads back uncast: every later run and
        save of the graph would load the model at full size."""
        graph = {
            "1": {
                "class_type": CKPT,
                "inputs": {
                    "checkpoint_id": "130",
                    "shelf": "this-shelf",
                    "weight_dtype": "fp8_e4m3fn_fast",
                },
            },
            "4": {"class_type": "KSampler", "inputs": {"model": ["1", 0]}},
        }
        assert self._read(graph)[0]["1"]["inputs"] == {
            "unet_name": "unet.safetensors",
            "weight_dtype": "fp8_e4m3fn_fast",
        }

    def test_a_loader_naming_no_file_of_this_shelf_stays(self):
        graph = {
            # Another shelf's row, and one with no shelf: not this hub's ids.
            "1": {
                "class_type": CKPT,
                "inputs": {"checkpoint_id": "130", "shelf": "another-shelf"},
            },
            "2": {"class_type": CKPT, "inputs": {"checkpoint_id": "130"}},
            "3": {
                "class_type": "PixlStashVAELoader",
                "inputs": {"vae_sha256": "d" * 64},
            },
        }
        read, done = self._read(graph)
        assert read == graph and done == []


class TestHistoryExtraction:
    def test_picture_ids_are_parsed_from_the_comma_joined_string(self):
        payload = _history(
            {
                "9": {
                    "images": [{"filename": "v_00001.png", "type": "temp"}],
                    "picture_ids": ["41,42"],
                }
            }
        )
        assert comfyui_service._extract_pixlstash_picture_ids(
            payload, "prompt-1", ["9"]
        ) == [41, 42]

    def test_no_saver_node_reports_none_not_an_empty_list(self):
        # None means "no PixlStash saver ran, import the images normally".
        payload = _history({"9": {"images": [{"filename": "out_00001.png"}]}})
        assert (
            comfyui_service._extract_pixlstash_picture_ids(payload, "prompt-1", None)
            is None
        )

    def test_a_saver_that_imported_nothing_new_reports_an_empty_list(self):
        # Every image was a duplicate of one already in the vault. Distinct from
        # None: there is still nothing to download.
        payload = _history(
            {
                "9": {
                    "images": [{"filename": "v_00001.png", "type": "temp"}],
                    "picture_ids": [""],
                }
            }
        )
        assert (
            comfyui_service._extract_pixlstash_picture_ids(payload, "prompt-1", None)
            == []
        )

    def test_saver_previews_are_not_offered_for_import(self):
        payload = _history(
            {
                "9": {
                    "images": [{"filename": "v_00001.png", "type": "temp"}],
                    "picture_ids": ["41"],
                }
            }
        )
        assert (
            comfyui_service._extract_comfyui_output_images(payload, "prompt-1", None)
            == []
        )

    def test_a_sibling_save_image_is_still_imported(self):
        # Mixed graph: the SaveImage output is ours to collect, the saver's is
        # not, and both have to end up in the same new_ids set downstream.
        payload = _history(
            {
                "8": {"images": [{"filename": "out_00001.png"}]},
                "9": {
                    "images": [{"filename": "v_00001.png", "type": "temp"}],
                    "picture_ids": ["41"],
                },
            }
        )
        images = comfyui_service._extract_comfyui_output_images(
            payload, "prompt-1", None
        )
        assert [img["filename"] for img in images] == ["out_00001.png"]


class _FakeVault:
    def __init__(self):
        self.events = []
        self.likeness_rankings = LikenessRankingCache()

    def notify(self, event_type, payload):
        self.events.append((event_type, payload))


class _FakeServer:
    def __init__(self):
        self.vault = _FakeVault()


class TestOutputProcessing:
    def _run(
        self,
        monkeypatch,
        images,
        pixlstash_ids,
        imported=(),
        duplicates=(),
        source=None,
        **kwargs,
    ):
        server = _FakeServer()
        if source is not None:
            # The source's row is read for its reference folder; none here.
            server.vault.db = SimpleNamespace(run_immediate_read_task=lambda fn: None)
        calls = {
            "downloads": 0,
            "stacked": None,
            "sourced": None,
            "filed": None,
            "person": None,
        }

        monkeypatch.setattr(
            comfyui_service,
            "_wait_for_comfyui_outputs",
            lambda *a, **kw: (images, pixlstash_ids),
        )

        def fake_download(base_url, entry):
            calls["downloads"] += 1
            return b"png-bytes", ".png"

        monkeypatch.setattr(comfyui_service, "_download_comfyui_image", fake_download)
        monkeypatch.setattr(
            comfyui_service,
            "_import_comfyui_outputs",
            lambda *a, **kw: (list(imported), list(duplicates)),
        )
        monkeypatch.setattr(
            comfyui_service, "_held_before", lambda srv, ids, started: list(ids)
        )
        monkeypatch.setattr(
            comfyui_service,
            "_assign_outputs_to_lora_people",
            lambda srv, people, ids: calls.__setitem__("person", (people, ids)),
        )
        monkeypatch.setattr(
            comfyui_service,
            "_assign_outputs_to_stack_front",
            lambda srv, stack_id, ids: calls.__setitem__("stacked", (stack_id, ids)),
        )
        monkeypatch.setattr(
            comfyui_service,
            "_set_source_picture_id_on_pictures",
            lambda srv, src, ids: calls.__setitem__("sourced", (src, ids)),
        )
        monkeypatch.setattr(
            comfyui_service, "_copy_set_and_project_assignments", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            comfyui_service,
            "_set_run_workflow_id",
            lambda srv, workflow_id, ids, version=None: calls.__setitem__(
                "filed", (workflow_id, ids, version)
            ),
        )

        comfyui_service._process_comfyui_outputs(
            server, "http://comfy", "prompt-1", ["9"], 7, source, **kwargs
        )
        return server, calls

    def test_detail_face_then_draws_the_skin_detail_on_what_the_run_made(
        self, monkeypatch
    ):
        """Only with a spec, a source and pictures kept (not held)."""
        seen = []
        monkeypatch.setattr(
            comfyui_service.skin_detail_service,
            "then_on_outputs",
            lambda srv, pinned, src, ids, spec: seen.append((src, ids, spec)),
        )
        out = [{"filename": "out_00001.png", "subfolder": "", "type": "output"}]
        spec = {"1": {"set_id": 2}}
        self._run(monkeypatch, out, None, imported=[40], source=5, skin_detail=spec)
        assert seen == [(5, [40], spec)]
        seen.clear()
        self._run(monkeypatch, out, None, imported=[40], source=5)
        self._run(monkeypatch, out, None, imported=[40], skin_detail=spec)
        assert seen == []

    @staticmethod
    def _ending(event):
        """``(run_id, status)`` of a ``PLUGIN_PROGRESS`` event."""
        event_type, payload = event
        assert event_type == EventType.PLUGIN_PROGRESS
        return payload["run_id"], payload["status"]

    def test_a_manual_workflows_run_files_what_it_made_on_it(self, monkeypatch):
        """Imported and saver-reported pictures both; a plain run files none."""
        _server, calls = self._run(
            monkeypatch,
            images=[{"filename": "out_00001.png", "subfolder": "", "type": "output"}],
            pixlstash_ids=[41],
            imported=[40],
            run_workflow_id="manual:" + "a" * 32,
            run_workflow_version=3,
        )
        # With the version of its document the run submitted.
        assert calls["filed"] == ("manual:" + "a" * 32, [40, 41], 3)
        _server, calls = self._run(
            monkeypatch, images=[], pixlstash_ids=[41], imported=[]
        )
        assert calls["filed"] is None

    def test_what_the_run_made_is_of_the_person_whose_lora_it_loaded(self, monkeypatch):
        """Imported and saver-reported both; a duplicate keeps the people it has."""
        _server, calls = self._run(
            monkeypatch,
            images=[{"filename": "out_00001.png", "subfolder": "", "type": "output"}],
            pixlstash_ids=[41],
            imported=[40],
            duplicates=[39],
            lora_character_ids=[5],
        )
        assert calls["person"] == ([5], [40, 41])
        # Some new, one the library had: the run completed and says so.
        assert "also made a picture" in _server.vault.events[-1][1]["notice"]
        _server, calls = self._run(
            monkeypatch, images=[], pixlstash_ids=[41], imported=[]
        )
        assert calls["person"] == (None, [41])

    def test_ids_reported_by_the_saver_are_stacked_and_announced(self, monkeypatch):
        server, calls = self._run(
            monkeypatch,
            images=[],
            pixlstash_ids=[41, 42],
        )
        assert calls["downloads"] == 0
        assert calls["stacked"] == (7, [41, 42])
        assert calls["sourced"] == (None, [41, 42])
        # The import, then the end of the run: the order a tab following the
        # run needs, so its row leaves once the pictures are there.
        assert server.vault.events[0] == (
            EventType.PICTURE_IMPORTED,
            {"ids": [41, 42], "source": "ui", "change_kind": "added"},
        )
        assert [self._ending(event) for event in server.vault.events[1:]] == [
            ("comfyui-prompt-1", "completed")
        ]

    def test_a_mixed_graph_merges_both_sets_of_ids(self, monkeypatch):
        _server, calls = self._run(
            monkeypatch,
            images=[{"filename": "out_00001.png", "subfolder": "", "type": "output"}],
            pixlstash_ids=[41],
            imported=[40],
        )
        assert calls["downloads"] == 1
        assert calls["stacked"] == (7, [40, 41])

    def test_a_saver_run_with_no_new_pictures_emits_no_import_event(self, monkeypatch):
        # All duplicates. Nothing to stack, nothing to announce, and crucially
        # not reported as "ComfyUI finished without outputs" either.
        server, calls = self._run(monkeypatch, images=[], pixlstash_ids=[])
        assert calls["downloads"] == 0
        assert calls["stacked"] is None
        # The run still ended, and its row must not wait for a picture that
        # is never coming.
        assert [self._ending(event) for event in server.vault.events] == [
            ("comfyui-prompt-1", "completed")
        ]

    @staticmethod
    def _files(*names):
        return [{"filename": n, "subfolder": "", "type": "output"} for n in names]

    def test_a_file_no_library_holds_is_told_and_not_imported(self, monkeypatch):
        """``SaveImageAdvanced`` writes EXR on request. Taken as it came, it
        became a video that never plays."""
        server, calls = self._run(
            monkeypatch, images=self._files("a_00001_.exr"), pixlstash_ids=None
        )
        assert calls["downloads"] == 0
        [event] = server.vault.events
        assert self._ending(event) == ("comfyui-prompt-1", "failed")
        assert "cannot import .exr files" in event[1]["message"]

    def test_a_run_that_saved_both_keeps_the_picture_and_tells(self, monkeypatch):
        server, calls = self._run(
            monkeypatch,
            images=self._files("a_00001_.png", "a_00001_.exr", "a_00002_.EXR"),
            pixlstash_ids=None,
            imported=[40],
        )
        assert calls["downloads"] == 1
        ending = server.vault.events[-1]
        assert self._ending(ending) == ("comfyui-prompt-1", "completed")
        assert "cannot import .exr files" in ending[1]["notice"]
        assert "2 files" in ending[1]["notice"]

    def test_a_genuinely_empty_run_still_reports_failure(self, monkeypatch):
        # No saver ran and nothing was written: the pre-existing failure path
        # must not be swallowed by the new "ids is not None" branch.
        server, _calls = self._run(monkeypatch, images=[], pixlstash_ids=None)
        assert [event for event, _payload in server.vault.events] == [
            EventType.PLUGIN_PROGRESS
        ]
        assert self._ending(server.vault.events[0]) == ("comfyui-prompt-1", "failed")

    def test_an_empty_run_reports_the_outputs_comfyui_dropped(self, monkeypatch):
        # ComfyUI accepted the prompt but dropped the save output at validation;
        # its reason, not "finished without outputs", is what the owner sees.
        server, _calls = self._run(
            monkeypatch,
            images=[],
            pixlstash_ids=None,
            rejected="KSamplerAdvanced (node 94): sampler_name: 'res_2s' not in []",
        )
        assert server.vault.events[0][1]["message"] == (
            "KSamplerAdvanced (node 94): sampler_name: 'res_2s' not in []"
        )

    def test_a_finished_run_with_no_outputs_stops_waiting(self, monkeypatch):
        monkeypatch.setattr(
            comfyui_service, "_fetch_comfyui_history", lambda *a: _history({})
        )
        monkeypatch.setattr(
            comfyui_service.time,
            "sleep",
            lambda _s: (_ for _ in ()).throw(AssertionError("kept polling")),
        )
        assert comfyui_service._wait_for_comfyui_outputs(
            "http://comfy", "prompt-1", ["9"]
        ) == ([], None)


class TestVideoSavers:
    """A video saver's file is collected as a ``SaveImage``'s is."""

    def test_a_video_saver_is_the_output_node_and_a_preview_is_not(self):
        graph = {
            "7": _node("SaveVideo", video=["6", 0], filename_prefix="video/out"),
            "8": _node("PreviewImage", images=["5", 0]),
        }
        assert comfyui_service._extract_output_node_ids(graph, {}) == ["7"]

    def test_a_saved_video_is_listed_for_download(self):
        # What ComfyUI's history holds for SaveVideo: the file under `images`.
        payload = _history(
            {
                "7": {
                    "images": [
                        {
                            "filename": "out_00001_.mp4",
                            "subfolder": "video",
                            "type": "output",
                        }
                    ],
                    "animated": [True],
                }
            }
        )
        assert comfyui_service._extract_comfyui_output_images(
            payload, "prompt-1", ["7"]
        ) == [{"filename": "out_00001_.mp4", "subfolder": "video", "type": "output"}]

    def test_a_video_helper_suite_file_is_listed_for_download(self):
        # VHS_VideoCombine reports under `gifs`, with fields of its own.
        payload = _history(
            {
                "7": {
                    "gifs": [
                        {
                            "filename": "AnimateDiff_00001.mp4",
                            "subfolder": "",
                            "type": "output",
                            "format": "video/h264-mp4",
                        }
                    ]
                }
            }
        )
        assert comfyui_service._extract_comfyui_output_images(
            payload, "prompt-1", ["7"]
        ) == [{"filename": "AnimateDiff_00001.mp4", "subfolder": "", "type": "output"}]

    def test_a_video_helper_suite_preview_is_not_collected(self):
        # `save_output` off: a `temp` file its author chose not to keep. The
        # SaveImage beside it is still the run's output.
        payload = _history(
            {
                "7": {"gifs": [{"filename": "AnimateDiff_00001.mp4", "type": "temp"}]},
                "8": {"images": [{"filename": "out_00001_.png"}]},
            }
        )
        images = comfyui_service._extract_comfyui_output_images(
            payload, "prompt-1", ["7", "8"]
        )
        assert [image["filename"] for image in images] == ["out_00001_.png"]

    def test_an_animation_keeps_its_frames_and_a_video_latent_is_one_video(self):
        # AnimateDiff's frames are a batch of pictures; pinned to 1, the run
        # would save a one-frame video. A video latent counts frames in
        # `length`, so its batch is still how many videos.
        graph = {
            "1": _node("EmptyLatentImage", width=512, height=512, batch_size=16),
            "2": _node("EmptyHunyuanLatentVideo", length=33, batch_size=2),
            "7": _node("VHS_VideoCombine", images=["1", 0], filename_prefix="out"),
        }
        assert workflow_run_service.pin_batch_size(graph) == ["2"]
        assert graph["1"]["inputs"]["batch_size"] == 16
        assert graph["2"]["inputs"]["batch_size"] == 1
        # Saving pictures, the same batch is how many pictures: pinned.
        graph["7"] = _node("SaveImage", images=["1", 0], filename_prefix="out")
        assert workflow_run_service.pin_batch_size(graph) == ["1"]


class TestWaitingOutARun:
    """The budget is for a prompt ComfyUI has let go of, not for the run."""

    @staticmethod
    def _clock(monkeypatch, histories, queued):
        """Each poll advances a fake clock past the budget; *histories* are
        the history answers in order, *queued* the queue's answers in order."""
        now = [0.0]
        monkeypatch.setattr(comfyui_service.time, "time", lambda: now[0])
        monkeypatch.setattr(
            comfyui_service.time,
            "sleep",
            lambda _s: now.__setitem__(0, now[0] + 400),
        )
        asked = []

        def fake_queued(base_url, prompt_id, after):
            asked.append(prompt_id)
            return queued.pop(0), after + 1

        monkeypatch.setattr(comfyui_service, "_comfyui_prompt_queued", fake_queued)
        monkeypatch.setattr(
            comfyui_service, "_fetch_comfyui_history", lambda *a: histories.pop(0)
        )
        return asked

    def test_a_prompt_still_in_the_queue_is_waited_for_past_the_budget(
        self, monkeypatch
    ):
        done = _history({"7": {"images": [{"filename": "out_00001_.mp4"}]}})
        asked = self._clock(monkeypatch, [{}, {}, {}, done], [True, True, True])
        images, _ids = comfyui_service._wait_for_comfyui_outputs(
            "http://comfy", "prompt-1", ["7"]
        )
        assert [image["filename"] for image in images] == ["out_00001_.mp4"]
        assert asked == ["prompt-1"] * 3

    def test_a_prompt_comfyui_no_longer_has_is_a_stopped_run(self, monkeypatch):
        """In neither the queue nor the history: taken off the queue before
        its turn, or lost to a restart. Said so, not "finished"."""
        asked = self._clock(monkeypatch, [{}, {}], [False])
        with pytest.raises(comfyui_service.ComfyUIRunStopped, match="no longer has"):
            comfyui_service._wait_for_comfyui_outputs("http://comfy", "prompt-1", ["7"])
        assert asked == ["prompt-1"]

    def test_the_apps_own_abort_is_noticed_at_once(self, monkeypatch):
        """Abort clears ComfyUI's queue, and a prompt that was waiting in it
        never reaches the history: its poller asks the queue on its next pass
        rather than at its next check, so the run is said to have stopped
        before the owner has started the next one."""
        asked = []
        monkeypatch.setattr(
            comfyui_service,
            "_comfyui_prompt_queued",
            lambda *a: asked.append(1) or (False, 1),
        )
        monkeypatch.setattr(comfyui_service, "_fetch_comfyui_history", lambda *a: {})
        monkeypatch.setattr(
            comfyui_service.requests,
            "post",
            lambda *a, **k: type("R", (), {"status_code": 200, "text": ""})(),
        )
        # The first pass finds nothing and sleeps; the abort lands meanwhile.
        # A second sleep means the abort went unnoticed.
        slept = []

        def abort_while_asleep(_s):
            assert not slept, "kept waiting after the queue was cleared"
            slept.append(1)
            comfyui_service._comfyui_abort("http://comfy")

        monkeypatch.setattr(comfyui_service.time, "sleep", abort_while_asleep)
        with pytest.raises(comfyui_service.ComfyUIRunStopped):
            comfyui_service._wait_for_comfyui_outputs(
                "http://comfy", "prompt-1", None, timeout_s=3600
            )
        assert asked == [1]

    @pytest.mark.parametrize("status, cleared", [(200, True), (500, False)])
    def test_only_a_queue_that_was_cleared_sends_the_pollers_to_ask(
        self, monkeypatch, status, cleared
    ):
        """A clear ComfyUI refused emptied nothing, so there is nothing new
        for a poller to learn from the queue."""
        monkeypatch.setattr(
            comfyui_service.requests,
            "post",
            lambda *a, **k: type("R", (), {"status_code": status, "text": ""})(),
        )
        before = comfyui_service._queue_cleared
        assert (
            comfyui_service._comfyui_abort("http://comfy")["queue_cleared"] is cleared
        )
        assert (comfyui_service._queue_cleared != before) is cleared

    def test_a_clear_that_never_reached_comfyui_sends_nobody(self, monkeypatch):
        def refuse(*a, **k):
            raise comfyui_service.requests.ConnectionError("refused")

        monkeypatch.setattr(comfyui_service.requests, "post", refuse)
        before = comfyui_service._queue_cleared
        comfyui_service._comfyui_abort("http://comfy")
        assert comfyui_service._queue_cleared == before

    def test_a_prompt_in_the_history_with_no_ending_finishes_empty(self, monkeypatch):
        # ComfyUI still has it on record, so it ran: nothing to import, and
        # the caller says "finished without outputs".
        unfinished = {"prompt-1": {"outputs": {}}}
        self._clock(monkeypatch, [unfinished, unfinished], [False])
        assert comfyui_service._wait_for_comfyui_outputs(
            "http://comfy", "prompt-1", ["7"]
        ) == ([], None)

    def test_a_history_read_that_fails_once_does_not_end_the_run(self, monkeypatch):
        """A busy ComfyUI can be slow to answer one poll while the run goes on."""
        done = _history({"7": {"images": [{"filename": "out_00001_.png"}]}})
        answers = [comfyui_service.requests.ReadTimeout("slow"), done]

        def get(url, **kwargs):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return type("R", (), {"status_code": 200, "json": lambda self: answer})()

        monkeypatch.setattr(comfyui_service.requests, "get", get)
        monkeypatch.setattr(comfyui_service.time, "sleep", lambda _s: None)
        images, _ids = comfyui_service._wait_for_comfyui_outputs(
            "http://comfy", "prompt-1", ["7"]
        )
        assert [image["filename"] for image in images] == ["out_00001_.png"]

    def test_a_comfyui_that_stops_answering_ends_the_wait_after_a_queue_interval(
        self, monkeypatch
    ):
        def refuse(*a, **k):
            raise comfyui_service.requests.ConnectionError("refused")

        now = [0.0]
        monkeypatch.setattr(comfyui_service.time, "time", lambda: now[0])
        monkeypatch.setattr(
            comfyui_service.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)
        )
        monkeypatch.setattr(comfyui_service.requests, "get", refuse)
        with pytest.raises(comfyui_service.HTTPException, match="stopped answering"):
            comfyui_service._wait_for_comfyui_outputs(
                "http://comfy", "prompt-1", None, timeout_s=30.0
            )
        assert now[0] >= 30.0

    def test_a_prompt_that_finishes_as_it_leaves_the_queue_is_collected(
        self, monkeypatch
    ):
        """The queue is asked BEFORE the history is read. The other way round,
        a prompt that finishes between the two reads is in neither answer and
        its video is never collected."""
        done = _history({"7": {"images": [{"filename": "out_00001_.mp4"}]}})
        asked = self._clock(monkeypatch, [], [False])
        # The prompt finishes at the moment the queue is asked about it.
        monkeypatch.setattr(
            comfyui_service,
            "_fetch_comfyui_history",
            lambda *a: done if asked else {},
        )
        images, _ids = comfyui_service._wait_for_comfyui_outputs(
            "http://comfy", "prompt-1", ["7"]
        )
        assert [image["filename"] for image in images] == ["out_00001_.mp4"]

    @pytest.mark.parametrize(
        "queue, held",
        [
            ({"queue_running": [[3, "prompt-1", {}]], "queue_pending": []}, True),
            ({"queue_running": [], "queue_pending": [[4, "prompt-1", {}]]}, True),
            ({"queue_running": [[3, "other", {}]], "queue_pending": []}, False),
            # Not an answer about the prompt at all: not known to be gone.
            ([], True),
        ],
    )
    def test_the_queue_is_read_for_the_prompt(self, monkeypatch, queue, held):
        class _Response:
            def raise_for_status(self):
                return None

            def json(self):
                return queue

        monkeypatch.setattr(
            comfyui_service.requests, "get", lambda *a, **k: _Response()
        )
        monkeypatch.setattr(comfyui_service, "_queue_reads", {})
        queued, _number = comfyui_service._comfyui_prompt_queued(
            "http://comfy", "prompt-1", 0
        )
        assert queued is held

    def test_a_queue_that_cannot_be_read_does_not_abandon_the_run(self, monkeypatch):
        def refuse(*a, **k):
            raise comfyui_service.requests.ConnectionError("refused")

        monkeypatch.setattr(comfyui_service.requests, "get", refuse)
        monkeypatch.setattr(comfyui_service, "_queue_reads", {})
        queued, _number = comfyui_service._comfyui_prompt_queued(
            "http://comfy", "prompt-1", 0
        )
        assert queued is True

    @staticmethod
    def _comfyui(monkeypatch, queue: dict) -> list[str]:
        """ComfyUI answering every ``GET /queue`` with *queue*, read as it is
        when asked; the URLs asked, in order."""
        asked = []

        def get(url, **_kwargs):
            asked.append(url)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: queue)

        monkeypatch.setattr(comfyui_service.requests, "get", get)
        return asked

    @staticmethod
    def _done(prompt_id: str) -> dict:
        return {
            prompt_id: {
                "outputs": {"7": {"images": [{"filename": f"{prompt_id}.png"}]}}
            }
        }

    def test_runs_waited_on_at_one_comfyui_share_its_queue_read(self, monkeypatch):
        """ComfyUI's answer carries every queued graph: read once per run, a
        batch of runs has it send them all once per run."""
        prompts = ["prompt-1", "prompt-2", "prompt-3"]
        asked = self._comfyui(
            monkeypatch,
            {
                "queue_running": [],
                "queue_pending": [[n, p, {}] for n, p in enumerate(prompts)],
            },
        )
        now = [0.0]
        monkeypatch.setattr(comfyui_service.time, "time", lambda: now[0])
        # Each run's first history read waits until all three are waited on,
        # and the clock then passes the time to ask the queue.
        all_waited_on = threading.Barrier(
            len(prompts), action=lambda: now.__setitem__(0, 60.0), timeout=10
        )
        reads = {prompt_id: 0 for prompt_id in prompts}

        def history(_base_url, prompt_id):
            reads[prompt_id] += 1
            if reads[prompt_id] == 1:
                all_waited_on.wait()
                return {}
            return self._done(prompt_id)

        monkeypatch.setattr(comfyui_service, "_fetch_comfyui_history", history)
        with ThreadPoolExecutor(len(prompts)) as pool:
            waits = [
                pool.submit(
                    comfyui_service._wait_for_comfyui_outputs,
                    "http://comfy",
                    prompt_id,
                    ["7"],
                    poll_s=0,
                )
                for prompt_id in prompts
            ]
            collected = [wait.result(timeout=10)[0][0]["filename"] for wait in waits]
        assert collected == [f"{prompt_id}.png" for prompt_id in prompts]
        assert asked == ["http://comfy/queue"], "each run read the queue itself"

    def test_a_run_goes_by_no_queue_read_sent_before_it_was_queued(self, monkeypatch):
        """That read cannot list the prompt, and going by it would end a run
        ComfyUI has yet to start as one it no longer has."""
        queue = {"queue_running": [[0, "prompt-1", {}]], "queue_pending": []}
        self._comfyui(monkeypatch, queue)
        reads = []

        def history(_base_url, prompt_id):
            reads.append(prompt_id)
            return {} if reads == ["prompt-1", "prompt-2"] else self._done(prompt_id)

        monkeypatch.setattr(comfyui_service, "_fetch_comfyui_history", history)
        comfyui_service._wait_for_comfyui_outputs(
            "http://comfy", "prompt-1", ["7"], timeout_s=0, poll_s=0
        )
        queue["queue_pending"].append([1, "prompt-2", {}])
        images, _ids = comfyui_service._wait_for_comfyui_outputs(
            "http://comfy", "prompt-2", ["7"], timeout_s=0, poll_s=0
        )
        assert [image["filename"] for image in images] == ["prompt-2.png"]

    def test_a_queue_read_from_before_the_apps_own_clear_answers_no_run(
        self, monkeypatch
    ):
        """Every run's waiter asks the queue at once after an abort, and a
        read another sent just before it still lists every prompt."""
        queue = {
            "queue_running": [[0, "prompt-1", {}]],
            "queue_pending": [[1, "prompt-2", {}]],
        }
        self._comfyui(monkeypatch, queue)
        monkeypatch.setattr(
            comfyui_service.requests,
            "post",
            lambda *a, **k: SimpleNamespace(status_code=200, text=""),
        )
        after = comfyui_service._queue_reads_sent
        queued, _number = comfyui_service._comfyui_prompt_queued(
            "http://comfy", "prompt-1", after
        )
        assert queued
        comfyui_service._comfyui_abort("http://comfy")
        queue.update(queue_running=[], queue_pending=[])
        queued, _number = comfyui_service._comfyui_prompt_queued(
            "http://comfy", "prompt-2", after
        )
        assert not queued, "went by a read from before the queue was cleared"


ERROR_EVENT = {
    "prompt_id": "prompt-1",
    "node_id": "12",
    "node_type": "UNETLoader",
    "exception_message": "'asym_w4a8_int8'",
    "exception_type": "KeyError",
    "traceback": ["..."],
}
TITLED_GRAPH = {
    "12": {
        "class_type": "UNETLoader",
        "inputs": {},
        "_meta": {"title": "Load Diffusion Model"},
    }
}


def _ended(event_name: str, event: dict, graph: dict | None = TITLED_GRAPH) -> dict:
    """A history answer for a prompt ComfyUI ended with *event_name*."""
    entry = {
        "outputs": {},
        "status": {
            "status_str": "error",
            "completed": False,
            "messages": [
                ["execution_start", {"prompt_id": "prompt-1"}],
                [event_name, event],
            ],
        },
    }
    if graph is not None:
        entry["prompt"] = [3, "prompt-1", graph, {}, ["9"]]
    return {"prompt-1": entry}


class TestHowARunEnded:
    """A run that ends without a picture says which node ended it and why."""

    def _read(self, *args, **kwargs):
        return comfyui_service._extract_history_status_and_error(
            _ended(*args, **kwargs), "prompt-1"
        )

    def test_a_failed_node_is_named_with_its_title_class_and_exception(self):
        # A KeyError's message is the bare key, which says nothing alone.
        assert self._read("execution_error", ERROR_EVENT) == (
            "error",
            "Load Diffusion Model (UNETLoader) failed: KeyError 'asym_w4a8_int8'",
        )

    @pytest.mark.parametrize(
        "event, graph, expected",
        [
            # A title that only repeats the class is said once.
            (
                ERROR_EVENT,
                {"12": {"class_type": "UNETLoader", "_meta": {"title": "UNETLoader"}}},
                "UNETLoader failed: KeyError 'asym_w4a8_int8'",
            ),
            # No graph on the history entry: the class the event names.
            (ERROR_EVENT, None, "UNETLoader failed: KeyError 'asym_w4a8_int8'"),
            # The event names no class: the graph's.
            (
                {**ERROR_EVENT, "node_type": None},
                TITLED_GRAPH,
                "Load Diffusion Model (UNETLoader) failed: KeyError 'asym_w4a8_int8'",
            ),
            # No node at all: the exception still carries its type.
            (
                {"exception_type": "KeyError", "exception_message": "'x'"},
                None,
                "KeyError 'x'",
            ),
            # One line, however ComfyUI wrapped it.
            (
                {**ERROR_EVENT, "exception_message": "CUDA out of memory.\n  Tried\n"},
                None,
                "UNETLoader failed: KeyError CUDA out of memory. Tried",
            ),
            # A graph that is not shaped like one is not read, and not raised on.
            (
                ERROR_EVENT,
                ["not", "a", "graph"],
                "UNETLoader failed: KeyError 'asym_w4a8_int8'",
            ),
        ],
    )
    def test_the_sentence_is_built_from_what_comfyui_gave(self, event, graph, expected):
        assert self._read("execution_error", event, graph)[1] == expected

    def test_a_long_exception_is_cut_to_what_a_card_can_carry(self):
        # A state_dict size mismatch lists every tensor.
        event = {**ERROR_EVENT, "exception_message": "size mismatch " * 200}
        _status, text = self._read("execution_error", event)
        assert text.startswith(
            "Load Diffusion Model (UNETLoader) failed: KeyError size"
        )
        assert text.endswith("…")
        prefix = len("Load Diffusion Model (UNETLoader) failed: ")
        assert len(text) - prefix == comfyui_service.MAX_FAILURE_REASON + 1

    def test_an_interrupt_is_a_stopped_run_and_names_where(self):
        """ComfyUI files an interrupt under status ``error``; it is told apart
        here, and never shown as the event's JSON."""
        event = {"prompt_id": "prompt-1", "node_id": "12", "node_type": "UNETLoader"}
        assert self._read("execution_interrupted", event) == (
            "interrupted",
            "Interrupted at Load Diffusion Model (UNETLoader)",
        )
        assert self._read("execution_interrupted", {"prompt_id": "prompt-1"}, None) == (
            "interrupted",
            "Interrupted",
        )

    def test_the_wait_tells_a_stopped_run_from_a_failed_one(self, monkeypatch):
        monkeypatch.setattr(
            comfyui_service,
            "_fetch_comfyui_history",
            lambda *a: _ended("execution_error", ERROR_EVENT),
        )
        with pytest.raises(RuntimeError, match="UNETLoader\\) failed") as failed:
            comfyui_service._wait_for_comfyui_outputs("http://comfy", "prompt-1", None)
        assert not isinstance(failed.value, comfyui_service.ComfyUIRunStopped)

        monkeypatch.setattr(
            comfyui_service,
            "_fetch_comfyui_history",
            lambda *a: _ended("execution_interrupted", {"node_type": "KSampler"}),
        )
        with pytest.raises(comfyui_service.ComfyUIRunStopped, match="at KSampler"):
            comfyui_service._wait_for_comfyui_outputs("http://comfy", "prompt-1", None)

    def test_comfyui_going_away_says_so(self, monkeypatch):
        def refuse(*a, **k):
            raise comfyui_service.requests.ConnectionError("refused")

        monkeypatch.setattr(comfyui_service.requests, "get", refuse)
        with pytest.raises(comfyui_service.HTTPException) as gone:
            comfyui_service._fetch_comfyui_history("http://comfy", "prompt-1")
        assert gone.value.detail == "ComfyUI stopped answering before the run finished"


class TestTheEndingIsToldAndKept:
    """Each ending reaches the tab as an event and is kept for the route."""

    def _end(self, monkeypatch, prompt_id, wait, **kwargs):
        server = _FakeServer()
        monkeypatch.setattr(comfyui_service, "_wait_for_comfyui_outputs", wait)
        comfyui_service._process_comfyui_outputs(
            server, "http://comfy", prompt_id, None, None, None, **kwargs
        )
        (event,) = server.vault.events
        return event[1], comfyui_service.run_outcome(prompt_id)

    @staticmethod
    def _raises(exc):
        def wait(*a, **k):
            raise exc

        return wait

    def test_a_failure_names_its_workflow_and_is_not_a_stopped_run(self, monkeypatch):
        payload, outcome = self._end(
            monkeypatch,
            "ending-failed",
            self._raises(RuntimeError("UNETLoader failed: KeyError 'x'")),
            workflow_id="manual:" + "a" * 32,
        )
        assert (
            payload["status"],
            payload["message"],
            payload["workflow_id"],
            payload["stopped"],
        ) == ("failed", "UNETLoader failed: KeyError 'x'", "manual:" + "a" * 32, False)
        assert outcome == {
            "prompt_id": "ending-failed",
            "status": "failed",
            "message": "UNETLoader failed: KeyError 'x'",
            "stopped": False,
            "picture_ids": [],
            "library_uuid": None,
            "run_id": None,
            "code": None,
        }

    def test_a_stopped_run_is_marked_stopped(self, monkeypatch):
        payload, outcome = self._end(
            monkeypatch,
            "ending-stopped",
            self._raises(comfyui_service.ComfyUIRunStopped("Interrupted at KSampler")),
        )
        assert (payload["status"], payload["stopped"]) == ("failed", True)
        assert (outcome["status"], outcome["stopped"], outcome["message"]) == (
            "failed",
            True,
            "Interrupted at KSampler",
        )

    def test_comfyui_going_away_is_told_in_words_not_a_status_code(self, monkeypatch):
        # str() of an HTTPException is "502: ..."; the detail is the sentence.
        payload, outcome = self._end(
            monkeypatch,
            "ending-gone",
            self._raises(
                comfyui_service.HTTPException(
                    status_code=502,
                    detail="ComfyUI stopped answering before the run finished",
                )
            ),
        )
        assert payload["message"] == "ComfyUI stopped answering before the run finished"
        assert outcome["message"] == payload["message"] and not outcome["stopped"]

    def test_a_finished_run_is_kept_with_the_pictures_it_added(self, monkeypatch):
        monkeypatch.setattr(
            comfyui_service, "_set_source_picture_id_on_pictures", lambda *a: None
        )
        monkeypatch.setattr(
            comfyui_service, "_copy_set_and_project_assignments", lambda *a: None
        )
        server = _FakeServer()
        monkeypatch.setattr(
            comfyui_service, "_wait_for_comfyui_outputs", lambda *a, **k: ([], [41, 42])
        )
        comfyui_service._process_comfyui_outputs(
            server,
            "http://comfy",
            "ending-done",
            None,
            None,
            None,
            workflow_id="auto:x",
        )
        assert server.vault.events[-1][1]["workflow_id"] == "auto:x"
        assert comfyui_service.run_outcome("ending-done") == {
            "prompt_id": "ending-done",
            "status": "completed",
            "message": None,
            "stopped": False,
            "picture_ids": [41, 42],
            "library_uuid": None,
            "run_id": None,
            "code": None,
        }

    def test_a_run_that_made_only_what_the_library_has_says_so(self, monkeypatch):
        """Exact duplicates are not imported twice, so a run repeated on its
        own seed adds nothing; the ending is where the owner hears why."""
        monkeypatch.setattr(
            comfyui_service,
            "_wait_for_comfyui_outputs",
            lambda *a, **k: ([{"filename": "out.png"}], None),
        )
        monkeypatch.setattr(
            comfyui_service, "_download_comfyui_image", lambda *a: (b"png", ".png")
        )
        monkeypatch.setattr(
            comfyui_service, "_import_comfyui_outputs", lambda *a, **k: ([], [7, 8])
        )
        # 8 is this run's own file, imported first by a watched output folder.
        pictures = {
            7: SimpleNamespace(imported_at=datetime(2020, 1, 1, tzinfo=timezone.utc)),
            8: SimpleNamespace(imported_at=datetime(2999, 1, 1, tzinfo=timezone.utc)),
        }
        server = _FakeServer()
        server.vault.db = SimpleNamespace(
            run_immediate_read_task=lambda fn: fn(
                SimpleNamespace(get=lambda model, pid: pictures.get(pid))
            )
        )
        comfyui_service._process_comfyui_outputs(
            server, "http://comfy", "ending-duplicate", None, None, None
        )
        (event,) = server.vault.events
        outcome = comfyui_service.run_outcome("ending-duplicate")
        assert outcome["status"] == "completed" and outcome["picture_ids"] == []
        assert "made a picture this library already has" in outcome["message"]
        assert event[1]["status"] == "completed"
        assert event[1]["notice"] == outcome["message"]

        # Nothing but the run's own file, already imported: nothing to say.
        del pictures[7]
        comfyui_service._process_comfyui_outputs(
            server, "http://comfy", "ending-watched", None, None, None
        )
        assert comfyui_service.run_outcome("ending-watched")["message"] is None
        assert server.vault.events[-1][1]["notice"] is None

    def test_only_the_newest_outcomes_are_kept(self, monkeypatch):
        monkeypatch.setattr(comfyui_service, "MAX_RUN_OUTCOMES", 2)
        monkeypatch.setattr(comfyui_service, "_run_outcomes", {})
        for prompt_id in ("kept-1", "kept-2", "kept-3"):
            comfyui_service.record_run_outcome(prompt_id, "running")
        # Nothing has ended, so the oldest goes.
        assert comfyui_service.run_outcome("kept-1") is None
        # An update replaces a run's row rather than adding one, and a run
        # that has ended goes before an older one that is still going.
        comfyui_service.record_run_outcome("kept-3", "completed")
        comfyui_service.record_run_outcome("kept-4", "running")
        assert comfyui_service.run_outcome("kept-3") is None
        assert comfyui_service.run_outcome("kept-2")["status"] == "running"
        assert comfyui_service.run_outcome("kept-4")["status"] == "running"
        assert comfyui_service.run_outcome("never-run") is None

    def test_a_runs_library_is_kept_through_its_ending(self):
        comfyui_service.record_run_outcome("lib-run", "running", library_uuid="lib-a")
        comfyui_service.record_run_outcome("lib-run", "completed", picture_ids=[7])
        assert comfyui_service.run_outcome("lib-run")["library_uuid"] == "lib-a"

    def test_outputs_of_a_library_that_was_switched_away_are_kept_as_a_failure(
        self, monkeypatch
    ):
        """No event (the tab is on another library by then), but a reader of
        the run is not left with "running" for good."""

        class _Gone:
            def acquire_read(self):
                return None

        server = _FakeServer()
        server.library_coordinator = _Gone()
        monkeypatch.setattr(
            comfyui_service, "_wait_for_comfyui_outputs", lambda *a, **k: ([], [41])
        )
        comfyui_service._process_comfyui_outputs(
            server, "http://comfy", "ending-switched", None, None, None
        )
        assert server.vault.events == []
        outcome = comfyui_service.run_outcome("ending-switched")
        assert outcome["status"] == "failed" and "library changed" in outcome["message"]


def demo() -> None:
    """Smoke the extraction split without pytest."""
    payload = _history(
        {
            "8": {"images": [{"filename": "out_00001.png"}]},
            "9": {
                "images": [{"filename": "v_00001.png", "type": "temp"}],
                "picture_ids": ["41,42"],
            },
        }
    )
    assert comfyui_service._extract_pixlstash_picture_ids(
        payload, "prompt-1", None
    ) == [
        41,
        42,
    ]
    assert [
        img["filename"]
        for img in comfyui_service._extract_comfyui_output_images(
            payload, "prompt-1", None
        )
    ] == ["out_00001.png"]
    print("ok")


if __name__ == "__main__":
    demo()


class TestARunOfSeveralFaces:
    """One prompt that redraws several faces in turn (``face_passes.chain``)."""

    NODES = ["face1-done", "face2-done", "save"]

    def _fail(self, monkeypatch, done: list[str], error=ERROR_EVENT, name=None):
        """A prompt that failed with the pictures of the nodes *done* written;
        ``(event payloads, outcome, files downloaded)``."""
        prompt_id = f"faces-{name or len(done)}"
        server = _FakeServer()
        history = _ended("execution_error", error)["prompt-1"]
        history["outputs"] = {
            node: {"images": [{"filename": f"{node}.png", "type": "temp"}]}
            for node in done
        }
        monkeypatch.setattr(
            comfyui_service,
            "_fetch_comfyui_history",
            lambda *a: {prompt_id: history},
        )
        files = []

        def download(base_url, entry):
            files.append(entry["filename"])
            return b"png-bytes", ".png"

        monkeypatch.setattr(comfyui_service, "_download_comfyui_image", download)
        monkeypatch.setattr(
            comfyui_service, "_import_comfyui_outputs", lambda *a, **k: ([41], [])
        )
        monkeypatch.setattr(
            comfyui_service, "_assign_outputs_to_lora_people", lambda *a: None
        )
        comfyui_service._process_comfyui_outputs(
            server,
            "http://comfy",
            prompt_id,
            ["save"],
            None,
            None,
            face_nodes=self.NODES,
        )
        return server.vault.events, comfyui_service.run_outcome(prompt_id), files

    def test_a_failed_face_keeps_the_ones_before_it_as_one_picture(self, monkeypatch):
        """The third face fails: the picture with the first two is imported, the
        run is failed, and it says which face. Wrong if nothing is kept, if the
        older picture (one face) is, or if the run reads as done."""
        events, outcome, files = self._fail(monkeypatch, ["face1-done", "face2-done"])
        assert files == ["face2-done.png"]
        assert [event[0] for event in events] == [
            comfyui_service.EventType.PICTURE_IMPORTED,
            comfyui_service.EventType.PLUGIN_PROGRESS,
        ]
        assert events[0][1]["ids"] == [41]
        assert events[1][1]["status"] == "failed"
        assert (outcome["status"], outcome["picture_ids"]) == ("failed", [41])
        assert outcome["message"].startswith("Face 3 of 3: ")
        assert outcome["message"].endswith(
            "The 2 faces done before it are kept as a new picture."
        )

    def test_a_first_face_that_fails_keeps_nothing(self, monkeypatch):
        events, outcome, files = self._fail(monkeypatch, [])
        assert files == []
        assert [event[0] for event in events] == [
            comfyui_service.EventType.PLUGIN_PROGRESS
        ]
        assert outcome["message"].startswith("Face 1 of 3: ")
        assert "kept" not in outcome["message"]

    def test_out_of_memory_on_a_later_face_is_still_out_of_memory(self, monkeypatch):
        """The code is what the Tasks tab acts on; keeping a picture must not
        turn it into an ordinary failure."""
        _events, outcome, files = self._fail(
            monkeypatch,
            ["face1-done"],
            error={
                **ERROR_EVENT,
                "exception_type": "torch.OutOfMemoryError",
                "exception_message": "Allocation on device",
            },
            name="oom",
        )
        assert files == ["face1-done.png"]
        assert outcome["code"] == "vram_oom"
        assert outcome["message"].endswith(
            "The face done before it is kept as a new picture."
        )

    def test_a_detailer_that_ends_in_the_advanced_saver_runs_once_per_face(self):
        def one(mask):
            return {
                "1": _node("LoadImage", image=mask),
                "2": _node("FaceDetailer", image=["1", 0], mask=["1", 1]),
                "3": _node("SaveImageAdvanced", images=["2", 0], format="png"),
            }

        graph, ends = face_passes.chain([(one("a.png"), {"1"}), (one("b.png"), {"1"})])
        assert [graph[node]["class_type"] for node in ends] == [
            "PreviewImage",
            "SaveImageAdvanced",
        ]

    def test_the_task_counts_the_face_it_is_on(self):
        """ "Detail faces · face 2 of 3", off the node ComfyUI says it runs. A
        node the passes share keeps the first one's id and never counts back."""

        def says(node):
            comfyui_service._note_run_message(
                json.dumps(
                    {"type": "executing", "data": {"node": node, "prompt_id": "p-f"}}
                )
            )
            [run] = comfyui_service.live_runs("lib-faces")
            return run["label"]

        with comfyui_service._run_outcomes_lock:
            comfyui_service._live_runs["p-f"] = {
                "run_id": None,
                "prompt_id": "p-f",
                "label": "Detail faces",
                "workflow_id": None,
                "status": "queued",
                "percent": 0.0,
                "library_uuid": "lib-faces",
                "base_url": "http://comfy.invalid",
                "faces": 3,
            }
        try:
            [queued] = comfyui_service.live_runs("lib-faces")
            assert queued["label"] == "Detail faces"
            assert says("ckpt") == "Detail faces · face 1 of 3"
            assert says("face2-sample") == "Detail faces · face 2 of 3"
            assert says("vae") == "Detail faces · face 2 of 3"
            assert says("face3-sample") == "Detail faces · face 3 of 3"
        finally:
            with comfyui_service._run_outcomes_lock:
                comfyui_service._live_runs.pop("p-f", None)
