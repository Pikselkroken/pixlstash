"""JoyCaption tagger/captioner plugin (Milestone 1.3b)."""

from __future__ import annotations

import json
import os
import threading
import time
import traceback
from typing import Any, Optional

import torch
from PIL import Image

from pixlstash.pixl_logging import get_logger
from pixlstash.resources.arbiter import arbiter
from pixlstash.resources.ledger import fits_in_ram
from pixlstash.tagger_plugins.base import TagResult, TaggerPlugin
from pixlstash.utils.accelerator import (
    empty_accelerator_cache,
    is_apple_silicon,
    physical_memory_mb,
)
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.model_utils import from_pretrained_local_first, locked_ml_import
from pixlstash.utils.service.caption_utils import sanitise_tag
from pixlstash.utils.vram_utils import is_vram_oom

logger = get_logger(__name__)

_MODEL_NAME = "fancyfeast/llama-joycaption-beta-one-hf-llava"
_MODEL_REVISION = "ebf414ea497a020da0f82df3913e5b6cb8e9663a"  # Pinned; avoids a HF network round-trip on every load.

_DEFAULT_DESCRIPTION_PROMPT = "Write a long detailed description for this image."
_DEFAULT_TAG_PROMPT = (
    "Generate only comma-separated Danbooru tags. "
    "Only add general tags. "
    "Include counts (1girl), appearance, clothing, accessories, pose, "
    "expression, actions, background. "
    "Use precise Danbooru syntax. No extra text."
)

_BASE_VRAM_MB = 8_000  # NF4/INT8 quantised footprint
_UNQUANTISED_VRAM_MB = 16_200  # BF16/FP16 weights, two bytes a parameter
_PER_IMAGE_VRAM_MB = 512
# On the CPU the model loads in float32 whatever the precision: 8.5B x 4 bytes.
_CPU_RAM_MB = 34_000

_VIDEO_EXTS = frozenset({".mp4", ".avi", ".mov", ".mkv", ".webm", ".flv", ".wmv"})


def _resize_to_max_dim(image: Image.Image, max_dim: int) -> Image.Image:
    """Return *image* resized so its longest side is at most *max_dim* pixels."""
    if max(image.size) <= max_dim:
        return image
    ratio = max_dim / max(image.size)
    new_size = (int(image.size[0] * ratio), int(image.size[1] * ratio))
    return image.resize(new_size, Image.LANCZOS)


class JoyCaptionService:
    """Self-contained JoyCaption inference service.

    Attributes:
        _device: Inference device string.
        _precision: One of ``"nf4"``, ``"int8"``, ``"bf16"``, ``"fp16"``.
        _model: Loaded LLaVA model or None.
        _processor: Loaded processor or None.
        _model_device: Device the model is resident on.
        _load_lock: Serialises loading against unloading. Freeing CUDA state
            while a load is still allocating into it is memory-unsafe: it
            crashed the process (SIGSEGV in isolation, SIGABRT with
            "terminate called without an active exception" during server
            shutdown). ``ModelLifecycleManager.aggressive_unload`` calls
            ``unload`` from the idle and shutdown paths, which know nothing
            about a load in flight, so the guard has to live here.
    """

    def __init__(self, device: str, precision: str = "nf4") -> None:
        self._device = device
        self._precision = precision
        self._load_lock = threading.RLock()
        self._model = None
        self._processor = None
        self._model_device: Optional[torch.device] = None

    def is_loaded(self) -> bool:
        """Return True if the model and processor are both in memory."""
        return self._model is not None and self._processor is not None

    def ensure_ready(self, precision: str | None = None) -> None:
        """Load the model if not already loaded, re-loading on precision change."""
        with self._load_lock:
            if precision is not None and precision != self._precision:
                self.unload()
                self._precision = precision
            if self.is_loaded():
                return
            self._init()

    def unload(self) -> None:
        """Release model and processor from memory.

        Blocks while a load is in flight rather than freeing underneath it.
        Waiting costs a few seconds on shutdown; the alternative is
        ``torch.cuda.empty_cache()`` releasing memory that ``from_pretrained``
        is still writing into, which takes the whole process down.
        """
        with self._load_lock:
            self._model = None
            self._processor = None
            if torch.cuda.is_available():
                empty_accelerator_cache("cuda")

    def generate_caption(
        self,
        image: Image.Image,
        prompt: str,
        parameters: dict[str, Any],
    ) -> Optional[str]:
        """Generate text for a single PIL image using *prompt*.

        Args:
            image: Input image (RGB).
            prompt: User-role prompt sent to the model.
            parameters: Plugin parameters (temperature, top_k, top_p,
                max_new_tokens, suppress_tokens).

        Returns:
            Generated text string, or None on failure.

        Raises:
            Exception: An out-of-GPU-memory error, rather than returning None.
        """
        if self._model is None or self._processor is None:
            logger.error("JoyCaption model not loaded - call ensure_ready() first")
            return None
        try:
            messages = [
                {
                    "role": "system",
                    "content": "You are a helpful image analysis assistant.",
                },
                {"role": "user", "content": "<image>\n" + prompt},
            ]
            text = self._processor.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
            inputs = self._processor(
                text=text,
                images=[image],
                return_tensors="pt",
            )
            # pixel_values must be cast to the model's compute dtype (the
            # processor may output them as uint8 / Byte which the model rejects).
            # Integer tensors for token IDs are left as-is.
            _compute_dtype = (
                torch.float32
                if str(self._model_device) == "cpu"
                else torch.bfloat16
                if self._precision in ("nf4", "int8", "bf16")
                else torch.float16
            )
            inputs_moved = {}
            for k, v in inputs.items():
                if not hasattr(v, "to"):
                    inputs_moved[k] = v
                elif k == "pixel_values":
                    inputs_moved[k] = v.to(
                        device=self._model_device, dtype=_compute_dtype
                    )
                else:
                    inputs_moved[k] = v.to(self._model_device)
            inputs = inputs_moved
            logger.debug(
                "[JoyCaption] inputs dtypes: %s",
                {k: v.dtype for k, v in inputs.items() if hasattr(v, "dtype")},
            )

            temperature = float(parameters.get("temperature", 0.6))
            top_k = int(parameters.get("top_k", 0))
            top_p = float(parameters.get("top_p", 0.9))
            max_new_tokens = int(parameters.get("max_new_tokens", 256))
            suppress_tokens = _parse_suppress_tokens(
                parameters.get("suppress_tokens", "")
            )

            gen_kwargs: dict[str, Any] = {
                "max_new_tokens": max_new_tokens,
                "do_sample": temperature > 0,
                "temperature": temperature if temperature > 0 else 1.0,
            }
            if top_k > 0:
                gen_kwargs["top_k"] = top_k
            if top_p < 1.0:
                gen_kwargs["top_p"] = top_p
            if suppress_tokens:
                gen_kwargs["suppress_tokens"] = suppress_tokens

            with torch.inference_mode():
                output_ids = self._model.generate(
                    **inputs,
                    **gen_kwargs,
                )

            input_len = inputs["input_ids"].shape[1]
            new_ids = output_ids[0, input_len:]
            text = self._processor.decode(new_ids, skip_special_tokens=True)
            return text.strip() or None
        except Exception as exc:
            if is_vram_oom(exc):
                # A full card says nothing about the picture; None would be
                # saved as its result.
                raise
            logger.error("JoyCaption inference error: %s", exc)
            logger.error(traceback.format_exc())
            return None

    def generate_captions_batch(
        self,
        images: list[Image.Image],
        prompt: str,
        parameters: dict[str, Any],
    ) -> list[Optional[str]]:
        """Generate captions for a batch of images in a single model.generate() call.

        Uses left-padding so all samples in the batch share the same input
        length, allowing the new-token slice ``output[:, input_len:]`` to be
        applied uniformly across all items.

        Args:
            images: RGB PIL images to caption.
            prompt: Shared user-role prompt (same for every image in the batch).
            parameters: Plugin parameters (temperature, top_k, top_p,
                max_new_tokens, suppress_tokens).

        Returns:
            List of generated strings (same length as *images*); ``None`` for
            any image that failed.

        Raises:
            Exception: An out-of-GPU-memory error, rather than returning None.
        """
        if not images:
            return []
        if self._model is None or self._processor is None:
            logger.error("JoyCaption model not loaded - call ensure_ready() first")
            return [None] * len(images)
        try:
            messages = [
                {
                    "role": "system",
                    "content": "You are a helpful image analysis assistant.",
                },
                {"role": "user", "content": "<image>\n" + prompt},
            ]
            text = self._processor.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
            texts = [text] * len(images)

            # Decoder-only models require *left* padding so that generated
            # tokens are not mixed with pad tokens on the right.
            orig_padding_side = self._processor.tokenizer.padding_side
            self._processor.tokenizer.padding_side = "left"
            try:
                inputs = self._processor(
                    text=texts,
                    images=images,
                    return_tensors="pt",
                    padding=True,
                )
            finally:
                self._processor.tokenizer.padding_side = orig_padding_side

            _compute_dtype = (
                torch.float32
                if str(self._model_device) == "cpu"
                else torch.bfloat16
                if self._precision in ("nf4", "int8", "bf16")
                else torch.float16
            )
            inputs_moved = {}
            for k, v in inputs.items():
                if not hasattr(v, "to"):
                    inputs_moved[k] = v
                elif k == "pixel_values":
                    inputs_moved[k] = v.to(
                        device=self._model_device, dtype=_compute_dtype
                    )
                else:
                    inputs_moved[k] = v.to(self._model_device)
            inputs = inputs_moved

            temperature = float(parameters.get("temperature", 0.6))
            top_k = int(parameters.get("top_k", 0))
            top_p = float(parameters.get("top_p", 0.9))
            max_new_tokens = int(parameters.get("max_new_tokens", 256))
            suppress_tokens = _parse_suppress_tokens(
                parameters.get("suppress_tokens", "")
            )

            gen_kwargs: dict[str, Any] = {
                "max_new_tokens": max_new_tokens,
                "do_sample": temperature > 0,
                "temperature": temperature if temperature > 0 else 1.0,
            }
            if top_k > 0:
                gen_kwargs["top_k"] = top_k
            if top_p < 1.0:
                gen_kwargs["top_p"] = top_p
            if suppress_tokens:
                gen_kwargs["suppress_tokens"] = suppress_tokens

            with torch.inference_mode():
                output_ids = self._model.generate(**inputs, **gen_kwargs)

            # All inputs share the same padded length due to left-padding.
            input_len = inputs["input_ids"].shape[1]
            results = []
            for i in range(len(images)):
                new_ids = output_ids[i, input_len:]
                decoded = self._processor.decode(new_ids, skip_special_tokens=True)
                results.append(decoded.strip() or None)
            return results
        except Exception as exc:
            if is_vram_oom(exc):
                raise
            logger.error("JoyCaption batch inference error: %s", exc)
            logger.error(traceback.format_exc())
            return [None] * len(images)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _init(self) -> None:
        """Load the JoyCaption model with the configured precision."""

        t_start = time.perf_counter()
        try:
            # bitsandbytes is required for NF4/INT8 quantisation.
            if self._precision in ("nf4", "int8"):
                import bitsandbytes  # noqa: F401 - validates availability

            with locked_ml_import():
                from transformers import (
                    AutoProcessor,
                    BitsAndBytesConfig,
                    LlavaForConditionalGeneration,
                )

            logger.info(
                "[JoyCaption] Loading model %s (precision=%s, device=%s) …",
                _MODEL_NAME,
                self._precision,
                self._device,
            )

            quantization_config = None
            torch_dtype = None
            device_map: str | None = None

            use_cpu = self._device == "cpu"

            if use_cpu:
                # A load that does not fit is a native abort of the whole
                # server, not an exception. Raised here, the caller falls back.
                if not fits_in_ram(_CPU_RAM_MB, "JoyCaption"):
                    raise RuntimeError(
                        f"JoyCaption needs about {_CPU_RAM_MB} MB of RAM to run "
                        "on the CPU and this machine does not have that free"
                    )
                torch_dtype = torch.float32
                device_map = "cpu"
            elif self._precision == "nf4":
                # Skip the vision tower and projector - bitsandbytes incorrectly
                # quantizes SigLIP's NonDynamicallyQuantizableLinear layers to
                # uint8.  The skip-module names must be full dotted prefixes so
                # that should_convert_module's re.match check reaches all child
                # linear layers (e.g. "model.vision_tower" matches
                # "model.vision_tower.vision_model.head.attention.out_proj").
                _skip_modules = ["model.vision_tower", "model.multi_modal_projector"]
                quantization_config = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_quant_type="nf4",
                    bnb_4bit_use_double_quant=True,
                    bnb_4bit_compute_dtype=torch.bfloat16,
                    llm_int8_skip_modules=_skip_modules,
                )
                device_map = "auto"
            elif self._precision == "int8":
                _skip_modules = ["model.vision_tower", "model.multi_modal_projector"]
                quantization_config = BitsAndBytesConfig(
                    load_in_8bit=True,
                    llm_int8_skip_modules=_skip_modules,
                )
                device_map = "auto"
            elif self._precision == "bf16":
                torch_dtype = torch.bfloat16
                device_map = "auto"
            else:  # fp16
                torch_dtype = torch.float16
                device_map = "auto"

            t_proc = time.perf_counter()
            self._processor = from_pretrained_local_first(
                AutoProcessor,
                _MODEL_NAME,
                revision=_MODEL_REVISION,
            )
            logger.info(
                "[JoyCaption] Processor loaded in %.1fs",
                time.perf_counter() - t_proc,
            )

            # LLaMA tokenizers have no pad token by default; set it to EOS so
            # that batched inference with padding=True works correctly.
            _tok = getattr(self._processor, "tokenizer", None)
            if _tok is not None and _tok.pad_token is None:
                _tok.pad_token = _tok.eos_token
                logger.debug(
                    "[JoyCaption] Set tokenizer pad_token = eos_token for batch padding"
                )

            # PyTorch's F.interpolate does not support LANCZOS - patch the
            # image processor to use BICUBIC so inference doesn't crash.
            _ip = getattr(self._processor, "image_processor", None)
            if _ip is not None and hasattr(_ip, "resample"):
                from PIL.Image import Resampling

                if _ip.resample == Resampling.LANCZOS:
                    _ip.resample = Resampling.BICUBIC
                    logger.debug(
                        "[JoyCaption] Patched image processor resample: LANCZOS → BICUBIC"
                    )

            load_kwargs: dict[str, Any] = {
                "device_map": device_map,
                "revision": _MODEL_REVISION,
            }
            if quantization_config is not None:
                load_kwargs["quantization_config"] = quantization_config
            if torch_dtype is not None:
                load_kwargs["torch_dtype"] = torch_dtype

            t_weights = time.perf_counter()
            model = from_pretrained_local_first(
                LlavaForConditionalGeneration,
                _MODEL_NAME,
                **load_kwargs,
            )
            logger.info(
                "[JoyCaption] Weights loaded in %.1fs",
                time.perf_counter() - t_weights,
            )
            model.eval()

            # The vision tower and projector are excluded from quantization
            # (to avoid the SigLIP uint8 bug) so we must cast them explicitly
            # to the compute dtype.  In this version of transformers,
            # vision_tower and multi_modal_projector live under model.model.
            if self._precision in ("nf4", "int8"):
                _vision_dtype = torch.bfloat16
                _inner = getattr(model, "model", model)
                _vt = getattr(_inner, "vision_tower", None)
                _proj = getattr(_inner, "multi_modal_projector", None)
                if _vt is not None:
                    _vt.to(dtype=_vision_dtype)
                if _proj is not None:
                    _proj.to(dtype=_vision_dtype)

            self._model = model
            # CUDA or the CPU, and Metal is deliberately the CPU for now. The
            # hold is on *memory*, not on capability: bitsandbytes does support
            # mps, but ~8 GB of weights would come out of the machine's only
            # RAM, and the quantised kernels are generic PyTorch ops there
            # rather than tuned Metal ones. That is what `_precision_help()`
            # warns about at the point the precision is chosen; the plugin
            # stays selectable and simply runs where it is least likely to take
            # the machine with it. Routing it to mps is a measurement someone
            # has to make first, the way the tagger's 23.7x was made.
            self._model_device = (
                torch.device("cpu")
                if use_cpu
                else torch.device("cuda" if torch.cuda.is_available() else "cpu")
            )
            logger.info(
                "[JoyCaption] Model loaded successfully on %s (precision=%s) - total load time %.1fs",
                self._model_device,
                self._precision,
                time.perf_counter() - t_start,
            )
            if str(self._model_device) == "cpu":
                logger.warning(
                    "[JoyCaption] Running on CPU - inference will be very slow (~100s/image). "
                    "Set default_device=cuda in server-config.json to use the GPU."
                )

        except Exception as exc:
            self._model = None
            self._processor = None
            logger.error("Failed to load JoyCaption: %s", exc)
            raise


def _parse_suppress_tokens(value: Any) -> list[int]:
    """Parse a comma-separated integer string or list into list[int]."""
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        result = []
        for item in value:
            try:
                result.append(int(item))
            except (TypeError, ValueError):
                logger.warning("Invalid token ID in suppress_tokens list: %s", item)
        return result
    try:
        return [int(tok.strip()) for tok in str(value).split(",") if tok.strip()]
    except (TypeError, ValueError):
        logger.warning("Invalid token ID in suppress_tokens list: %s", value)
        return []


def _weights_vram_mb(precision: str) -> int:
    """What the weights take on the card at *precision*."""
    return _BASE_VRAM_MB if precision in ("nf4", "int8") else _UNQUANTISED_VRAM_MB


def _precision_help() -> str:
    """Return the ``precision`` parameter's help text for this machine.

    Computed rather than a literal because the honest advice differs by memory
    model, and the Auto-tagging screen renders this string directly. On a card
    the guidance is a straight VRAM trade against a dedicated resource. On
    Apple Silicon the memory being spent is the machine's only RAM, shared with
    the OS and everything else running, so the same numbers mean something much
    worse - which is worth saying where the choice is made rather than in a log
    nobody reads.

    NF4 and INT8 **do** work on Apple Silicon: bitsandbytes lists mps among its
    supported devices and upstream marks both LLM.int8() and QLoRA 4-bit as
    supported on macOS arm64. They run through device-agnostic PyTorch ops
    rather than tuned Metal kernels, which upstream flags as possibly lacking
    performance optimisation, and only the 8-bit *optimizers* are unimplemented
    - a training feature this plugin never uses. An earlier version of this text
    claimed bitsandbytes had no Metal backend at all and that NF4/INT8 would not
    load; that was wrong, and the constraint that actually bites is memory.
    """
    base = (
        "Quantisation precision. NF4/INT8 use bitsandbytes and require less "
        "device memory; BF16/FP16 require more but are faster."
    )
    if not is_apple_silicon():
        return base + (
            " On a card with 16 GB or less, part of a BF16/FP16 model runs from "
            "system memory and is much slower."
        )
    ram_gb = physical_memory_mb() / 1024.0
    machine = f"this {ram_gb:.0f} GB machine" if ram_gb > 0 else "this machine"
    return (
        base + "  WARNING: device memory is system RAM on "
        f"{machine}, shared with the OS and everything else running. NF4 needs "
        "~8 GB for the weights alone and BF16/FP16 need ~16 GB, so the larger "
        "precisions are out of reach on most Macs and NF4 itself needs a 16 GB "
        "machine or better. NF4/INT8 do run here, but through generic PyTorch "
        "ops rather than tuned Metal kernels, so expect them to be slow."
    )


class JoyCaptionPlugin(TaggerPlugin):
    """TaggerPlugin for fancyfeast/llama-joycaption-beta-one-hf-llava.

    Supports both tag generation and natural-language description generation.
    Uses ``bitsandbytes`` for NF4/INT8 quantisation; the import is lazy so a
    broken ``bitsandbytes`` install only disables this plugin and does not
    prevent the rest of the application from starting.  ``bitsandbytes`` is
    installed as a regular dependency and supports Linux, macOS, and Windows.

    Attributes:
        name: Plugin identifier used in ``tagger_settings``.
        display_name: Human-readable label shown in the UI.
        description: Short description.
        author, license, models: Header fields, see :class:`TaggerPlugin`.
        supports_tags: JoyCaption can produce Danbooru-style tags.
        supports_descriptions: JoyCaption can generate captions.
        requires_download: Model must be downloaded on first use.
        default_enabled: Disabled by default.
    """

    name: str = "joycaption"
    display_name: str = "JoyCaption"
    description: str = (
        "LLaVA-style LLM captioner - generates detailed descriptions and "
        "Danbooru tags. HEAVY: needs ~8 GB of device memory for the weights "
        "alone (NF4) plus ~0.5 GB per image, and the NF4/INT8 options need "
        "bitsandbytes. On a shared-memory machine (Apple Silicon) that is "
        "taken from the same RAM the OS and everything else is using, so an "
        "8 GB machine cannot run it at all and a 16 GB one will be tight."
    )
    author: str = "Gaute Lindkvist <lindkvis@gmail.com>"
    license: str = "GPL-3.0-only"
    models: list[dict[str, str]] = [
        {
            "name": "fancyfeast/llama-joycaption-beta-one-hf-llava",
            # Not an SPDX id and not a declared one: the repo carries no
            # `license` field at all, and this is the licence file it actually
            # ships. Saying so is the point - a user weighing these terms has
            # to read them, and "MIT" here would be a confident lie. The
            # checkpoint is a composite (Llama-3.1-8B-Instruct plus a
            # google/siglip2 vision tower, Apache-2.0, bundled in the same
            # snapshot); the Llama terms are the restrictive half.
            "license": "Llama 3.1 Community License (per LLAMA_LICENSE in the repo)",
        },
    ]
    supports_tags: bool = True
    supports_descriptions: bool = True
    requires_download: bool = True
    # Never spilled: ~100 s per image on the CPU, and _CPU_RAM_MB of RAM.
    cpu_spillover: bool = False
    default_enabled: bool = False

    def __init__(self) -> None:
        self._service: JoyCaptionService | None = None

    # ------------------------------------------------------------------
    # Infrastructure binding
    # ------------------------------------------------------------------

    def setup(self, device: str) -> None:
        """Create the underlying :class:`JoyCaptionService`, or reuse the existing one.

        Calling this method repeatedly is safe: if a service already exists for
        the same device the existing instance - and any model loaded into it -
        is preserved.  A new service is only created when the device changes (in
        which case the old model is unloaded automatically via garbage collection).

        Args:
            device: Inference device string (``"cuda"`` or ``"cpu"``).
        """
        if self._service is not None and self._service._device == device:
            return
        self._service = JoyCaptionService(device=device)

    @property
    def service(self) -> JoyCaptionService:
        """Return the underlying :class:`JoyCaptionService` (raises if not set up)."""
        if self._service is None:
            raise RuntimeError("JoyCaptionPlugin.setup() has not been called")
        return self._service

    # ------------------------------------------------------------------
    # TaggerPlugin interface
    # ------------------------------------------------------------------

    def parameter_schema(self) -> list[dict[str, Any]]:
        """Return parameter definitions for JoyCaption."""
        return [
            {
                "name": "precision",
                "label": "Precision",
                "type": "select",
                "default": "nf4",
                "description": _precision_help(),
                "options": [
                    {"value": "nf4", "label": "NF4 (~5 GB VRAM)"},
                    {"value": "int8", "label": "INT8 (~8 GB VRAM)"},
                    {"value": "bf16", "label": "BF16 (~16 GB VRAM)"},
                    {"value": "fp16", "label": "FP16 (~16 GB VRAM)"},
                ],
            },
            {
                "name": "temperature",
                "label": "Temperature",
                "type": "number",
                "default": 0.1,
                "min": 0.0,
                "max": 2.0,
                "step": 0.05,
                "description": "Sampling temperature. 0 = greedy decoding.",
            },
            {
                "name": "top_k",
                "label": "Top-K",
                "type": "integer",
                "default": 0,
                "min": 0,
                "max": 200,
                "step": 1,
                "description": "Top-K sampling. 0 = disabled.",
            },
            {
                "name": "top_p",
                "label": "Top-P (nucleus)",
                "type": "number",
                "default": 0.3,
                "min": 0.0,
                "max": 1.0,
                "step": 0.01,
                "description": "Nucleus sampling probability. 1.0 = disabled.",
            },
            {
                "name": "max_new_tokens",
                "label": "Max new tokens (descriptions)",
                "type": "integer",
                "default": 256,
                "min": 32,
                "max": 1024,
                "step": 32,
                "description": "Maximum tokens to generate for descriptions.",
            },
            {
                "name": "max_new_tokens_tags",
                "label": "Max new tokens (tags)",
                "type": "integer",
                "default": 512,
                "min": 32,
                "max": 1024,
                "step": 32,
                "description": "Maximum tokens to generate for tag output. A typical full Danbooru tag list needs 400–600 tokens; increase if tags are cut off alphabetically mid-list.",
            },
            {
                "name": "tag_batch_size",
                "label": "Tag batch size",
                "type": "integer",
                "default": 4,
                "min": 1,
                "max": 16,
                "step": 1,
                "description": "Number of images to process in one GPU batch during tagging. Higher = faster but more VRAM.",
            },
            {
                "name": "suppress_tokens",
                "label": "Suppress tokens",
                "type": "csv-int",
                "default": "",
                "description": (
                    "Comma-separated token IDs to suppress during generation. "
                    "Leave blank to suppress nothing."
                ),
            },
            {
                "name": "description_prompt",
                "label": "Description prompt",
                "type": "textarea",
                "default": _DEFAULT_DESCRIPTION_PROMPT,
                "description": (
                    "System prompt used when generating image descriptions."
                ),
            },
            {
                "name": "tag_prompt",
                "label": "Tag prompt",
                "type": "textarea",
                "default": _DEFAULT_TAG_PROMPT,
                "description": (
                    "System prompt used when generating Danbooru-style tags."
                ),
            },
        ]

    def needs_download(self, parameters: dict[str, Any] | None = None) -> bool:
        """Return ``True`` unless the config and every weight shard are in the HF cache.

        An interrupted download can leave ``config.json`` without all the shards
        that ``model.safetensors.index.json`` lists.
        """
        try:
            from huggingface_hub import try_to_load_from_cache  # type: ignore[import]

            def cached(filename: str) -> str | None:
                path = try_to_load_from_cache(
                    _MODEL_NAME, filename, revision=_MODEL_REVISION
                )
                # A file recorded as missing from the repo answers a marker, not None.
                return path if isinstance(path, str) else None

            index_path = cached("model.safetensors.index.json")
            if cached("config.json") is None or index_path is None:
                return True
            with open(index_path, encoding="utf-8") as handle:
                shards = set(json.load(handle)["weight_map"].values())
            return any(cached(shard) is None for shard in shards)
        except Exception:
            # Best-effort cache probe: if we cannot tell, assume the model needs
            # downloading. True IS the safe default; download() surfaces real errors.
            return True

    def download(
        self,
        parameters: dict[str, Any] | None = None,
        progress_callback=None,
    ) -> None:
        """Download JoyCaption model files into the HuggingFace cache.

        Args:
            parameters: Unused (all precisions share the same base repo).
            progress_callback: Optional progress reporting callback.
        """
        try:
            from huggingface_hub import snapshot_download  # type: ignore[import]

            logger.info("[JoyCaption] Starting download of %s …", _MODEL_NAME)
            snapshot_download(
                _MODEL_NAME,
                revision=_MODEL_REVISION,
                ignore_patterns=["*.msgpack", "*.h5", "flax_model*"],
            )
            logger.info("[JoyCaption] Download complete: %s", _MODEL_NAME)
        except Exception as exc:
            logger.error("[JoyCaption] Download failed: %s", exc)
            raise

    def init(self, parameters: dict[str, Any]) -> None:
        """Load the model into memory with the requested precision.

        Args:
            parameters: Plugin parameters (uses ``precision``).
        """
        precision = str(parameters.get("precision", "nf4"))
        already_loaded = self.is_loaded()
        logger.info(
            "[JoyCaption] init() called - precision=%s, already_loaded=%s",
            precision,
            already_loaded,
        )
        if is_apple_silicon():
            logger.warning(
                "[JoyCaption] Apple Silicon: this model needs ~%d MB for its "
                "weights plus ~%d MB per image, taken from system RAM rather "
                "than a card (this machine has %d MB). Precision %r will run, "
                "but bitsandbytes has no tuned Metal kernels, so expect it to "
                "be slow as well as large.",
                _weights_vram_mb(precision),
                _PER_IMAGE_VRAM_MB,
                physical_memory_mb(),
                precision,
            )
        self.service.ensure_ready(precision=precision)
        logger.info("[JoyCaption] init() complete - loaded=%s", self.is_loaded())

    def unload(self) -> None:
        """Unload JoyCaption from memory."""
        if self._service is not None:
            self._service.unload()

    def is_loaded(self) -> bool:
        """Return ``True`` if the model is in memory."""
        if self._service is None:
            return False
        return self._service.is_loaded()

    def list_downloaded_artifacts(self) -> list[dict[str, Any]]:
        """Return one entry per downloaded artifact in the HF cache."""
        from huggingface_hub import (  # type: ignore[import]
            CacheNotFound,
            scan_cache_dir,
        )

        try:
            cache_info = scan_cache_dir()
            for repo in cache_info.repos:
                if repo.repo_id == _MODEL_NAME:
                    return [
                        {
                            "id": "base",
                            "label": "Base model",
                            "size_bytes": repo.size_on_disk,
                        }
                    ]
        except CacheNotFound as exc:
            # The usual case before the first download.
            logger.debug("No HuggingFace cache yet, so no JoyCaption: %s", exc)
        except Exception:
            logger.exception(
                "Could not read the HuggingFace cache; JoyCaption is shown as "
                "not downloaded"
            )
        return []

    def delete_artifact(self, artifact_id: str) -> None:
        """Delete the downloaded base model from the HF cache.

        Args:
            artifact_id: Must be ``"base"`` (the only supported artifact).
        """
        if artifact_id != "base":
            raise ValueError(f"Unknown JoyCaption artifact: {artifact_id!r}")
        try:
            from huggingface_hub import scan_cache_dir  # type: ignore[import]

            cache_info = scan_cache_dir()
            delete_strategy = cache_info.delete_revisions(
                *[
                    rev.commit_hash
                    for repo in cache_info.repos
                    if repo.repo_id == _MODEL_NAME
                    for rev in repo.revisions
                ]
            )
            delete_strategy.execute()
            logger.debug("JoyCaption model deleted from cache.")
        except Exception as exc:
            logger.error("Failed to delete JoyCaption artifact: %s", exc)
            raise

    def estimated_vram_mb(
        self, image_count: int, parameters: dict[str, Any] | None = None
    ) -> int:
        """Estimate peak VRAM for processing *image_count* images.

        A model that is *not yet resident* is charged in full, because the host
        asks this before it loads and only on a CUDA engine: returning 0 for a
        cold start would bill nothing for the weights that are about to be
        allocated, which is the OOM the budget exists to prevent (#967). Only a
        model already sitting on the CPU costs nothing.

        Weights already on the card are not charged again: the host compares
        this with the memory that is free *beside* them, so a second charge
        could hold back every batch after the first. A change of precision
        frees the old weights before it loads the new ones.

        BF16 and FP16 load on a card too small for them: the loader fills the
        card and leaves the rest of the weights in system memory. The full
        charge would be refused there for ever, so it is the quantised
        footprint. What the loader keeps free is less than a batch and the
        host's safety margin, but the first batch ran in it. So the ones after
        it are charged a single picture, and wait only while another program
        holds that room.

        Args:
            image_count: Number of images.
            parameters: Plugin parameters (uses ``precision``).

        Returns:
            Estimated VRAM in MB.
        """
        if self._service is not None and str(self._service._model_device) == "cpu":
            return 0
        weights = _weights_vram_mb(str((parameters or {}).get("precision", "nf4")))
        images = _PER_IMAGE_VRAM_MB * max(1, image_count)
        if weights > _BASE_VRAM_MB and not arbiter().fits_an_idle_card(
            weights + images
        ):
            weights = _BASE_VRAM_MB
        if self.is_loaded():
            weights = max(0, weights - _weights_vram_mb(self._service._precision))
            # accelerate records the map only for a model it split.
            placed = getattr(self._service._model, "hf_device_map", {}).values()
            if "cpu" in placed or "disk" in placed:
                images = _PER_IMAGE_VRAM_MB
        return weights + images

    def effective_batch_size(self, parameters: dict[str, Any] | None = None) -> int:
        """Return the GPU inference batch size (``tag_batch_size`` parameter)."""
        if parameters:
            return max(1, int(parameters.get("tag_batch_size", 4)))
        return 4

    def tag_images(
        self,
        image_paths: list,
        parameters: dict[str, Any],
        preloaded=None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, list[TagResult]]:
        """Generate Danbooru-style tags for each image.

        Images are processed in GPU batches (controlled by ``tag_batch_size``)
        for significantly higher throughput than one-at-a-time inference.
        LLM output has no per-tag confidence score; all ``TagResult`` entries
        carry ``confidence=None``.

        Args:
            image_paths: Absolute paths to image files.
            parameters: Plugin parameters.
            preloaded: Unused.
            stop_event: If set, processing stops after the current batch.

        Returns:
            ``{path: list[TagResult]}`` - empty list on per-image failure.

        Raises:
            Exception: An out-of-GPU-memory error, rather than empty lists.
        """
        tag_prompt = str(parameters.get("tag_prompt", _DEFAULT_TAG_PROMPT))
        tag_batch_size = max(1, int(parameters.get("tag_batch_size", 4)))
        # Use a tag-specific token budget; fall back to the shared max_new_tokens.
        max_new_tokens_tags = int(
            parameters.get("max_new_tokens_tags")
            or parameters.get("max_new_tokens", 512)
        )
        tag_params = {**parameters, "max_new_tokens": max_new_tokens_tags}

        results: dict[str, list[TagResult]] = {}
        logger.debug(
            "[JoyCaption] tag_images() - %d image(s), batch_size=%d, max_new_tokens=%d",
            len(image_paths),
            tag_batch_size,
            max_new_tokens_tags,
        )

        batch_paths: list[str] = []
        batch_images: list[Image.Image] = []

        def _flush_batch() -> None:
            if not batch_paths:
                return
            captions = self.service.generate_captions_batch(
                batch_images, tag_prompt, tag_params
            )
            for path_str, raw in zip(batch_paths, captions):
                tags = _parse_tags(raw) if raw else []
                logger.debug("[JoyCaption] Tagged %s → %d tag(s)", path_str, len(tags))
                results[path_str] = tags
            batch_paths.clear()
            batch_images.clear()

        for path in image_paths:
            if stop_event is not None and stop_event.is_set():
                logger.debug(
                    "JoyCaption generate tags stop-event reached, ending early."
                )
                break
            path_str = str(path)
            ext = os.path.splitext(path_str)[1].lower()
            if ext in _VIDEO_EXTS:
                results[path_str] = []
                continue
            try:
                image = opaque_rgb(Image.open(path_str))
                image = _resize_to_max_dim(image, max_dim=512)
                batch_paths.append(path_str)
                batch_images.append(image)
                if len(batch_paths) >= tag_batch_size:
                    _flush_batch()
            except Exception as exc:
                if is_vram_oom(exc):
                    raise
                logger.warning(
                    "[JoyCaption] Failed to load image %s: %s", path_str, exc
                )
                results[path_str] = []

        _flush_batch()  # process any remaining images

        logger.debug("[JoyCaption] tag_images() complete - %d results", len(results))
        return results

    def generate_descriptions(
        self,
        image_paths: list,
        parameters: dict[str, Any],
        stop_event: threading.Event | None = None,
    ) -> dict[str, Optional[str]]:
        """Generate natural-language descriptions for each image.

        Args:
            image_paths: Absolute paths to image/video files.
            parameters: Plugin parameters.
            stop_event: If set, processing stops after the current image.

        Returns:
            ``{path: caption_str}`` - value is ``None`` on failure.

        Raises:
            Exception: An out-of-GPU-memory error, which the task retries.
        """
        desc_prompt = str(
            parameters.get("description_prompt", _DEFAULT_DESCRIPTION_PROMPT)
        )
        results: dict[str, Optional[str]] = {}
        logger.debug(
            "[JoyCaption] generate_descriptions() - %d image(s)", len(image_paths)
        )

        for path in image_paths:
            if stop_event is not None and stop_event.is_set():
                logger.debug(
                    "JoyCaption generate descriptions stop-event reached, ending early."
                )
                break
            path_str = str(path)
            ext = os.path.splitext(path_str)[1].lower()
            if ext in _VIDEO_EXTS:
                results[path_str] = None
                continue
            try:
                image = opaque_rgb(Image.open(path_str))
                image = _resize_to_max_dim(image, max_dim=640)
                caption = self.service.generate_caption(image, desc_prompt, parameters)
                logger.debug(
                    "[JoyCaption] Described %s → %d characters",
                    path_str,
                    len(caption or ""),
                )
                results[path_str] = caption
            except Exception as exc:
                if is_vram_oom(exc):
                    raise
                logger.warning(
                    "[JoyCaption] Description failed for %s: %s", path_str, exc
                )
                results[path_str] = None

        logger.debug(
            "[JoyCaption] generate_descriptions() complete - %d results", len(results)
        )
        return results


def _parse_tags(raw: str) -> list[TagResult]:
    """Split comma-separated LLM output into TagResult list.

    Applies ``sanitise_tag`` to normalise each token.  Tags without any
    alphabetic characters after sanitisation are discarded.  All ``TagResult``
    entries carry ``confidence=None`` because LLM decoding does not produce
    per-token probabilities in the generation pipeline.

    Args:
        raw: Raw comma-separated text from the model.

    Returns:
        Deduplicated, sanitised list of TagResult objects.
    """
    seen: set[str] = set()
    results: list[TagResult] = []
    for token in raw.split(","):
        cleaned = sanitise_tag(token.strip())
        if not cleaned or not any(c.isalpha() for c in cleaned):
            continue
        if cleaned in seen:
            continue
        seen.add(cleaned)
        results.append(TagResult(tag=cleaned, confidence=None))
    return results
