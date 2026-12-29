"""JoyCaption tagger and captioner, run by llama.cpp's ``llama-server``.

The model is JoyCaption Beta One as GGUF: a quantised Llama 3.1 8B and a
SigLIP vision projector, pinned by revision and by SHA-256. A pinned
``llama-server`` build runs it in a child process (see :mod:`llama_server`),
so the plugin needs neither torch, transformers nor bitsandbytes.

llama.cpp does not know this model, so three things the original processor
does are done here: the message puts the picture between the model's two marker
tokens, the projector file is one with the original's normalisation and
activation, and the picture is squashed to the vision tower's own size.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from PIL import Image

from pixlstash.pixl_logging import get_logger
from pixlstash.resources.arbiter import arbiter
from pixlstash.resources.ledger import fits_in_ram
from pixlstash.tagger_plugins import llama_server
from pixlstash.tagger_plugins.base import TagResult, TaggerPlugin
from pixlstash.tagger_plugins.llama_server import LlamaServer, LlamaServerError
from pixlstash.utils.accelerator import (
    MPS,
    accelerator_total_memory_mb,
    is_apple_silicon,
    physical_memory_mb,
)
from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.model_utils import hub_files_local_first
from pixlstash.utils.service.caption_utils import sanitise_tag
from pixlstash.utils.vram_utils import is_vram_oom

logger = get_logger(__name__)

GGUF_REPO = "concedo/llama-joycaption-beta-one-hf-llava-mmproj-gguf"
GGUF_REVISION = "acfe6bf78ae4e411cd5c7c8f4a71ba01f26a5b97"
PROJECTOR_REPO = "filvyb/llama-joycaption-beta-one-hf-llava-GGUF"
PROJECTOR_REVISION = "e6fcc17ea43a497fd1cbcadf8987ceb4c71977df"

_SYSTEM_PROMPT = "You are a helpful image analysis assistant."
_DEFAULT_DESCRIPTION_PROMPT = "Write a long detailed description for this image."
_DEFAULT_TAG_PROMPT = (
    "Generate only comma-separated Danbooru tags. "
    "Only add general tags. "
    "Include counts (1girl), appearance, clothing, accessories, pose, "
    "expression, actions, background. "
    "Use precise Danbooru syntax. No extra text."
)


@dataclass(frozen=True)
class GgufFile:
    """One file of a Hub repo, pinned by revision and by content."""

    repo: str
    revision: str
    filename: str
    sha256: str
    size: int

    @property
    def size_mb(self) -> int:
        return self.size // (1024 * 1024)


# Not the projector in GGUF_REPO: its header has CLIP's mean and std and
# use_gelu off, so llama.cpp runs the vision tower with the wrong normalisation
# and activation.
_PROJECTOR = GgufFile(
    PROJECTOR_REPO,
    PROJECTOR_REVISION,
    "llama-joycaption-beta-one.mmproj-f16.gguf",
    "7d1b0f94a1c792ff33cfc77fc230b3d1f5c202208939f6d90658c84095c73080",
    871494368,
)
_WEIGHTS: dict[str, GgufFile] = {
    "q4_k": GgufFile(
        GGUF_REPO,
        GGUF_REVISION,
        "Llama-Joycaption-Beta-One-Hf-Llava-Q4_K.gguf",
        "e8ae55dd07e61d541ab741d6ed63e7810192cea65d7ef8cda69b2a99fb06dc15",
        4920735936,
    ),
    "q8_0": GgufFile(
        GGUF_REPO,
        GGUF_REVISION,
        "Llama-Joycaption-Beta-One-Hf-Llava-Q8_0.gguf",
        "914fccbc28d0bdf87bab2937f58707bbc33556021664cd16a9666607d4058b99",
        8540772544,
    ),
}
_HUB_REPOS = frozenset(gguf.repo for gguf in (*_WEIGHTS.values(), _PROJECTOR))
DEFAULT_PRECISION = "q4_k"
# What a setting saved by the transformers build means now. NF4 was the 4-bit
# default; the 8-bit and 16-bit choices get the 8-bit file, the closest one
# that is still downloaded.
_LEGACY_PRECISIONS = {"nf4": "q4_k", "int8": "q8_0", "bf16": "q8_0", "fp16": "q8_0"}

# Each slot holds one picture (729 tokens from the projector), the prompt and
# the answer, which is at most 1024 tokens by the schema below.
_CONTEXT_PER_SLOT = 2048
# The KV cache of one slot: 32 layers x 8 heads x 128 dims x 2 (K and V) x
# 2 bytes, 128 KiB a token.
_PER_IMAGE_VRAM_MB = _CONTEXT_PER_SLOT * 128 // 1024
# What the process takes beside the weights and the KV cache. On the CPU, with
# Q4_K and one slot, that was 320 MB, 154 of them llama.cpp's compute buffers.
# No GPU was measured, so this keeps more room.
_COMPUTE_MB = 600
# The size of ``token_embd.weight``. llama.cpp keeps it in RAM, also when every
# layer runs on a card.
_EMBEDDINGS_MB = {"q4_k": 281, "q8_0": 532}
# On the CPU every layer runs there, so the most a description waits is longer.
_CPU_ANSWER_TIMEOUT_S = 1800.0
_GPU_ANSWER_TIMEOUT_S = 300.0
_ALL_LAYERS = 999

_CHAT_TEMPLATE = (
    Path(__file__).resolve().parent.parent / "data/joycaption/chat_template.jinja"
)
_PICTURE_SIZE = (384, 384)
# The model was trained with these two tokens around the picture. The message
# carries them because the chat template never sees a picture part: before it
# runs, llama-server joins the parts into one text, with no newline next to a
# picture.
_PICTURE_START = "<|reserved_special_token_70|>"
_PICTURE_END = "<|reserved_special_token_71|>"

_VIDEO_EXTS = frozenset({".mp4", ".avi", ".mov", ".mkv", ".webm", ".flv", ".wmv"})


def resolve_precision(value: Any) -> str:
    """The GGUF quantisation a saved ``precision`` setting asks for."""
    text = str(value or DEFAULT_PRECISION).strip().lower()
    if text in _WEIGHTS:
        return text
    if text in _LEGACY_PRECISIONS:
        return _LEGACY_PRECISIONS[text]
    logger.warning(
        "[JoyCaption] Unknown precision %r; using %s.", value, DEFAULT_PRECISION
    )
    return DEFAULT_PRECISION


def footprint_mb(precision: str, slots: int) -> int:
    """Memory the server takes for *precision* with *slots* parallel requests."""
    weights = _WEIGHTS[resolve_precision(precision)]
    return (
        weights.size_mb
        + _PROJECTOR.size_mb
        + _COMPUTE_MB
        + _PER_IMAGE_VRAM_MB * max(1, slots)
    )


def _gpu_footprint_mb(precision: str, slots: int) -> int:
    """The part of :func:`footprint_mb` in the GPU's memory; on a Mac, all of it."""
    whole_mb = footprint_mb(precision, slots)
    if is_apple_silicon():
        return whole_mb
    return whole_mb - _EMBEDDINGS_MB[resolve_precision(precision)]


def _default_tag_batch_size() -> int:
    """One picture at a time where the GPU's memory is the machine's only RAM."""
    return 1 if is_apple_silicon() else 4


def _asked_tag_batch_size(parameters: dict[str, Any] | None) -> int:
    """The ``tag_batch_size`` setting, or this machine's default."""
    default = _default_tag_batch_size()
    return max(1, int((parameters or {}).get("tag_batch_size", default)))


def _tag_batch_size(parameters: dict[str, Any] | None) -> int:
    """How many pictures the server works on at once.

    The setting, or 1 where the server never fits with that many slots, by the
    VRAM limit or the card: fewer pictures at a time are better than none.
    """
    slots = _asked_tag_batch_size(parameters)
    precision = resolve_precision((parameters or {}).get("precision"))
    return 1 if arbiter().never_fits(_gpu_footprint_mb(precision, slots)) else slots


def _squash(image: Image.Image) -> Image.Image:
    """*image* as the model was trained to see it: 384x384, the shape ignored.

    It looks wrong and is right. The original's processor squashes every
    picture into this square, and its author says not to pad. llama.cpp pads,
    but it leaves a picture that already has this size alone.
    """
    return image.resize(_PICTURE_SIZE, Image.LANCZOS)


def _image_url(image: Image.Image) -> str:
    """*image* as a PNG data URL, the form the chat API takes."""
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def _sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


# Which GGUF files were hashed and matched, so the 5-9 GB hash runs once per file.
_STAMPS_FILE = "verified-gguf.json"
_STAMPS_LOCK = threading.Lock()


def _stamps_path() -> str:
    return os.path.join(llama_server.engine_root(), _STAMPS_FILE)


def _read_stamps() -> dict[str, list]:
    try:
        with open(_stamps_path(), encoding="utf-8") as fh:
            stamps = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning(
            "[JoyCaption] Could not read %s (%s); the model files are hashed again.",
            _stamps_path(),
            exc,
        )
        return {}
    return stamps if isinstance(stamps, dict) else {}


def _write_stamps(stamps: dict[str, list]) -> None:
    path = _stamps_path()
    fd, partial = tempfile.mkstemp(
        prefix=_STAMPS_FILE, suffix=".partial", dir=os.path.dirname(path)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(stamps, fh)
        replace_file(partial, path)
    except OSError as exc:
        logger.warning(
            "[JoyCaption] Could not record which model files were checked (%s); "
            "they are hashed again on the next load.",
            exc,
        )
        if os.path.exists(partial):
            os.remove(partial)


def _discard(path: str) -> None:
    """Delete a cached file: the blob it resolves to, then the link to it.

    Deleting only the link is not enough. The Hub client relinks a blob it
    still has instead of downloading it again.
    """
    for target in dict.fromkeys((os.path.realpath(path), path)):
        try:
            os.remove(target)
        except FileNotFoundError:
            logger.debug("[JoyCaption] %s was already gone", target)


def _verify(path: str, gguf: GgufFile) -> None:
    """Refuse *path* unless it is *gguf*. A refused file is deleted.

    The full hash runs once per file and is remembered by path, size and
    modification time, so a file that changes is hashed again.
    """
    real = os.path.realpath(path)
    size = os.stat(real).st_size
    if size != gguf.size:
        _discard(path)
        raise RuntimeError(
            f"{gguf.repo}/{gguf.filename} is {size} bytes, not the pinned "
            f"{gguf.size}. It was deleted; it is downloaded again on the next try."
        )
    with _STAMPS_LOCK:
        stat = os.stat(real)
        stamp = [stat.st_size, stat.st_mtime_ns, gguf.sha256]
        stamps = _read_stamps()
        if stamps.get(real) == stamp:
            return
        logger.info("[JoyCaption] Checking the SHA-256 of %s …", gguf.filename)
        got = _sha256_of(real)
        if got != gguf.sha256:
            _discard(path)
            raise RuntimeError(
                f"{gguf.repo}/{gguf.filename} has SHA-256 {got}, not the pinned "
                f"{gguf.sha256}. It was deleted; it is downloaded again on the "
                "next try."
            )
        stamps[real] = stamp
        _write_stamps(stamps)


def _verified_gguf(files: list[GgufFile]) -> list[str]:
    """Paths to *files*, downloaded on a miss, each checked against its pin."""
    paths = []
    for gguf in files:
        path = hub_files_local_first(gguf.repo, [gguf.filename], gguf.revision)[0]
        _verify(path, gguf)
        paths.append(path)
    return paths


def _cached_gguf(files: list[GgufFile]) -> list[str] | None:
    """Paths to *files* in the Hub cache, or None when any is missing."""
    # Local import: huggingface_hub is only needed to find the files.
    from huggingface_hub import try_to_load_from_cache

    paths = []
    for gguf in files:
        try:
            path = try_to_load_from_cache(
                gguf.repo, gguf.filename, revision=gguf.revision
            )
        except (OSError, ValueError) as exc:
            logger.warning(
                "[JoyCaption] Could not look up %s in the Hub cache: %s",
                gguf.filename,
                exc,
            )
            return None
        if not isinstance(path, str) or not os.path.isfile(path):
            return None
        paths.append(path)
    return paths


def _sampling_options(parameters: dict[str, Any]) -> dict[str, Any]:
    """The chat request's sampling fields from the plugin parameters.

    ``samplers`` is what the transformers build applied, in its order. On its
    own, llama.cpp applies the temperature last and adds ``min_p`` at 0.05.
    """
    options: dict[str, Any] = {
        "temperature": max(0.0, float(parameters.get("temperature", 0.1))),
        "top_k": max(0, int(parameters.get("top_k", 0))),
        "top_p": float(parameters.get("top_p", 0.3)),
        "samplers": ["temperature", "top_k", "top_p"],
        "max_tokens": int(parameters.get("max_new_tokens", 256)),
    }
    suppress = _parse_suppress_tokens(parameters.get("suppress_tokens", ""))
    if suppress:
        options["logit_bias"] = [[token, False] for token in suppress]
    return options


class JoyCaptionService:
    """One JoyCaption model, served by one ``llama-server``.

    Attributes:
        _device: Inference device string.
        _precision: A key of ``_WEIGHTS``.
        _slots: Requests the server runs at the same time.
        _server: The running server, or None.
        _model_device: Where the model runs once loaded: ``cpu`` when no layer
            is offloaded, else the device. None before a load.
        _load_lock: Serialises loading against unloading.
            ``ModelLifecycleManager.aggressive_unload`` calls ``unload`` from
            the idle and shutdown paths, which know nothing about a load in
            flight. Stopping a server another thread is still starting would
            leave one running that nothing owns.
    """

    def __init__(self, device: str, precision: str = DEFAULT_PRECISION) -> None:
        self._device = device
        self._precision = resolve_precision(precision)
        self._slots = 1
        self._load_lock = threading.RLock()
        self._server: LlamaServer | None = None
        self._model_device: Optional[str] = None

    def is_loaded(self) -> bool:
        """Return True if the server is running with the model loaded."""
        return self._server is not None and self._server.is_running()

    def ensure_ready(
        self, precision: str | None = None, slots: int | None = None
    ) -> None:
        """Start the server if it is not running, restarting it on a change."""
        with self._load_lock:
            wanted = resolve_precision(precision) if precision is not None else None
            wanted_slots = self._slots_for(slots) if slots is not None else None
            if (wanted is not None and wanted != self._precision) or (
                wanted_slots is not None and wanted_slots != self._slots
            ):
                self.unload()
                self._precision = wanted or self._precision
                self._slots = wanted_slots or self._slots
            if self.is_loaded():
                return
            self._init()

    def unload(self) -> None:
        """Stop the server. Blocks while a load is in flight."""
        with self._load_lock:
            server, self._server = self._server, None
            self._model_device = None
            if server is not None:
                server.stop()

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
            The generated text, or None when the server could not answer for
            this picture.

        Raises:
            LlamaServerError: The server is no longer running, or it ran out
                of GPU memory. Every picture after this one would fail too,
                and a None would clear their captions, so the batch fails
                instead.
        """
        server = self._server
        if server is None:
            raise LlamaServerError(
                "JoyCaption is not loaded; call ensure_ready() first"
            )
        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _PICTURE_START},
                    {"type": "image_url", "image_url": {"url": _image_url(image)}},
                    # lstrip: the original template does it too.
                    {"type": "text", "text": _PICTURE_END + prompt.lstrip()},
                ],
            },
        ]
        timeout = (
            _CPU_ANSWER_TIMEOUT_S
            if self._model_device == "cpu"
            else _GPU_ANSWER_TIMEOUT_S
        )
        try:
            text = server.chat(messages, _sampling_options(parameters), timeout)
        except LlamaServerError as exc:
            # A full card says nothing about the picture; the task retries.
            if not server.is_running() or is_vram_oom(exc):
                raise
            logger.error("[JoyCaption] The server could not answer: %s", exc)
            return None
        return text.strip() or None

    def generate_captions_batch(
        self,
        images: list[Image.Image],
        prompt: str,
        parameters: dict[str, Any],
    ) -> list[Optional[str]]:
        """Caption *images* as parallel requests, one per server slot.

        Args:
            images: RGB PIL images to caption.
            prompt: Shared user-role prompt (same for every image in the batch).
            parameters: Plugin parameters.

        Returns:
            One string per image, in order, ``None`` for any that failed.

        Raises:
            LlamaServerError: The server stopped running during the batch, or
                ran out of GPU memory.
        """
        if not images:
            return []
        results: list[Optional[str]] = [None] * len(images)
        errors: list[BaseException] = []

        def _one(index: int) -> None:
            try:
                results[index] = self.generate_caption(
                    images[index], prompt, parameters
                )
            except LlamaServerError as exc:
                # The server is gone or out of memory. Re-raised on the
                # caller's thread.
                errors.append(exc)
            except Exception as exc:
                logger.exception(
                    "[JoyCaption] Picture %d of %d in the batch failed: %s",
                    index + 1,
                    len(images),
                    exc,
                )

        workers = [
            threading.Thread(target=_one, args=(index,), daemon=True)
            for index in range(len(images))
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        if errors:
            raise errors[0]
        return results

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _slots_for(self, requested: int) -> int:
        """Parallel slots: one on the CPU, where they only share the cores."""
        if self._device == "cpu":
            return 1
        return max(1, int(requested))

    def _init(self) -> None:
        """Install the server build if needed and start it with the model."""
        t_start = time.perf_counter()
        build = llama_server.select_build(self._device)
        gpu = build.gpu and self._device != "cpu"
        need_mb = footprint_mb(self._precision, self._slots)
        # A model that does not fit is swapped through, which stalls the whole
        # machine. Refused here, the caller falls back.
        if not gpu and not fits_in_ram(need_mb, "JoyCaption"):
            raise RuntimeError(
                f"JoyCaption ({self._precision}) needs about {need_mb} MB of RAM "
                "to run on the CPU and this machine does not have that free"
            )
        # On Apple Silicon the GPU works in that same RAM. Total, not free: a
        # Mac makes room by compressing other apps' memory, so its free figure
        # would refuse a 16 GB machine that can run the model.
        limit_mb = accelerator_total_memory_mb(MPS) if self._device == MPS else 0
        if gpu and 0 < limit_mb < need_mb:
            raise RuntimeError(
                f"JoyCaption ({self._precision}) needs about {need_mb} MB and the "
                f"GPU of this Mac can use about {limit_mb} MB of its RAM"
            )
        # Downloaded here on a miss, as the transformers build did.
        paths = _verified_gguf([_WEIGHTS[self._precision], _PROJECTOR])
        llama_server.install(build)
        server = LlamaServer(
            llama_server.server_binary(build),
            paths[0],
            paths[1],
            gpu_layers=_ALL_LAYERS if gpu else 0,
            slots=self._slots,
            context_per_slot=_CONTEXT_PER_SLOT,
            chat_template=_CHAT_TEMPLATE.read_text(encoding="utf-8"),
        )
        logger.info(
            "[JoyCaption] Starting llama.cpp %s (%s) with %s, %d slot(s), on the %s",
            llama_server.LLAMA_CPP_BUILD,
            build.variant,
            self._precision,
            self._slots,
            "GPU" if gpu else "CPU",
        )
        server.start()
        self._server = server
        self._model_device = self._device if gpu else "cpu"
        logger.info(
            "[JoyCaption] Ready on %s (%s) in %.1fs",
            self._model_device,
            self._precision,
            time.perf_counter() - t_start,
        )
        if not gpu:
            logger.warning(
                "[JoyCaption] Running on the CPU. Expect about a minute per picture."
            )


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


def _precision_help() -> str:
    """Return the ``precision`` parameter's help text for this machine.

    Computed rather than a literal because the honest advice differs by memory
    model, and the Auto-tagging screen renders this string directly. On a card
    the guidance is a straight VRAM trade against a dedicated resource. On
    Apple Silicon the memory being spent is the machine's only RAM, shared with
    the OS and everything else running, so the same numbers mean something much
    worse, which is worth saying where the choice is made.
    """
    q4 = _gpu_footprint_mb("q4_k", 1) / 1024.0
    q8 = _gpu_footprint_mb("q8_0", 1) / 1024.0
    base = (
        f"Quantisation of the model file. Q4_K needs about {q4:.0f} GB of "
        f"device memory and Q8_0 about {q8:.0f} GB. Q8_0 is a little more "
        "accurate and a larger download."
    )
    if not is_apple_silicon():
        # Settings offers steps of 2 GB, up to 2 GB less than the card has.
        q4_limit, q8_limit = (2 * math.ceil(need_gb / 2) for need_gb in (q4, q8))
        return (
            f"{base} Set PixlStash's VRAM limit to at least {q4_limit} GB for "
            f"Q4_K. Q8_0 needs a limit of {q8_limit} GB, which only a card of "
            f"{q8_limit + 2} GB or more allows."
        )
    ram_gb = physical_memory_mb() / 1024.0
    machine = f"this {ram_gb:.0f} GB machine" if ram_gb > 0 else "this machine"
    return (
        base + "  WARNING: device memory is system RAM on "
        f"{machine}, shared with the OS and everything else running. Q4_K "
        "needs a 16 GB machine or better. Q8_0 starts on 16 GB too, but "
        "leaves little for anything else. Both run on the GPU through Metal."
    )


class JoyCaptionPlugin(TaggerPlugin):
    """TaggerPlugin for JoyCaption Beta One, run by llama.cpp.

    Supports both tag generation and natural-language description generation.
    The GGUF files come from the Hub cache; the ``llama-server`` build is
    downloaded into the built-in model folder on first use.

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
        "Danbooru tags. HEAVY: needs ~6 GB of device memory (Q4_K) plus "
        "~0.25 GB per picture captioned at once, and a ~5.8 GB download. On a "
        "shared-memory machine (Apple Silicon) that is taken from the same RAM "
        "the OS and everything else is using, so an 8 GB machine cannot run it "
        "and a 16 GB one will be tight."
    )
    author: str = "Gaute Lindkvist <lindkvis@gmail.com>"
    license: str = "GPL-3.0-only"
    models: list[dict[str, str]] = [
        {
            # A literal, not GGUF_REPO: the header is read without importing.
            "name": "concedo/llama-joycaption-beta-one-hf-llava-mmproj-gguf",
            # Not an SPDX id: the repo declares none. The weights are a GGUF
            # conversion of fancyfeast/llama-joycaption-beta-one-hf-llava, a
            # composite of Llama-3.1-8B-Instruct and a google/siglip2 vision
            # tower (Apache-2.0). The Llama terms are the restrictive half.
            "license": "Llama 3.1 Community License (inherited from the source model)",
        },
        {
            # The vision projector. A literal for the same reason.
            "name": "filvyb/llama-joycaption-beta-one-hf-llava-GGUF",
            # The repo's own tag is "llama3.1", and it ships that licence.
            "license": "Llama 3.1 Community License",
        },
    ]
    supports_tags: bool = True
    supports_descriptions: bool = True
    requires_download: bool = True
    # Never spilled: about a minute per picture on the CPU.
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
        the same device the existing instance, and any server it runs, is
        kept. A new service is only created when the device changes, and the
        old one's server is stopped.

        Args:
            device: Inference device string (``"cuda"``, ``"mps"`` or ``"cpu"``).
        """
        if self._service is not None and self._service._device == device:
            return
        if self._service is not None:
            self._service.unload()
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
        q4 = _gpu_footprint_mb("q4_k", 1) / 1024.0
        q8 = _gpu_footprint_mb("q8_0", 1) / 1024.0
        return [
            {
                "name": "precision",
                "label": "Precision",
                "type": "select",
                "default": DEFAULT_PRECISION,
                "description": _precision_help(),
                "options": [
                    {"value": "q4_k", "label": f"Q4_K (~{q4:.0f} GB)"},
                    {"value": "q8_0", "label": f"Q8_0 (~{q8:.0f} GB)"},
                ],
                "old_values": _LEGACY_PRECISIONS,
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
                "default": _default_tag_batch_size(),
                "min": 1,
                "max": 16,
                "step": 1,
                "description": "Number of pictures the GPU works on at once. Higher = faster but more VRAM. On the CPU, and where PixlStash's VRAM limit has no room for this many, it is 1.",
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
        """Return ``True`` if the GGUF files for the chosen precision are missing.

        The ``llama-server`` build is not counted: it is small next to the
        model and is installed when the plugin first loads.
        """
        precision = resolve_precision((parameters or {}).get("precision"))
        return _cached_gguf([_WEIGHTS[precision], _PROJECTOR]) is None

    def download(
        self,
        parameters: dict[str, Any] | None = None,
        progress_callback=None,
    ) -> None:
        """Download the GGUF files for the chosen precision and check them.

        Each file is checked against its pinned SHA-256. A file that does not
        match is deleted from the cache, blob and all.

        Args:
            parameters: Plugin parameters (uses ``precision``).
            progress_callback: Unused; the Hub client reports its own progress.
        """
        precision = resolve_precision((parameters or {}).get("precision"))
        files = [_WEIGHTS[precision], _PROJECTOR]
        names = ", ".join(f"{gguf.repo}/{gguf.filename}" for gguf in files)
        logger.info("[JoyCaption] Downloading %s …", names)
        _verified_gguf(files)
        logger.info("[JoyCaption] Download complete: %s", names)

    def init(self, parameters: dict[str, Any]) -> None:
        """Start the server with the requested precision.

        Args:
            parameters: Plugin parameters (uses ``precision`` and
                ``tag_batch_size``).
        """
        precision = resolve_precision(parameters.get("precision"))
        slots = _tag_batch_size(parameters)
        logger.info(
            "[JoyCaption] init() called - precision=%s, already_loaded=%s",
            precision,
            self.is_loaded(),
        )
        if is_apple_silicon():
            logger.warning(
                "[JoyCaption] Apple Silicon: this model needs ~%d MB, taken from "
                "system RAM rather than a card (this machine has %d MB).",
                footprint_mb(precision, slots),
                physical_memory_mb(),
            )
        self.service.ensure_ready(precision=precision, slots=slots)
        logger.info("[JoyCaption] init() complete - loaded=%s", self.is_loaded())

    def unload(self) -> None:
        """Stop the server."""
        if self._service is not None:
            self._service.unload()

    def is_loaded(self) -> bool:
        """Return ``True`` if the server is running with the model."""
        if self._service is None:
            return False
        return self._service.is_loaded()

    def list_downloaded_artifacts(self) -> list[dict[str, Any]]:
        """The GGUF repos in the Hub cache, as one entry, and the llama.cpp builds."""
        from huggingface_hub import (  # type: ignore[import]
            CacheNotFound,
            scan_cache_dir,
        )

        artifacts: list[dict[str, Any]] = []
        try:
            cached = [
                repo for repo in scan_cache_dir().repos if repo.repo_id in _HUB_REPOS
            ]
            if cached:
                artifacts.append(
                    {
                        # "name" is what the delete route matches on.
                        "name": "base",
                        "id": "base",
                        "label": "Model (GGUF)",
                        "size_bytes": sum(repo.size_on_disk for repo in cached),
                    }
                )
        except CacheNotFound as exc:
            # The usual case before the first download.
            logger.debug("No HuggingFace cache yet, so no JoyCaption: %s", exc)
        except Exception:
            logger.exception(
                "Could not read the HuggingFace cache; JoyCaption is shown as "
                "not downloaded"
            )
        folders = llama_server.installed_folders()
        if folders:
            artifacts.append(
                {
                    "name": "engine",
                    "id": "engine",
                    "label": "llama.cpp server",
                    "size_bytes": sum(llama_server.folder_size(f) for f in folders),
                }
            )
        return artifacts

    def delete_artifact(self, artifact_id: str) -> None:
        """Delete the GGUF files from the Hub cache, or the llama.cpp builds.

        Args:
            artifact_id: ``"base"`` or ``"engine"``.
        """
        if artifact_id not in ("base", "engine"):
            raise ValueError(f"Unknown JoyCaption artifact: {artifact_id!r}")
        # Neither can go while the server reads from it.
        self.unload()
        if artifact_id == "engine":
            llama_server.remove_installs()
            return
        try:
            from huggingface_hub import scan_cache_dir  # type: ignore[import]

            cache_info = scan_cache_dir()
            delete_strategy = cache_info.delete_revisions(
                *[
                    rev.commit_hash
                    for repo in cache_info.repos
                    if repo.repo_id in _HUB_REPOS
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
        cold start would bill nothing for the GBs that are about to be
        allocated, which is the OOM the budget exists to prevent (#967). Only a
        model already running on the CPU costs nothing.

        Args:
            image_count: Number of images. Unused: the cost is set by the
                server's slots, not by the batch.
            parameters: Plugin parameters (uses ``precision`` and
                ``tag_batch_size``).

        Returns:
            Estimated VRAM in MB.
        """
        if self._service is not None and self._service._model_device == "cpu":
            return 0
        precision = resolve_precision((parameters or {}).get("precision"))
        # The server sets aside every slot's cache when it starts, however many
        # pictures a batch then sends.
        return _gpu_footprint_mb(precision, _tag_batch_size(parameters))

    def loaded_vram_mb(self) -> int:
        """What the running server holds on the GPU; 0 once it has ended."""
        service = self._service
        if service is None or not service.is_loaded() or service._model_device == "cpu":
            return 0
        return _gpu_footprint_mb(service._precision, service._slots)

    def effective_batch_size(self, parameters: dict[str, Any] | None = None) -> int:
        """Return the ``tag_batch_size`` parameter, which sizes a tag task.

        Not the 1 that a low VRAM limit makes of it: the host takes a 1 for no
        answer, and then gives a task as many as 64 pictures.
        """
        return _asked_tag_batch_size(parameters)

    def tag_images(
        self,
        image_paths: list,
        parameters: dict[str, Any],
        preloaded=None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, list[TagResult]]:
        """Generate Danbooru-style tags for each image.

        Pictures go to the server in batches of ``tag_batch_size``, one request
        per server slot. LLM output has no per-tag confidence score; all
        ``TagResult`` entries carry ``confidence=None``.

        Args:
            image_paths: Absolute paths to image files.
            parameters: Plugin parameters.
            preloaded: Unused.
            stop_event: If set, processing stops after the current batch.

        Returns:
            ``{path: list[TagResult]}`` - empty list on per-image failure.

        Raises:
            LlamaServerError: The server stopped running, or ran out of GPU
                memory; the pass leaves the pictures to be tagged again.
        """
        tag_prompt = str(parameters.get("tag_prompt", _DEFAULT_TAG_PROMPT))
        tag_batch_size = _tag_batch_size(parameters)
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
                image = Image.open(path_str).convert("RGB")
                image = _squash(image)
            except Exception as exc:
                logger.warning(
                    "[JoyCaption] Failed to load image %s: %s", path_str, exc
                )
                results[path_str] = []
                continue
            batch_paths.append(path_str)
            batch_images.append(image)
            if len(batch_paths) >= tag_batch_size:
                _flush_batch()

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
            LlamaServerError: The server stopped running, or ran out of GPU
                memory. A None for every picture left would clear their
                captions for good; the task retries instead.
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
                image = Image.open(path_str).convert("RGB")
                image = _squash(image)
            except Exception as exc:
                logger.warning(
                    "[JoyCaption] Description failed for %s: %s", path_str, exc
                )
                results[path_str] = None
                continue
            caption = self.service.generate_caption(image, desc_prompt, parameters)
            # The text stays out of the log: a description can be private.
            logger.debug(
                "[JoyCaption] Described %s → %d characters",
                path_str,
                len(caption or ""),
            )
            results[path_str] = caption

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
