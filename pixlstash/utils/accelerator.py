"""One answer to "what is this machine's accelerator, and how do I use it".

Every device decision in PixlStash routes through this module. Before it, the
answer was spelled ``torch.cuda.is_available()`` in seventeen places, which made
"has a GPU" and "has CUDA" the same sentence - so an Apple Silicon machine, whose
GPU is real and roughly twenty times faster than its CPU at tagging, was told it
had no GPU at all.

The rule this module exists to enforce: **no code path may infer "CPU" from "not
CUDA"**. CUDA is one accelerator. MPS is another. A third will be a change to
:data:`_ACCELERATOR_PROBES` and nothing else.

The corollary matters more than the speed. Every safety net CUDA has - spill to
CPU on out-of-memory, allocator cache release, memory-aware batch sizing,
start-up verification - has to exist for any accelerator this module is willing
to name, because a fast tagger that silently drops a batch is worse than a slow
one that does not. So the OOM classifier (:func:`is_device_error`), the cache
flush (:func:`empty_accelerator_cache`) and the memory budget
(:func:`accelerator_total_memory_mb`) all live here next to the detection, and
are answered per accelerator rather than for CUDA alone.

PixlStash's models run on ONNX Runtime, so the host is asked about its GPUs
directly rather than through torch (:func:`read_host`): NVIDIA cards through
NVML, an AMD GPU through ROCm's device node and the kernel's ``sysfs``, Apple
Silicon through the platform. What ONNX Runtime can do with them is the
provider list's question (:func:`onnx_execution_providers`). A torch that a
third-party plugin loaded still gets its allocator flushed and its errors
classified; those functions read it from :mod:`sys.modules` and never import
it.
"""

import contextlib
import ctypes
import glob
import io
import os
import platform
import sys
from dataclasses import dataclass

from pixlstash.gpu_select import CUDA13_MIN_CAPABILITY
from pixlstash.pixl_logging import get_logger
from pixlstash.resources import cuda_checkpoint
from pixlstash.utils.model_utils import loaded_module

logger = get_logger(__name__)

#: The CPU. Not an accelerator; the answer when there is none.
CPU = "cpu"

#: A GPU ONNX Runtime reaches as a "CUDA-class" device: NVIDIA through CUDA,
#: AMD through ROCm or MIGraphX. One name, as torch's ROCm build used ``cuda``.
CUDA = "cuda"

#: Apple Silicon's Metal Performance Shaders backend.
MPS = "mps"

#: The least memory the models can work with. A card sold with 3 GB reports a
#: little less than 3072 MB.
MODELS_MIN_CARD_MB = 3000

#: The pip commands, in order, that put ONNX Runtime's NVIDIA build and the CUDA
#: libraries it links into a pip install. Every ONNX Runtime build owns the same
#: ``onnxruntime`` folder and PixlStash requires the CPU one, so an update writes
#: the CPU build over the GPU one. Both are removed first: with only the CPU one
#: gone, pip sees the GPU package as installed and leaves the folder empty. One
#: ONNX Runtime release, because another can need another CUDA generation. The
#: README lists the same commands.
CUDA_PIP_COMMANDS = (
    "pip uninstall -y onnxruntime onnxruntime-gpu",
    'pip install "onnxruntime-gpu~=1.32.0" "nvidia-cuda-runtime~=13.0" '
    '"nvidia-cuda-nvrtc~=13.0" "nvidia-curand~=10.0" "nvidia-cudnn-cu13~=9.0"',
)

#: The same for an AMD GPU. MIGraphX itself comes with the user's ROCm install.
MIGRAPHX_PIP_COMMANDS = (
    "pip uninstall -y onnxruntime onnxruntime-migraphx",
    "pip install onnxruntime-migraphx",
)


def pip_steps(commands: tuple[str, ...]) -> str:
    """The pip commands as they read in a message: `` `a`, then `b` ``."""
    return "`" + "`, then `".join(commands) + "`"


#: Accelerators in preference order, each with the attribute a loaded torch
#: names it by (for :func:`empty_accelerator_cache`). Adding a fourth backend
#: is an entry here, a field of :class:`Host`, and a provider answer in
#: :func:`onnx_execution_providers`.
_ACCELERATOR_PROBES: tuple[tuple[str, str], ...] = (
    (CUDA, "cuda"),
    (MPS, "mps"),
)

#: Device strings the config's ``default_device``, or the
#: ``PIXLSTASH_DEFAULT_DEVICE`` override, may name. Kept as one set so the
#: config validator and the environment override cannot drift apart - they did,
#: and for a while a value the validator accepted was rejected by the override.
VALID_DEVICE_SETTINGS = frozenset({CPU, CUDA, MPS, "metal", "gpu", "auto"})

#: Spellings that are not devices. ``metal`` is what the desktop shell calls
#: Apple Silicon acceleration in its own UI (``electron/src/config.ts``), so an
#: owner who reads that label and types it into the config gets what they meant.
_DEVICE_ALIASES = {"metal": MPS}

#: Settings that name no particular device and are resolved against the host.
#: ``""`` is here but deliberately **not** in :data:`VALID_DEVICE_SETTINGS`: a
#: blank value reaching :func:`resolve_device` at runtime is a caller passing
#: nothing, which the host answers, while a blank ``default_device`` in the
#: config file is a mistake the validator should name rather than silently
#: resolve. The two sets differ by exactly that one member, on purpose.
#: ``gpu`` is one of them **on purpose**: it predates CUDA being named
#: explicitly, and reading it as "cuda" is the same mistake this module exists
#: to remove - on a Mac, ``default_device=gpu`` means the GPU the Mac has.
#: ``gpu`` and ``auto`` differ only in what a host with no accelerator does, and
#: that is the start-up check's decision, not this function's.
_HOST_RESOLVED_SETTINGS = frozenset({"gpu", "auto", ""})

#: Words that make an error message a *device* one, per accelerator. Used by
#: :func:`is_device_error` and by ``vram_utils.is_vram_oom``: the bare phrase
#: "out of memory" is ambiguous (``sqlite3.OperationalError`` says it too), so a
#: device word has to appear with it. MPS is here because its allocator says
#: "MPS backend out of memory" and matches none of CUDA's vocabulary - which is
#: exactly how a measured MPS OOM reached the logs with no fallback behind it.
DEVICE_ERROR_WORDS: dict[str, tuple[str, ...]] = {
    CUDA: ("cuda", "cudnn", "cublas", "hip", "vram", "gpu"),
    MPS: ("mps", "metal"),
}

#: Every device word, for callers classifying an error without knowing which
#: accelerator produced it.
ALL_DEVICE_ERROR_WORDS: tuple[str, ...] = tuple(
    sorted({word for words in DEVICE_ERROR_WORDS.values() for word in words})
)


@dataclass(frozen=True)
class Gpu:
    """One GPU this process can use, as its driver describes it.

    Attributes:
        name: The card's name.
        total_mb: Its memory in MiB; ``0`` when the driver does not say.
        free_mb: What is free on it now, in MiB.
        uuid: NVML's UUID for an NVIDIA card; empty otherwise.
        compute_capability: ``(major, minor)`` for an NVIDIA card.
    """

    name: str
    total_mb: int = 0
    free_mb: int = 0
    uuid: str = ""
    compute_capability: tuple[int, int] | None = None


@dataclass(frozen=True)
class Host:
    """What this machine offers to accelerate on.

    :func:`read_host` fills it from the real machine. Every question in this
    module that depends on the hardware takes one, so a test can describe a
    CUDA, ROCm or Apple Silicon host on a CPU-only runner.

    Attributes:
        nvidia: The NVIDIA cards this process may use, in CUDA's order.
        rocm: Whether ROCm can drive an AMD GPU here: its device node exists
            and a card has :data:`AMD_MIN_VRAM_MB` of its own, or no card's
            memory could be read.
        amd: Those AMD cards, with their memory, where ``sysfs`` says.
        apple_silicon: Whether this is an Apple Silicon Mac.
    """

    nvidia: tuple[Gpu, ...] = ()
    rocm: bool = False
    amd: tuple[Gpu, ...] = ()
    apple_silicon: bool = False


def read_host() -> Host:
    """Describe this machine's GPUs, without loading any ML library.

    Returns:
        A :class:`Host`. NVML's readings are the ledger's, so they are at most
        a second old and never taken while the CUDA context is suspended.
    """
    kfd = is_amd_gpu_host()
    amd = _amd_gpus() if kfd else []
    usable = tuple(gpu for gpu in amd if gpu.total_mb >= AMD_MIN_VRAM_MB)
    for gpu in amd:
        if gpu.total_mb < AMD_MIN_VRAM_MB:
            logger.debug(
                "%s has %s MB of its own memory, under %s MB: an integrated "
                "GPU, not run on",
                gpu.name,
                gpu.total_mb,
                AMD_MIN_VRAM_MB,
            )
    return Host(
        nvidia=tuple(_nvidia_gpus()),
        # Where sysfs lists no AMD card at all, ROCm's device node is trusted.
        rocm=kfd and (bool(usable) or not amd),
        amd=usable,
        apple_silicon=is_apple_silicon(),
    )


def available_accelerator(host: Host | None = None) -> str | None:
    """Return this host's accelerator, or ``None`` when it has none.

    Args:
        host: The machine to answer for; :func:`read_host` when not given.

    Returns:
        :data:`CUDA` for a visible NVIDIA card or a ROCm GPU, :data:`MPS` on
        Apple Silicon, or ``None``.
    """
    host = host if host is not None else read_host()
    if host.nvidia or host.rocm:
        return CUDA
    if host.apple_silicon:
        return MPS
    return None


def device_memory(device=None, host: Host | None = None) -> Gpu | None:
    """The GPU *device* runs on, with its memory now, or ``None``.

    Args:
        device: The accelerator; the host's own when not given.
        host: The machine to answer for; :func:`read_host` when not given.

    Returns:
        PixlStash's NVIDIA card (the first visible one), else the largest AMD
        card. On Apple Silicon a :class:`Gpu` whose total and free are Metal's
        working set: unified memory has no free figure that would still be
        true when a batch is sized. ``None`` when the device is the CPU or its
        memory cannot be read.
    """
    host = host if host is not None else read_host()
    name = normalise_device(device) if device is not None else None
    if name is None:
        name = available_accelerator(host) or CPU
    if name == CUDA:
        if host.nvidia:
            return host.nvidia[0]
        if host.amd:
            return max(host.amd, key=lambda gpu: gpu.total_mb)
        return None
    if name == MPS and host.apple_silicon:
        working_set = int(physical_memory_mb() * _APPLE_UNIFIED_WORKING_SET_SHARE)
        if working_set <= 0:
            return None
        return Gpu(name="Apple GPU", total_mb=working_set, free_mb=working_set)
    return None


def _nvidia_gpus() -> list[Gpu]:
    """The NVIDIA cards ``CUDA_VISIBLE_DEVICES`` leaves this process, via NVML."""
    # Local import: the ledger imports this module.
    from pixlstash.resources.ledger import ledger  # noqa: PLC0415

    readings = [r for r in ledger().devices() if r.measurable]
    visible = os.environ.get("CUDA_VISIBLE_DEVICES")
    if visible is not None:
        readings = _visible(readings, visible)
    return [
        Gpu(
            name=r.name,
            total_mb=r.total_mb,
            free_mb=r.free_mb,
            uuid=r.uuid,
            compute_capability=r.compute_capability,
        )
        for r in readings
    ]


def _visible(readings: list, visible: str) -> list:
    """*readings* in the order ``CUDA_VISIBLE_DEVICES`` names them.

    CUDA reads the list up to the first entry it cannot match, so this does
    too: ``""`` and ``-1`` hide every card, and so does a card named twice or
    a UUID prefix that fits more than one card. An index is NVML's order,
    which :func:`pixlstash.gpu_select.apply` makes CUDA's too, unless the owner
    set another ``CUDA_DEVICE_ORDER``. A MIG slice is not matched to its card:
    NVML lists whole cards here, and the slice's memory is not theirs.
    """
    chosen = []
    for entry in (part.strip() for part in visible.split(",")):
        if entry.startswith("MIG-"):
            logger.warning(
                "CUDA_VISIBLE_DEVICES names a MIG slice (%s), which PixlStash "
                "cannot measure, so the models run on the CPU. Name the whole "
                "GPU by index or UUID to use it.",
                entry,
            )
            break
        if entry.isdecimal() and int(entry) < len(readings):
            matches = [readings[int(entry)]]
        else:
            matches = [r for r in readings if entry and r.uuid.startswith(entry)]
        if len(matches) != 1 or matches[0] in chosen:
            break
        chosen.append(matches[0])
    return chosen


#: Where the ``amdgpu`` driver publishes each card. ``vendor`` is ``0x1002``.
_DRM_CARDS = "/sys/class/drm/card[0-9]*/device"
_AMD_VENDOR = "0x1002"

#: The least memory of its own an AMD GPU needs to be run on. Every card ROCm
#: supports has 8 GB or more; an integrated GPU's carve-out is 512 MB to 2 GB
#: by default, and batches sized on it would be tiny.
AMD_MIN_VRAM_MB = 4096


def _amd_gpus() -> list[Gpu]:
    """The AMD cards ``amdgpu`` lists in ``sysfs``, with their VRAM."""
    gpus = []
    for path in sorted(glob.glob(_DRM_CARDS)):
        try:
            with open(os.path.join(path, "vendor"), encoding="ascii") as fh:
                if fh.read().strip() != _AMD_VENDOR:
                    continue
            total = _read_int(os.path.join(path, "mem_info_vram_total"))
            used = _read_int(os.path.join(path, "mem_info_vram_used"))
        except (OSError, ValueError) as exc:
            logger.debug("Could not read the AMD card at %s: %s", path, exc)
            continue
        total_mb = total // (1024**2)
        gpus.append(
            Gpu(
                name=f"AMD GPU ({os.path.basename(os.path.dirname(path))})",
                total_mb=total_mb,
                free_mb=max(0, total_mb - used // (1024**2)),
            )
        )
    return gpus


def _read_int(path: str) -> int:
    with open(path, encoding="ascii") as fh:
        return int(fh.read().strip())


def _probe(torch, attribute: str) -> bool:
    """Return whether a loaded torch can use the backend named *attribute*.

    Only for :func:`empty_accelerator_cache`, which flushes the allocator of a
    torch some plugin loaded. Either spelling can raise on a broken install,
    which is logged and read as "not available".

    Args:
        torch: The loaded torch module.
        attribute: Backend name, e.g. ``"cuda"`` or ``"mps"``.

    Returns:
        ``True`` when torch says this host can use that backend.
    """
    try:
        backend = getattr(getattr(torch, "backends", None), attribute, None)
        if backend is not None and hasattr(backend, "is_available"):
            return bool(backend.is_available())
        module = getattr(torch, attribute, None)
        if module is not None and hasattr(module, "is_available"):
            return bool(module.is_available())
    except Exception as exc:
        logger.warning(
            "Probing torch for the %s backend failed (%s: %s); reading it as "
            "unavailable and continuing with the remaining accelerators.",
            attribute,
            type(exc).__name__,
            exc,
        )
    return False


def normalise_device(device) -> str:
    """Reduce any device spelling to a bare backend name.

    Accepts what the codebase actually passes around: a string (``"cuda"``,
    ``"cuda:0"``), a ``torch.device``, or ``None``.

    Args:
        device: Device string, ``torch.device``, or ``None``.

    Returns:
        ``"cuda"``, ``"mps"``, ``"cpu"``, or the lower-cased name given.
    """
    if device is None:
        return CPU
    device_type = getattr(device, "type", None)
    text = str(device_type if device_type is not None else device).strip().lower()
    name = text.split(":", 1)[0]
    return _DEVICE_ALIASES.get(name, name) or CPU


def resolve_device(
    requested=None, force_cpu: bool = False, host: Host | None = None
) -> str:
    """Return the device inference should run on.

    This is the single place the question is answered. ``--force-cpu`` wins over
    everything, unconditionally and on every accelerator, because CI depends on
    it: the gate's runners have no GPU and a flag that only suppressed CUDA
    would quietly start using Metal on a developer's Mac.

    Args:
        requested: What the caller or the config asked for. ``None``, ``""``,
            ``"auto"`` and ``"gpu"`` all mean "whatever this host has"; a named
            backend is returned as given, so a caller that asks for a device it
            does not have still gets its own error rather than a silent
            downgrade.
        force_cpu: When ``True``, the answer is :data:`CPU`.
        host: The machine to answer for; :func:`read_host` when not given.

    Returns:
        ``"cuda"``, ``"mps"`` or ``"cpu"``.
    """
    if force_cpu:
        return CPU
    # Blank means "unspecified", which is a question for the host - not a
    # request for the CPU. It cannot go through `normalise_device`, whose
    # trailing `or CPU` answers `None` and would silently turn an empty config
    # value into an explicit CPU choice. That is the exact silent downgrade this
    # module exists to stop, and it left the `""` member of
    # `_HOST_RESOLVED_SETTINGS` unreachable.
    if requested is None or (isinstance(requested, str) and not requested.strip()):
        name = ""
    else:
        name = normalise_device(requested)
    if name in _HOST_RESOLVED_SETTINGS:
        return available_accelerator(host) or CPU
    return name


def is_accelerated(device) -> bool:
    """Return whether *device* is an accelerator rather than the CPU.

    The predicate the codebase used to spell ``device == "cuda"``, which is the
    exact expression that made every non-CUDA GPU invisible.

    Args:
        device: Device string or ``torch.device``.

    Returns:
        ``True`` for a known accelerator.
    """
    return normalise_device(device) in {name for name, _ in _ACCELERATOR_PROBES}


def empty_accelerator_cache(device=None) -> bool:
    """Flush the accelerator allocator's cache back to the driver.

    ``torch`` is looked up in :data:`sys.modules` rather than imported: a
    process that never imported it cannot have allocated device memory, so
    there is nothing to flush, and importing torch here purely to discover that
    would cost seconds on paths (teardown, the idle sweep, most of the test
    suite) whose caller usually never touched a model.

    Args:
        device: Flush only this accelerator's cache. ``None`` flushes whichever
            accelerator this host has, which is what every teardown path wants.

    Returns:
        ``True`` if a cache was flushed; ``False`` when torch is not loaded or
        the host has no accelerator (callers use this to skip their own cache
        bookkeeping).
    """
    torch = loaded_module("torch")
    if torch is None or cuda_checkpoint.suspended():
        # Suspended for a training run (#2557), the flush would block the
        # caller until the run ends; nothing of ours is on the card anyway.
        return False
    name = normalise_device(device) if device is not None else None
    flushed = False
    for accelerator, attribute in _ACCELERATOR_PROBES:
        if name is not None and name != accelerator:
            continue
        if not _probe(torch, attribute):
            continue
        module = getattr(torch, attribute, None)
        empty_cache = getattr(module, "empty_cache", None)
        if empty_cache is None:
            continue
        try:
            empty_cache()
            flushed = True
        except Exception as exc:
            # Best effort by definition - the caller is already recovering from
            # something. Logged with the backend name so a driver that refuses
            # to release memory is diagnosable rather than invisible.
            logger.warning(
                "Releasing the %s allocator cache failed (%s: %s); continuing "
                "without it, so the next allocation may still find the device "
                "full.",
                accelerator,
                type(exc).__name__,
                exc,
            )
    return flushed


#: Share of physical RAM that Metal publishes as its recommended working set:
#: ``torch.mps.recommended_max_memory()`` measured 5461 MiB on an 8 GiB machine,
#: which is this ratio.
_APPLE_UNIFIED_WORKING_SET_SHARE = 2.0 / 3.0


def is_apple_silicon() -> bool:
    """Return whether this is an Apple Silicon Mac.

    Every Apple Silicon Mac has a Metal GPU, so this is also how
    :func:`read_host` finds one. Ask :func:`available_accelerator` whether to
    accelerate, though: it takes a :class:`Host`, so the same code path can be
    tested for a CUDA box, a CPU-only runner and a Mac.

    Returns:
        ``True`` on arm64 macOS.
    """
    return platform.system() == "Darwin" and platform.machine() == "arm64"


#: ROCm's compute device node. The ``amdgpu`` kernel driver creates it on any
#: Linux host with an AMD GPU that ROCm can drive; nothing else does.
_ROCM_COMPUTE_NODE = "/dev/kfd"


def is_amd_gpu_host() -> bool:
    """Return whether this is a Linux host with an AMD GPU that ROCm can drive.

    Asked of the driver, so it answers in a process that never loads an ML
    library. :func:`read_host` reads it, and it names the right ONNX Runtime
    build when a GPU session fell back to the CPU: an AMD box must not be told
    to install the NVIDIA one.

    Returns:
        ``True`` when ROCm's compute device node exists.
    """
    return platform.system() == "Linux" and os.path.exists(_ROCM_COMPUTE_NODE)


def physical_memory_mb() -> int:
    """Return this machine's installed RAM in MiB, or ``0`` when unreadable.

    ``sysconf`` rather than ``psutil``, even though psutil is a dependency: this
    module is imported by ``server.py``, ``startup_checks.py`` and
    ``config_service.py``, and two POSIX constants answer the question without
    putting another package on that path. The two agree on macOS anyway - both
    end up reading ``hw.memsize``.

    This is **physical RAM**, deliberately distinct from
    :func:`accelerator_total_memory_mb`. On unified memory the two are related
    but not interchangeable: the accelerator figure is what Metal will *hand
    out*, this is what the machine *has*, and the default memory budget is
    argued from the second because the OS and everything else the owner is
    running spend out of it too.

    Returns:
        Installed RAM in MiB, or ``0`` where the platform will not say
        (``os.sysconf`` does not exist on Windows) - callers read ``0`` as
        "unknown", never as "no memory".
    """
    try:
        return (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) // (1024**2)
    except (AttributeError, ValueError, OSError) as exc:
        logger.warning(
            "Could not read physical memory (%s: %s); callers that size a "
            "default against RAM will fall back rather than guess.",
            type(exc).__name__,
            exc,
        )
        return 0


def accelerator_total_memory_mb(device=None, host: Host | None = None) -> int:
    """Return the device memory a batch may be sized against, in MiB.

    The two accelerators mean different things by "total", and conflating them
    is how a hardcoded batch size ends up wrong in both directions:

    * CUDA reports installed VRAM, which is the card's and nobody else's: the
      visible NVIDIA cards' sum, else the largest AMD card.
    * MPS reports Metal's recommended working set, two thirds of physical RAM
      (torch's ``recommended_max_memory()`` measured 5461 MiB on an 8 GiB
      machine), because on Apple Silicon the GPU reads the same RAM as
      everything else. It is a recommendation about a shared pool, not a
      private allocation.

    Args:
        device: Accelerator to measure. ``None`` measures whichever this host
            has.
        host: The machine to answer for; :func:`read_host` when not given.

    Returns:
        MiB available to the accelerator, or ``0`` when unknown - callers read
        ``0`` as "no budget", never as "no memory".
    """
    name = normalise_device(device) if device is not None else None
    if name is not None and not is_accelerated(name):
        return 0
    host = host if host is not None else read_host()
    if name is None:
        name = available_accelerator(host)
    if name == CUDA and host.nvidia:
        return sum(gpu.total_mb for gpu in host.nvidia)
    gpu = device_memory(name, host) if name is not None else None
    return gpu.total_mb if gpu is not None else 0


def device_display_name(device) -> str:
    """Return what to call *device* in a log line or a start-up note.

    Args:
        device: Device string or ``torch.device``.

    Returns:
        ``"CUDA"``, ``"Metal (MPS)"`` or ``"CPU"``.
    """
    name = normalise_device(device)
    if name == CUDA:
        return "CUDA"
    if name == MPS:
        return "Metal (MPS)"
    return "CPU"


def is_device_error(error: BaseException, device=None) -> bool:
    """Return whether *error* came from the accelerator rather than the model.

    The check the CUDA paths spelled inline as ``"CUDA error" in str(exc)``,
    which on MPS matches nothing: its failures say "MPS backend", so an inline
    CUDA-worded check reads a genuine device failure as a model bug and gives
    up instead of retrying on the CPU.

    Args:
        error: The exception to classify.
        device: Restrict the vocabulary to one accelerator's words. ``None``
            accepts any accelerator's, which is what a caller that has already
            fallen back to the CPU wants.

    Returns:
        ``True`` when the accelerator is the plausible cause, which callers
        treat as "retry this on the CPU".
    """
    name = normalise_device(device) if device is not None else None
    if name is not None and not is_accelerated(name):
        return False
    words = DEVICE_ERROR_WORDS.get(name, ALL_DEVICE_ERROR_WORDS)
    torch = loaded_module("torch")
    if torch is not None:
        # PyTorch's typed OOM deliberately does not promise a backend name in
        # its message, so type identity is checked first and separately.
        oom_type = getattr(torch, "OutOfMemoryError", None)
        if isinstance(oom_type, type) and isinstance(error, oom_type):
            return True
        cuda_error = getattr(getattr(torch, "cuda", None), "CudaError", None)
        if (
            name in (None, CUDA)
            and isinstance(cuda_error, type)
            and isinstance(error, cuda_error)
        ):
            return True
    message = str(error).lower()
    if "not compatible" in message:
        # A dtype the backend will not run: not an OOM, same remedy.
        return True
    return any(word in message for word in words)


#: transformers loads model weights on a thread pool unless this is true. The
#: name is transformers' own and it is read on every load, not once at import.
HF_ASYNC_LOAD_ENV = "HF_DEACTIVATE_ASYNC_LOAD"


def configure_metal_model_loading(host: Host | None = None) -> bool:
    """Make transformers load model weights on one thread wherever Metal exists.

    PixlStash's own models no longer load through transformers, but a
    third-party plugin's may. transformers copies and casts weights on a pool
    of ``min(4, cpu_count)`` threads unless :data:`HF_ASYNC_LOAD_ENV` is true.
    Torch's Metal backend fills its kernel-name set without a lock, and every
    dtype cast routes through that lookup, so concurrent casts corrupt it and
    the process dies or hangs instead of raising.

    Set on every Apple Silicon Mac, not only when Metal is the inference
    device: accelerate's ``device_map="auto"`` places weights on Metal whenever
    the host offers it, whatever PixlStash chose for itself. transformers
    reads the variable on every load, so setting it before the first one is
    enough.

    A value already in the environment is the owner's and is kept, with a
    warning when transformers would read it as false.

    Args:
        host: The machine to answer for; :func:`read_host` when not given.

    Returns:
        ``True`` when this call set the variable.
    """
    host = host if host is not None else read_host()
    if not host.apple_silicon:
        return False

    existing = os.environ.get(HF_ASYNC_LOAD_ENV)
    if existing is not None:
        if existing.lower() in ("true", "1", "y", "yes", "on"):
            logger.debug(
                "Apple Metal present; keeping %s=%s from the environment.",
                HF_ASYNC_LOAD_ENV,
                existing,
            )
        else:
            logger.warning(
                "Apple Metal present, but %s=%r from the environment leaves "
                "transformers loading model weights on several threads, which "
                "can crash or hang on Metal. "
                "The value is kept; unset it or set it to 1.",
                HF_ASYNC_LOAD_ENV,
                existing,
            )
        return False

    os.environ[HF_ASYNC_LOAD_ENV] = "1"
    logger.info(
        "Apple Metal present: transformers will load model weights on one "
        "thread (%s=1).",
        HF_ASYNC_LOAD_ENV,
    )
    return True


def coreml_cache_dir() -> str:
    """Return the directory CoreML compiles its cached models into.

    Without a cache directory ONNX Runtime recompiles the model on every
    session it builds and leaves the compiled bundle in a per-process temporary
    directory. Caching turns a 3.77 s cold session into a 1.64 s warm one, and
    the saving persists across processes - which matters more than "once per
    boot" suggests, because ``model_lifecycle`` idle-unloads the WD14 session
    and something has to rebuild it every time tagging resumes.

    It is **not free**: WD14's compiled form measured **754 MB** against a
    377 MB ``model.onnx``, roughly twice the source model, written as two
    partitioned subgraphs. That is the reason this is the platformdirs *cache*
    directory rather than the data directory - a user can delete it and lose
    nothing but the next start-up's 2 s, and a disk-space sweep knows to look
    there. Anything that wants caching has to be worth ~2x its own size.

    Returns:
        Absolute path; the caller creates it.
    """
    from platformdirs import user_cache_dir  # noqa: PLC0415 - see module docstring

    return os.path.join(user_cache_dir("pixlstash"), "coreml-cache")


def onnx_card_problem(
    host: Host | None = None, available: list[str] | None = None
) -> str | None:
    """Why ONNX Runtime cannot run on PixlStash's NVIDIA card, or ``None``.

    On a card older than :data:`CUDA13_MIN_CAPABILITY` a CUDA 13 build creates
    its sessions, because drivers 580 to 582 run CUDA 13 there, and then fails
    every run. An installed CUDA 12 build still has code for these cards, but
    needs cuDNN 9.10 or older with it: 9.11 dropped them. A card whose compute
    capability cannot be read is taken to work.

    A card smaller than :data:`MODELS_MIN_CARD_MB` cannot hold the search model
    beside anything else, whatever the build.

    Args:
        host: The host probed already, if any.
        available: ONNX Runtime's providers, if read already. The card does not
            matter when :func:`onnx_execution_providers` picks one that is not
            NVIDIA's.
    """
    gpu = device_memory(CUDA, host)
    if gpu is None or not gpu.uuid:  # An AMD card.
        return None
    have = gpu.compute_capability
    too_small = 0 < gpu.total_mb < MODELS_MIN_CARD_MB
    if not too_small and (have is None or have >= CUDA13_MIN_CAPABILITY):
        return None
    import onnxruntime as ort

    if available is None:
        available = ort.get_available_providers()
    if "OpenVINOExecutionProvider" in available or (
        "CUDAExecutionProvider" not in available
        and {"ROCMExecutionProvider", "MIGraphXExecutionProvider"} & set(available)
    ):
        return None
    if too_small:
        return (
            f"{gpu.name} has {gpu.total_mb / 1024:.1f} GB of memory, and the models "
            f"need {MODELS_MIN_CARD_MB // 1000} GB"
        )
    # The CUDA version the installed build is for; empty in one without CUDA.
    cuda = getattr(ort, "cuda_version", "")
    if cuda and int(cuda.partition(".")[0]) < 13:
        return None
    return (
        "{} is too old for ONNX Runtime with CUDA 13: it has compute capability "
        "{}.{}, and {}.{} is needed"
    ).format(gpu.name, *have, *CUDA13_MIN_CAPABILITY)


def _load_onnx_cuda_libraries() -> None:
    """Load the CUDA libraries ONNX Runtime links to, before its first session.

    ONNX Runtime does not search the ``nvidia-*`` wheels by itself. Torch loads
    most of these libraries, but not ``libcurand`` on Linux, and one missing
    library puts the whole session on the CPU. A library that is already loaded
    costs nothing to ask for again.
    """
    ort = loaded_module("onnxruntime")
    # Whoever asked for providers has imported it, except a test's made-up host.
    if ort is None:
        return
    preload = getattr(ort, "preload_dlls", None)
    if preload is None:
        # Added in ONNX Runtime 1.21. An older GPU pack still runs as before.
        logger.warning(
            "ONNX Runtime %s has no preload_dlls; not preloading the CUDA "
            "libraries. Reinstall the GPU pack if CUDA sessions fall back "
            "to the CPU.",
            getattr(ort, "__version__", "unknown"),
        )
        return
    try:
        preload(directory="")  # see load_cuda_libraries
    except Exception as exc:  # noqa: BLE001 - a failed preload must not stop the session
        logger.warning(
            "Could not preload the CUDA libraries for ONNX Runtime %s; the "
            "session may fall back to the CPU: %s: %s",
            getattr(ort, "__version__", "unknown"),
            type(exc).__name__,
            exc,
        )


def onnx_execution_providers(
    device,
    available_providers,
    cuda_options: dict | None = None,
    coreml_cache: str | None = None,
) -> list:
    """Return the ONNX Runtime provider list for *device*.

    Takes the available-provider list rather than calling
    ``ort.get_available_providers()`` itself, so the ladder can be tested on a
    machine that has none of these providers - which is the only way a CUDA
    branch gets exercised on a Mac, or a CoreML branch on a Linux runner.

    The CoreML options are not defaults and are not negotiable:

    * ``ModelFormat: MLProgram``. The provider's own default is
      ``NeuralNetwork``, which fails outright on ``wd-convnext-tagger-v3``
      ("error code: -1") rather than falling back.
    * ``MLComputeUnits: CPUAndGPU``. Measured against ``ALL`` at 182 vs 183
      ms/image - identical throughput - for under half the compile cost.
      ``ALL`` adds the Neural Engine and buys nothing here.

    Args:
        device: Device string or ``torch.device``. ``"cpu"`` pins the CPU
            provider, which is how ``--force-cpu`` reaches ONNX Runtime.
        available_providers: What this build advertises, from
            ``ort.get_available_providers()``.
        cuda_options: Provider options for ``CUDAExecutionProvider``, from
            ``VramBudget.ort_cuda_provider_options``. Ignored off CUDA.
        coreml_cache: Directory for CoreML's compiled-model cache.

    Returns:
        A ``providers`` list of names and ``(name, options)`` tuples.
    """
    name = normalise_device(device)
    if not is_accelerated(name):
        return ["CPUExecutionProvider"]
    available = set(available_providers or ())
    if name == MPS:
        if "CoreMLExecutionProvider" in available:
            options: dict[str, object] = {
                "ModelFormat": "MLProgram",
                "MLComputeUnits": "CPUAndGPU",
            }
            if coreml_cache:
                options["ModelCacheDirectory"] = coreml_cache
            return [("CoreMLExecutionProvider", options), "CPUExecutionProvider"]
        return ["CPUExecutionProvider"]
    # Every accelerated branch ends in CPUExecutionProvider. ONNX Runtime
    # appends it implicitly anyway, so this changes no behaviour - it makes the
    # fallback visible at the call site instead of leaving a reader of the CUDA
    # branch to wonder what happens to an op the provider cannot run. The CUDA
    # and ROCm branches were the ones written without it.
    #
    # OpenVINO first on a CUDA-named device is long-standing behaviour: an Intel
    # build that advertises it has no CUDA provider to prefer over it.
    if "OpenVINOExecutionProvider" in available:
        return [
            ("OpenVINOExecutionProvider", {"device_type": "GPU", "precision": "FP32"}),
            "CPUExecutionProvider",
        ]
    if "CUDAExecutionProvider" in available:
        if problem := onnx_card_problem():
            logger.warning("%s. The model runs on the CPU.", problem)
            return ["CPUExecutionProvider"]
        _load_onnx_cuda_libraries()
        return [
            ("CUDAExecutionProvider", dict(cuda_options or {})),
            "CPUExecutionProvider",
        ]
    if "ROCMExecutionProvider" in available:
        return [("ROCMExecutionProvider", {}), "CPUExecutionProvider"]
    # AMD's only build from ONNX Runtime 1.23 on, when the ROCm provider was
    # removed (`onnxruntime-migraphx`). After ROCm because MIGraphX compiles the
    # graph per input shape, so a changing batch size costs a recompile.
    if "MIGraphXExecutionProvider" in available:
        return [("MIGraphXExecutionProvider", {}), "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


#: ONNX Runtime optimizers to switch off for a session with CoreML; see
#: :func:`coreml_session_arguments`.
COREML_DISABLED_OPTIMIZERS = ("MatMulAddFusion",)


def coreml_session_arguments(providers: list) -> dict:
    """Extra ``InferenceSession`` arguments for *providers*.

    With a known batch size, or a two-dimensional input, ONNX Runtime merges
    each MatMul and its bias Add into a Gemm. Its CoreML converter then turns
    each Gemm's weight around and writes the copy into the Core ML program as
    text. For the tagger that was 1.2 GB of text, which Core ML parsed for
    35-40 s on every start. A plain MatMul keeps its weight in the binary
    weight file, and Core ML merges the two itself.

    Args:
        providers: A list from :func:`onnx_execution_providers`.

    Returns:
        ``disabled_optimizers`` when CoreML is in *providers*, else nothing.
    """
    names = {p[0] if isinstance(p, tuple) else p for p in providers}
    if "CoreMLExecutionProvider" in names:
        return {"disabled_optimizers": list(COREML_DISABLED_OPTIMIZERS)}
    return {}


class ShapeCompileError(RuntimeError):
    """A provider that compiles per input shape could not build one shape.

    Raised by ``graphs.builder.FixedShapeSessions``. CoreML refuses some
    graphs it is given, such as the tagger with its sizes left open ("error
    code: -14"). A model that gets this moves to the CPU rather than stop.
    """


#: Providers that compile the graph for each input shape: Apple's CoreML and
#: AMD's MIGraphX. A graph whose input shape changes from call to call would
#: recompile on every call under them.
SHAPE_COMPILING_PROVIDERS = frozenset(
    {"CoreMLExecutionProvider", "MIGraphXExecutionProvider"}
)


def without_shape_compiling(providers: list) -> list:
    """*providers* without :data:`SHAPE_COMPILING_PROVIDERS`.

    For a session whose input shape changes from call to call, such as a
    decoder's growing sequence or a picture parsed at its own aspect ratio.

    Args:
        providers: A list from :func:`onnx_execution_providers`.

    Returns:
        The same list without those providers; the CPU when none is left.
    """
    kept = [
        provider
        for provider in providers
        if (provider if isinstance(provider, str) else provider[0])
        not in SHAPE_COMPILING_PROVIDERS
    ]
    return kept or ["CPUExecutionProvider"]


def runs_on_cpu(providers: list) -> bool:
    """Whether ONNX Runtime will run a session over *providers* on the CPU.

    That is when the CPU comes first: an accelerated list ends in it only as
    the fallback for ops the accelerator lacks. A caller then picks
    ``SessionOptions`` for the CPU's memory rather than a device's.

    Args:
        providers: A list from :func:`onnx_execution_providers`.
    """
    if not providers:
        return True
    first = providers[0]
    return (first if isinstance(first, str) else first[0]) == "CPUExecutionProvider"


def onnx_run_failures() -> tuple[type[BaseException], ...]:
    """The exceptions ONNX Runtime raises when a run fails on a device."""
    # Local import: see backend_architecture §3, "ML import discipline".
    from onnxruntime.capi.onnxruntime_pybind11_state import (
        EPFail,
        Fail,
        RuntimeException,
    )

    return (EPFail, Fail, RuntimeException)


def on_cuda(session) -> bool:
    """Whether ONNX Runtime gave *session* the CUDA provider."""
    return session.get_providers()[0] == "CUDAExecutionProvider"


def exact_arena_growth(providers: list) -> list:
    """*providers* with a CUDA arena that grows by what a run asks for.

    The default doubles each time, which can take far more than the run uses.
    Use it with :func:`shrink_after_run`: kept from one run to the next, exact
    blocks do not fit another batch size and the arena only grows. Not for a
    session whose input is a little larger at every run, such as a decoder
    with its cache.
    """
    return [
        (p[0], {**p[1], "arena_extend_strategy": "kSameAsRequested"})
        if isinstance(p, tuple) and p[0] == "CUDAExecutionProvider"
        else p
        for p in providers
    ]


def shrink_after_run(ort, session):
    """``RunOptions`` that hand a session's workspace back after each run.

    ONNX Runtime keeps the most memory a session ever used, and the sessions
    do not share it. The VRAM gate then finds less free memory than the next
    batch needs, though the model holds what it asks for, and on a small card
    unloads a model or moves the batch to the CPU.

    ONNX Runtime can answer a failed run by moving the session to the CPU,
    with no more than a printed line. The CPU refuses these options, so that
    is switched off here: the caller gets the error, and moves to the CPU itself.

    Args:
        ort: The ``onnxruntime`` module, which the caller imports.
        session: The session the options are for.

    Returns:
        The options, or ``None`` off CUDA, where ONNX Runtime refuses them.
    """
    if not on_cuda(session):
        return None
    session.disable_fallback()
    options = ort.RunOptions()
    options.add_run_config_entry("memory.enable_memory_arena_shrinkage", "gpu:0")
    return options


#: torch's own default MPS high-water mark, as a multiple of Metal's
#: recommended working set. It is deliberately *above* the recommendation, and
#: on an 8 GiB machine 1.7x lands above physical RAM.
MPS_DEFAULT_MEMORY_FRACTION = 1.7


def load_cuda_libraries(ort) -> str | None:
    """Load the CUDA libraries ONNX Runtime's CUDA provider links against.

    Without torch nothing else puts them in the process. ``preload_dlls``
    (onnxruntime 1.21 and later) loads them from the ``nvidia`` wheels beside
    the onnxruntime package, which the README's pip command and the desktop's
    GPU download install, and otherwise from the system's library path, which
    is where the GPU Docker image has them. It prints what it could not load,
    so its output is sent to the log. ``directory=""`` names those wheels: the
    default on Windows is the ``torch/lib`` of an installed PyTorch for the
    same CUDA, which has no cuBLAS or cuDNN from PyTorch 2.16 on.

    Then the provider library itself is opened, which fails naming any library
    still missing. Opening it starts no CUDA context, so this costs no GPU
    memory. Call once, before the first CUDA session.

    Args:
        ort: The ``onnxruntime`` module.

    Returns:
        ``None`` when the CUDA provider can load, else why it cannot.
    """
    preload = getattr(ort, "preload_dlls", None)
    if preload is not None:
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed):
                preload(directory="")
        except Exception as exc:
            logger.warning("onnxruntime.preload_dlls() failed: %s", exc)
        for line in printed.getvalue().splitlines():
            if line.strip():
                logger.info("onnxruntime.preload_dlls: %s", line.strip())
    name = (
        "onnxruntime_providers_cuda.dll"
        if sys.platform == "win32"
        else "libonnxruntime_providers_cuda.so"
    )
    library = os.path.join(os.path.dirname(ort.__file__), "capi", name)
    if not os.path.isfile(library):
        return f"{name} is not in this onnxruntime build"
    try:
        ctypes.CDLL(library)
    except OSError as exc:
        return str(exc)
    return None


def clamp_accelerator_memory(device, budget_mb: int | None) -> bool:
    """Hold the accelerator's allocator to *budget_mb*, where it can be held.

    This is a correctness measure before it is a tidiness one. Left on its
    default, torch's MPS allocator will keep handing out memory up to
    :data:`MPS_DEFAULT_MEMORY_FRACTION` of Metal's recommended working set -
    which on an 8 GB machine is more memory than the machine has - and the
    failure that eventually arrives is the *driver's*,
    ``kIOGPUCommandBufferCallbackErrorOutOfMemory``, which is not raised as a
    catchable Python exception and takes the batch with it. Clamped to the
    recommendation, the allocator raises a plain ``RuntimeError`` ("MPS backend
    out of memory") first, which :func:`is_device_error` classifies and the
    caller spills to the CPU. Measured: after that catch, CPU work completes
    *and* MPS is still usable in the same process, so the spill is a real
    recovery rather than a nominal one.

    Enforcement is approximate - torch reserves in coarse chunks and was
    observed holding 1024 MiB against a 273 MiB ceiling before it raised - so
    this is a backstop and never an input to batch sizing. The batch is sized
    from measured per-image coefficients; this only guarantees that being wrong
    about them is recoverable.

    CUDA is deliberately left alone. ``torch.cuda.set_per_process_memory_fraction``
    exists, but CUDA's ceiling is already enforced through the ORT arena limits
    and the VRAM-budget batch caps, its allocator already raises a catchable
    typed OOM, and narrowing it is a behaviour change on hardware this was not
    measured on.

    Args:
        device: Device string or ``torch.device``.
        budget_mb: Ceiling in MiB, or ``None`` to restore torch's default.

    Returns:
        ``True`` when a clamp was applied or restored.
    """
    if normalise_device(device) != MPS:
        return False
    torch = loaded_module("torch")
    set_fraction = getattr(
        getattr(torch, "mps", None), "set_per_process_memory_fraction", None
    )
    if set_fraction is None:
        return False
    try:
        if budget_mb is None:
            set_fraction(MPS_DEFAULT_MEMORY_FRACTION)
            return True
        recommended_mb = accelerator_total_memory_mb(MPS)
        if recommended_mb <= 0:
            return False
        fraction = min(MPS_DEFAULT_MEMORY_FRACTION, budget_mb / recommended_mb)
        if fraction <= 0:
            return False
        set_fraction(fraction)
        logger.info(
            "Metal allocator held to %d MiB (%.2f of the %d MiB recommended "
            "working set), so an over-large batch raises a catchable error and "
            "spills to the CPU instead of failing in the driver.",
            int(recommended_mb * fraction),
            fraction,
            recommended_mb,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Could not set the MPS memory fraction (%s: %s); the allocator "
            "keeps torch's default high-water mark, so an over-large batch may "
            "fail in the driver rather than raising.",
            type(exc).__name__,
            exc,
        )
        return False
