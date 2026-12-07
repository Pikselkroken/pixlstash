"""The freckle-prompt redraw that a skin-detail freckle map is made from (idea 16, idea 101's master).

The face of one picture is inpainted at denoise 0.65 with a prompt that asks for freckles and blemishes by name.
The model is Z-Image Turbo (a lumina2 diffusion model with AuraFlow shift 3, 9 steps, cfg 1, euler / simple),
named the way the built-in workflows name their models: by file name, with ComfyUI as the place they are found.
A model ComfyUI does not have is refused, never replaced by another one.

The graph runs in ComfyUI and is fetched from its history. Its only output is a PreviewImage, so the redraw is
never imported into the library. The picture goes to ComfyUI's input folder with the same upload the workflow
runner uses, and the redraw is read back from ComfyUI's output.
"""

from __future__ import annotations

import logging
import time
import uuid

import cv2
import numpy as np
import requests
from fastapi import HTTPException

from pixlstash.db_models.character import Character
from pixlstash.services import comfyui_connections
from pixlstash.services import comfyui_service as CS
from pixlstash.services.picture_service import fetch_picture_file_path

logger = logging.getLogger(__name__)

# The models the redraw loads. These are the file names ComfyUI's own Z-Image Turbo templates use.
UNET = "z_image_turbo_bf16.safetensors"
CLIP = "qwen_3_4b.safetensors"
CLIP_TYPE = "lumina2"
VAE = "ae.safetensors"
MODEL_INPUTS = (
    ("UNETLoader", "unet_name", UNET),
    ("CLIPLoader", "clip_name", CLIP),
    ("VAELoader", "vae_name", VAE),
)
SHIFT = 3.0
STEPS = 9
CFG = 1.0
SAMPLER = "euler"
SCHEDULER = "simple"
DENOISE = 0.65  # idea 16's redraw strength
CLIENT_ID = "pixlstash-skin-detail"
POLL_S = 1.0
TIMEOUT_S = 900.0
OUTPUT_NODE = "prev"

# The crop-and-stitch settings idea 8 used for the face (its crop is 1024 px and the stitch returns it to size).
CROP = {
    "downscale_algorithm": "lanczos", "upscale_algorithm": "bicubic", "preresize": False,
    "preresize_mode": "ensure minimum resolution", "preresize_min_width": 1024, "preresize_min_height": 1024,
    "preresize_max_width": 16384, "preresize_max_height": 16384, "mask_fill_holes": True, "mask_expand_pixels": 8,
    "mask_invert": False, "mask_blend_pixels": 32, "mask_hipass_filter": 0.1, "extend_for_outpainting": False,
    "extend_up_factor": 1.0, "extend_down_factor": 1.0, "extend_left_factor": 1.0, "extend_right_factor": 1.0,
    "context_from_mask_extend_factor": 1.6, "output_resize_to_target_size": True, "output_target_width": 1024,
    "output_target_height": 1024, "output_padding": "16", "device_mode": "gpu (much faster)",
}  # fmt: skip

# Idea 16's PROMPT_B without the LoRA trigger. "the person" and "their" are used when no description is saved.
PROMPT = (
    "close-up photograph of the face of {who}, looking straight at the camera with a calm closed-mouth "
    "expression. Natural, unretouched freckled skin: dense irregular light-brown freckles clustered across the bridge "
    "of {p} nose and {p} cheekbones, thinning out towards {p} jaw and forehead, freckles of different sizes and shades "
    "with uneven edges, a few small blemishes, a tiny red spot, faint uneven redness around the nose, two small moles, "
    "visible pores. Sharp focus, soft even studio light."
)


class MasterError(Exception):
    """The redraw could not be made. The message says why in plain words."""


def _prompt(who, pronoun):
    text = PROMPT.format(who=who, p=pronoun)
    return text[0].upper() + text[1:]


def master_graph(
    image_name, size, bbox, seed, who="the person", pronoun="their", denoise=DENOISE
):
    """The ComfyUI graph that redraws the face at bbox of an uploaded picture and returns the whole picture.

    Args:
        image_name: the name the picture was uploaded to ComfyUI's input folder by.
        size: (width, height) of that picture, px.
        bbox: [x0, y0, x1, y1] of the face in the picture, px.
        seed: the sampler seed.
        who: the person, as the prompt names them.
        pronoun: the possessive used in the prompt.
        denoise: the redraw strength.

    Returns:
        An API-format graph. Its only output is a PreviewImage, under the id OUTPUT_NODE.

    Raises:
        ValueError: when the box is not inside the picture or the seed is not a whole number, 0 or more.
    """
    w, h = int(size[0]), int(size[1])
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise ValueError(f"face box {bbox!r} must be [x0, y0, x1, y1]")
    try:
        x0, y0, x1, y1 = (int(round(v)) for v in bbox)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"face box {list(bbox)} has coordinates that are not numbers"
        ) from exc
    if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
        raise ValueError(f"face box {list(bbox)} is not inside the {w} x {h} picture")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a whole number, 0 or more")
    return {
        "unet": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": UNET, "weight_dtype": "default"},
        },
        "clip": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": CLIP, "type": CLIP_TYPE, "device": "default"},
        },
        "vae": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "shift": {
            "class_type": "ModelSamplingAuraFlow",
            "inputs": {"model": ["unet", 0], "shift": SHIFT},
        },
        "pos": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": _prompt(who, pronoun), "clip": ["clip", 0]},
        },
        "neg": {
            "class_type": "ConditioningZeroOut",
            "inputs": {"conditioning": ["pos", 0]},
        },
        "load": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "mask0": {
            "class_type": "SolidMask",
            "inputs": {"value": 0.0, "width": w, "height": h},
        },
        "box": {
            "class_type": "SolidMask",
            "inputs": {"value": 1.0, "width": x1 - x0, "height": y1 - y0},
        },
        "mask": {
            "class_type": "MaskComposite",
            "inputs": {
                "destination": ["mask0", 0],
                "source": ["box", 0],
                "x": x0,
                "y": y0,
                "operation": "add",
            },
        },
        "crop": {
            "class_type": "InpaintCropImproved",
            "inputs": {**CROP, "image": ["load", 0], "mask": ["mask", 0]},
        },
        "enc": {
            "class_type": "VAEEncode",
            "inputs": {"pixels": ["crop", 1], "vae": ["vae", 0]},
        },
        "noisemask": {
            "class_type": "SetLatentNoiseMask",
            "inputs": {"samples": ["enc", 0], "mask": ["crop", 2]},
        },
        "ks": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["shift", 0],
                "seed": seed,
                "steps": STEPS,
                "cfg": CFG,
                "sampler_name": SAMPLER,
                "scheduler": SCHEDULER,
                "positive": ["pos", 0],
                "negative": ["neg", 0],
                "latent_image": ["noisemask", 0],
                "denoise": denoise,
            },
        },
        "dec": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["ks", 0], "vae": ["vae", 0]},
        },
        "stitch": {
            "class_type": "InpaintStitchImproved",
            "inputs": {"stitcher": ["crop", 0], "inpainted_image": ["dec", 0]},
        },
        OUTPUT_NODE: {
            "class_type": "PreviewImage",
            "inputs": {"images": ["stitch", 0]},
        },
    }


def _comfyui_url(server):
    user = server.auth.get_user()
    current = comfyui_connections.current_id(user)
    entry = next(
        (e for e in comfyui_connections.read(user) if e["id"] == current), None
    )
    if entry is None:
        raise MasterError(
            "No ComfyUI is connected. Connect one in Settings, then try again."
        )
    return CS.normalize_comfyui_url(entry["url"])


def _character_words(server, character_id):
    """(who, pronoun) for the prompt: the character's saved description, or the generic person."""

    def _read(session):
        row = session.get(Character, character_id)
        return row.description if row is not None else None

    description = (server.vault.db.run_task(_read) or "").strip()
    return (description, "their") if description else ("the person", "their")


def _missing_models(base_url):
    """The model files of the redraw that ComfyUI does not list, by its own option lists."""
    missing = []
    for node, field, name in MODEL_INPUTS:
        try:
            info = requests.get(f"{base_url}/object_info/{node}", timeout=15)
            info.raise_for_status()
            options = info.json()[node]["input"]["required"][field][0]
        except (requests.RequestException, KeyError, IndexError, ValueError) as exc:
            logger.warning(
                "Skin detail: could not read ComfyUI's %s options: %s", node, exc
            )
            raise MasterError(
                "ComfyUI did not list its models. Check that it is running, then try again."
            ) from exc
        if name not in options:
            missing.append(name)
    return missing


def _picture_array(server, picture_id):
    stored = fetch_picture_file_path(server.vault.db, picture_id)
    path = server.vault.library_picture_path(stored) if stored else None
    if not path:
        raise MasterError("The picture is not in this library any more.")
    img = cv2.imread(path, cv2.IMREAD_COLOR)
    if img is None:
        raise MasterError("The picture file could not be read.")
    return path, img


def redraw_face(server, picture_id, bbox, character_id, seed, progress=None):
    """Redraw the face at bbox of a picture with the freckle prompt, and return the whole picture.

    Args:
        server: the running server (its vault and connected ComfyUI).
        picture_id: the picture to redraw.
        bbox: [x0, y0, x1, y1] of the face, px.
        character_id: the person, whose saved description (if any) goes into the prompt.
        seed: the sampler seed.
        progress: optional callable taking one plain sentence about what is happening.

    Returns:
        BGR uint8 array, the size of the picture.

    Raises:
        MasterError: with a plain sentence for each way it can fail: no ComfyUI, a model it does not have, a
            run that failed, or a redraw of another size.
    """
    base_url = _comfyui_url(server)
    path, img = _picture_array(server, picture_id)
    h, w = img.shape[:2]
    if progress:
        progress("Checking ComfyUI's models")
    missing = _missing_models(base_url)
    if missing:
        raise MasterError(
            "ComfyUI does not have these model files: "
            + ", ".join(missing)
            + ". Install them, then try again."
        )
    if progress:
        progress("Sending the picture to ComfyUI")
    try:
        name = CS._upload_image_to_comfyui(
            base_url, path, f"skin-detail-{uuid.uuid4().hex[:12]}.png"
        )
    except HTTPException as exc:
        raise MasterError(str(exc.detail)) from exc
    who, pronoun = _character_words(server, character_id)
    graph = master_graph(name, (w, h), bbox, seed, who=who, pronoun=pronoun)
    if progress:
        progress("Redrawing the face in ComfyUI")
    try:
        prompt_id = CS._submit_comfyui_prompt(base_url, graph, CLIENT_ID)["prompt_id"]
    except HTTPException as exc:
        raise MasterError(str(exc.detail)) from exc
    history = _wait(base_url, prompt_id)
    outputs = CS._extract_comfyui_output_images(history, prompt_id, [OUTPUT_NODE])
    if not outputs:
        raise MasterError("ComfyUI finished but returned no redraw.")
    try:
        data, _ = CS._download_comfyui_image(base_url, outputs[0])
    except HTTPException as exc:
        raise MasterError(str(exc.detail)) from exc
    out = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if out is None or out.shape[:2] != (h, w):
        raise MasterError("The redraw came back at a different size from the picture.")
    return out


def _wait(base_url, prompt_id):
    """Poll ComfyUI's history until the prompt has run. Returns the history payload when it succeeded."""
    deadline = time.monotonic() + TIMEOUT_S
    while True:
        try:
            history = CS._fetch_comfyui_history(base_url, prompt_id)
        except HTTPException as exc:
            raise MasterError(str(exc.detail)) from exc
        if prompt_id in history:
            status, why = CS._extract_history_status_and_error(history, prompt_id)
            if status == "success":
                return history
            raise MasterError(
                why or f"ComfyUI stopped the redraw ({status or 'unknown'})."
            )
        if time.monotonic() > deadline:
            raise MasterError(
                "The redraw took too long in ComfyUI. Check the queue, then try again."
            )
        time.sleep(POLL_S)


__all__ = ["MasterError", "master_graph", "redraw_face"]
