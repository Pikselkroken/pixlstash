"""The render and face edit graphs of the 3D-figure route.

Both start from a built-in workflow, so their models and settings live in one
place, loaded through the PixlStash nodes as the other Qwen-Image 2.1
built-ins are:

- *Qwen-Image 2.1 3D Figures Scene (PixlStash)*: the location as the canvas,
  the depth guide through the Qwen-Image 2.1 Fun ControlNet Union (strength
  0.8 for the first 80% of the steps), one head picture, 25 steps of euler.
  :func:`render_graph` makes it one scene's: a head picture per person, and
  for the first 15 of the 25 steps one region per person (their figure's box
  plus 24 px, fading over 8 px) and the background region. Held for fewer
  steps, people swap looks and clothes (idea 276).
- *Qwen-Image 2.1 Face Edit (PixlStash)*: Qwen-Image 2.1's own face edit on a
  close crop of one head and the person's own head picture (ideas 192, 212
  and 270). No LoRA: it replaced the old head swap LoRA.

Pure over the API-format graph: the pictures are named by the files the
caller uploaded to ComfyUI.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

BUILT_IN = (
    Path(__file__).resolve().parent.parent / "data" / "comfyui-workflows" / "built-in"
)
RENDER = "Qwen-Image 2.1 3D Figures Scene (PixlStash).json"
FACE_EDIT = "Qwen-Image 2.1 Face Edit (PixlStash).json"
# The regions: each figure's box grown by CLEAR px on every side, fading over
# FEATHER px (idea 82's rule, as 109 and 151), for the first REGION_STEPS steps
# (idea 276).
CLEAR, FEATHER, REGION_STEPS = 24, 8, 15


def template(name: str) -> dict:
    """The built-in workflow *name*, as the API-format graph it is stored as."""
    return json.loads((BUILT_IN / name).read_text(encoding="utf-8"))


def _preview(graph: dict) -> None:
    """Show the result instead of saving it: the chain imports only the
    finished picture, so nothing lands in ComfyUI's output folder."""
    for node in graph.values():
        if isinstance(node, dict) and node.get("class_type") == "SaveImage":
            node["class_type"] = "PreviewImage"
            node["inputs"] = {"images": node["inputs"]["images"]}


def _load(name: str, title: str) -> dict:
    return {
        "class_type": "LoadImage",
        "inputs": {"image": name},
        "_meta": {"title": title},
    }


def render_graph(
    base: dict,
    *,
    canvas: str,
    guide: str,
    heads: list[str],
    words: dict[str, str],
    boxes: list[list[float]],
    size: tuple[int, int],
    seed: int,
) -> dict:
    """*base* (the render built-in, shelf loaders already swapped in) made
    into one scene's graph.

    Args:
        canvas: the uploaded location, at *size*.
        guide: the uploaded depth guide, at *size*.
        heads: each person's uploaded head picture, in cast order.
        words: ``prompt.texts``: ``main``, ``background``, ``person<i>``.
        boxes: each person's figure box, ``[x, y, w, h]`` fractions of *size*.
        size: the canvas, ``(width, height)``.
        seed: the noise seed of both sampler passes.
    """
    if not heads or len(heads) != len(boxes):
        raise ValueError("The render needs one head picture and one box per person.")
    width, height = size
    g = copy.deepcopy(base)
    encode = g.pop("q_enc")
    scale = g.pop("hs0")
    g.pop("h0")
    late = g.pop("ks")
    g["canvas"]["inputs"]["image"] = canvas
    g["cn_image"]["inputs"]["image"] = guide
    head_refs = []
    for i, name in enumerate(heads):
        g[f"h{i}"] = _load(name, f"Head of person {i + 1}")
        g[f"hs{i}"] = copy.deepcopy(scale)
        g[f"hs{i}"]["inputs"]["image"] = [f"h{i}", 0]
        head_refs.append([f"hs{i}", 0])

    def enc(node_id: str, text: str, refs: list) -> None:
        inputs = {
            k: v for k, v in encode["inputs"].items() if not k.startswith("images.")
        }
        inputs["prompt"] = text
        inputs["images.image_1"] = ["canvas", 0]
        for j, ref in enumerate(refs, start=2):
            inputs[f"images.image_{j}"] = ref
        g[node_id] = {"class_type": encode["class_type"], "inputs": inputs}

    enc("q_enc", words["main"], head_refs)
    enc("enc_bg", words["background"], [])
    union, conds = None, []
    for i, box in enumerate(boxes):
        enc(f"enc_p{i}", words[f"person{i}"], [head_refs[i]])
        bx, by, bw, bh = box
        x0, y0 = max(round(bx * width) - CLEAR, 0), max(round(by * height) - CLEAR, 0)
        x1 = min(round((bx + bw) * width) + CLEAR, width)
        y1 = min(round((by + bh) * height) + CLEAR, height)
        g[f"rmf_p{i}"] = {
            "class_type": "SolidMask",
            "inputs": {"value": 0.0, "width": width, "height": height},
        }
        g[f"rmb_p{i}"] = {
            "class_type": "SolidMask",
            "inputs": {
                "value": 1.0,
                "width": max(1, x1 - x0),
                "height": max(1, y1 - y0),
            },
        }
        g[f"rms_p{i}"] = {
            "class_type": "FeatherMask",
            "inputs": {
                "mask": [f"rmb_p{i}", 0],
                **{s: FEATHER for s in ("left", "top", "right", "bottom")},
            },
        }
        g[f"rm_p{i}"] = {
            "class_type": "MaskComposite",
            "inputs": {
                "destination": [f"rmf_p{i}", 0],
                "source": [f"rms_p{i}", 0],
                "x": x0,
                "y": y0,
                "operation": "add",
            },
        }
        g[f"cm_p{i}"] = {
            "class_type": "ConditioningSetMask",
            "inputs": {
                "conditioning": [f"enc_p{i}", 0],
                "mask": [f"rm_p{i}", 0],
                "strength": 1.0,
                "set_cond_area": "default",
            },
        }
        if union is None:
            union = [f"rm_p{i}", 0]
        else:
            g[f"ru_p{i}"] = {
                "class_type": "MaskComposite",
                "inputs": {
                    "destination": union,
                    "source": [f"rm_p{i}", 0],
                    "x": 0,
                    "y": 0,
                    "operation": "add",
                },
            }
            union = [f"ru_p{i}", 0]
        conds.append([f"cm_p{i}", 0])
    g["rm_bg"] = {"class_type": "InvertMask", "inputs": {"mask": union}}
    g["cm_bg"] = {
        "class_type": "ConditioningSetMask",
        "inputs": {
            "conditioning": ["enc_bg", 0],
            "mask": ["rm_bg", 0],
            "strength": 1.0,
            "set_cond_area": "default",
        },
    }
    positive = ["cm_bg", 0]
    for i, cond in enumerate(conds):
        g[f"cc{i}"] = {
            "class_type": "ConditioningCombine",
            "inputs": {"conditioning_1": cond, "conditioning_2": positive},
        }
        positive = [f"cc{i}", 0]
    early = copy.deepcopy(late)
    early["inputs"].update(
        noise_seed=seed,
        add_noise="enable",
        positive=positive,
        negative=["enc_bg", 1],
        latent_image=["enc_bg", 2],
        start_at_step=0,
        end_at_step=REGION_STEPS,
        return_with_leftover_noise="enable",
    )
    late["inputs"].update(
        noise_seed=seed,
        add_noise="disable",
        positive=["q_enc", 0],
        negative=["q_enc", 1],
        latent_image=["ks_early", 0],
        start_at_step=REGION_STEPS,
        end_at_step=10000,
        return_with_leftover_noise="disable",
    )
    g["ks_early"], g["ks"] = early, late
    _preview(g)
    return g


def face_graph(base: dict, *, crop: str, ref: str, words: str, seed: int) -> dict:
    """*base* (the face edit built-in, shelf loaders already swapped in) on one
    person: *crop* the close crop of the render, *ref* their head picture."""
    g = copy.deepcopy(base)
    g["crop"]["inputs"]["image"] = crop
    g["ref"]["inputs"]["image"] = ref
    g["enc"]["inputs"]["prompt"] = words
    g["ks"]["inputs"]["seed"] = seed
    _preview(g)
    return g
