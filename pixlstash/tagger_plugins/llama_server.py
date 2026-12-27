"""Run llama.cpp's ``llama-server`` as a child process for the GGUF captioners.

JoyCaption is an 8B Llama with a SigLIP vision tower. Running it in-process
needed torch, transformers, accelerate and bitsandbytes. llama.cpp runs the
same model from a quantised GGUF file, and its prebuilt ``llama-server`` binary
is about 25 MB on the CPU. So PixlStash downloads one pinned build for the
platform, starts it on the loopback address, and talks to it over its
OpenAI-compatible HTTP API.

**What is pinned.** The build tag and the SHA-256 and size of every archive.
A download that does not match is refused before anything is unpacked, and
nothing is run from an archive that was not checked.

**What the child can reach.** It listens on ``127.0.0.1`` only, on a port
chosen at start, and every request but ``/health`` needs a key made fresh for
each start. The key goes to the child in its environment, never on its command
line, where other users of the machine could read it.

**What can change the child's settings.** Only the command line. llama-server
also reads ``LLAMA_ARG_*`` variables and a ``config.ini`` from
``/etc/llama.cpp`` and the user's config folder, and either could switch on a
feature the command line leaves off, such as shell tools. So every
``LLAMA_*`` variable is removed from the child's environment, its config
folder variables point at an empty folder of ours, and a start whose log says
it loaded a config file anyway (the one in ``/etc``) is stopped and refused.
Credentials in our environment are not passed on either.

**Where the build lives.** Under the user data folder, never the model
folder: the model folder can be moved to a drive other accounts can write to,
and this folder holds a program we run.
"""

from __future__ import annotations

import atexit
import hashlib
import os
import platform
import secrets
import shutil
import socket
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from typing import Any, Callable, Optional

import psutil
import requests
from platformdirs import user_data_dir

from pixlstash.pixl_logging import get_logger
from pixlstash.services.model_mover import discard_partial_tree
from pixlstash.utils.accelerator import is_amd_gpu_host

logger = get_logger(__name__)

LLAMA_CPP_BUILD = "b13543"
_RELEASE_URL = "https://github.com/ggml-org/llama.cpp/releases/download/{build}/{file}"

# Everything one build unpacks to, summed over its archives, is far below this.
# It only has to stop a hostile archive from filling the disk.
_MAX_UNPACKED_BYTES = 4 * 1024**3
_DOWNLOAD_CHUNK = 1024 * 1024
_INSTALLED_MARKER = ".pixlstash-installed"
_ENGINE_FOLDER = "llama.cpp"

_LOOPBACK = "127.0.0.1"
_START_ATTEMPTS = 3
_START_TIMEOUT_S = 600.0
_STOP_TIMEOUT_S = 10.0
_LOG_TAIL_BYTES = 4000
# A start that fails on a port another process took between our check and the
# child's bind. Printed by llama-server before it loads the model.
_BIND_FAILURE = "couldn't bind HTTP server socket"
# Printed when llama-server loads a config.ini, which may set any option.
_CONFIG_LOADED = "using config file:"
# Variables llama-server reads its config folder from, pointed at an empty one.
_CONFIG_DIR_VARIABLES = ("XDG_CONFIG_HOME", "APPDATA")
# Nothing in the child's environment that looks like a credential survives.
_SECRET_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY", "APIKEY")
# llama-server reads LLAMA_ARG_* as options; none of ours may reach it.
_DROPPED_PREFIX = "LLAMA_"
# An origin no web page has, so browsers get no CORS grant.
_NO_ORIGIN = "http://pixlstash-llama-server.invalid"
_ENGINE_ROOT_ENV = "PIXLSTASH_LLAMA_CPP_DIR"
_EMPTY_CONFIG = "empty-config"
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


class LlamaServerError(RuntimeError):
    """llama-server could not be installed, started or asked."""


@dataclass(frozen=True)
class Archive:
    """One file of a llama.cpp release, pinned by content."""

    file: str
    sha256: str
    size: int

    @property
    def url(self) -> str:
        return _RELEASE_URL.format(build=LLAMA_CPP_BUILD, file=self.file)


@dataclass(frozen=True)
class LlamaBuild:
    """One platform's llama.cpp build.

    Attributes:
        variant: Our name for it, also the install folder's suffix.
        archives: The archives to unpack into one folder, in order. The CUDA
            builds need a second archive with the CUDA runtime libraries.
        gpu: Whether the build has a GPU backend, so layers can be offloaded.
    """

    variant: str
    archives: tuple[Archive, ...]
    gpu: bool

    @property
    def download_bytes(self) -> int:
        return sum(archive.size for archive in self.archives)


BUILDS: dict[str, LlamaBuild] = {
    build.variant: build
    for build in (
        LlamaBuild(
            "macos-arm64",
            (
                Archive(
                    "llama-b13543-bin-macos-arm64.tar.gz",
                    "7213c4fbb1e8ef718eb7fe0a6ab459d88ab453d5c0371720e60e3fee1497fbee",
                    17874150,
                ),
            ),
            gpu=True,
        ),
        LlamaBuild(
            "linux-x64-cpu",
            (
                Archive(
                    "llama-b13543-bin-ubuntu-x64.tar.gz",
                    "683cd90c8d8010b58a3d674b21d12a9386268b6d6ddc953aa852eec5e3d682b7",
                    24803066,
                ),
            ),
            gpu=False,
        ),
        LlamaBuild(
            "linux-x64-vulkan",
            (
                Archive(
                    "llama-b13543-bin-ubuntu-vulkan-x64.tar.gz",
                    "306f256beb5640c42adeb95170241b930535475a7345e756508d052f3b37f1d3",
                    29470663,
                ),
            ),
            gpu=True,
        ),
        LlamaBuild(
            "linux-x64-cuda",
            (
                Archive(
                    "llama-b13543-bin-ubuntu-cuda-12.8-x64.tar.gz",
                    "2295a4e6fb8d68216840941e1585492679c6b389f9987237babacda4fc7b7ee8",
                    254480847,
                ),
                Archive(
                    "cudart-llama-b13543-bin-ubuntu-cuda-12.8-x64.tar.gz",
                    "9a5fc03e10741b4d196c7a675d99313af97ed023639d2c8782641809dbec7630",
                    594379771,
                ),
            ),
            gpu=True,
        ),
        LlamaBuild(
            "windows-x64-cpu",
            (
                Archive(
                    "llama-b13543-bin-win-cpu-x64.zip",
                    "7f0eedcd17a897aa456f70067140aaa3e46a4b7af876ed359719da01bb897b11",
                    27730779,
                ),
            ),
            gpu=False,
        ),
        LlamaBuild(
            "windows-x64-cuda",
            (
                Archive(
                    "llama-b13543-bin-win-cuda-12.4-x64.zip",
                    "a2672b1d80978858c643e3869c83711c065bdbacbd9c0693bb7fe3cfb09dc01c",
                    408251718,
                ),
                # Upstream names this one without the build tag.
                Archive(
                    "cudart-llama-bin-win-cuda-12.4-x64.zip",
                    "8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6",
                    391443627,
                ),
            ),
            gpu=True,
        ),
    )
}

_INSTALL_LOCK = threading.Lock()


def select_build(
    device: str, system: str | None = None, machine: str | None = None
) -> LlamaBuild:
    """The build to run on this machine for *device*.

    An AMD card on Linux gets the Vulkan build: upstream publishes no Linux
    ROCm build. The Mac build serves both the GPU and the CPU, because Metal
    is in the same binary and the layer count decides where the model runs.

    Args:
        device: The inference device, ``cuda``, ``mps`` or ``cpu``.
        system: ``platform.system()``, for tests.
        machine: ``platform.machine()``, for tests.

    Raises:
        LlamaServerError: Upstream publishes no build we use for this platform.
    """
    system = system or platform.system()
    machine = (machine or platform.machine()).lower()
    on_card = device == "cuda"
    if system == "Darwin" and machine == "arm64":
        return BUILDS["macos-arm64"]
    if system == "Linux" and machine in ("x86_64", "amd64"):
        if not on_card:
            return BUILDS["linux-x64-cpu"]
        return BUILDS["linux-x64-vulkan" if is_amd_gpu_host() else "linux-x64-cuda"]
    if system == "Windows" and machine in ("amd64", "x86_64"):
        return BUILDS["windows-x64-cuda" if on_card else "windows-x64-cpu"]
    raise LlamaServerError(
        f"llama.cpp has no build PixlStash can use on {system} {machine}"
    )


def engine_root() -> str:
    """The folder every llama.cpp build is unpacked into, created private.

    Under the user data folder and never under the relocatable model folder.
    ``PIXLSTASH_LLAMA_CPP_DIR`` moves it, for a container that keeps it on a
    volume.
    """
    root = os.environ.get(_ENGINE_ROOT_ENV, "").strip() or os.path.join(
        user_data_dir("pixlstash"), _ENGINE_FOLDER
    )
    os.makedirs(root, mode=0o700, exist_ok=True)
    return root


def install_dir(build: LlamaBuild) -> str:
    """Where *build* is unpacked."""
    return os.path.join(engine_root(), f"{LLAMA_CPP_BUILD}-{build.variant}")


def empty_config_dir() -> str:
    """An empty folder the child is told is its config folder."""
    folder = os.path.join(engine_root(), _EMPTY_CONFIG)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return folder


def server_binary(build: LlamaBuild) -> str:
    """The path of ``llama-server`` inside *build*'s install folder."""
    name = "llama-server.exe" if build.variant.startswith("windows") else "llama-server"
    return os.path.join(install_dir(build), name)


def is_installed(build: LlamaBuild) -> bool:
    """Whether *build* was unpacked completely. The marker is written last."""
    folder = install_dir(build)
    return os.path.isfile(os.path.join(folder, _INSTALLED_MARKER)) and os.path.isfile(
        server_binary(build)
    )


def installed_folders() -> list[str]:
    """Every llama.cpp install folder present, of any build or variant."""
    root = engine_root()
    return [
        os.path.join(root, name)
        for name in sorted(os.listdir(root))
        # Staging folders start with a dot and belong to an install running now.
        if not name.startswith(".")
        and name != _EMPTY_CONFIG
        and os.path.isdir(os.path.join(root, name))
    ]


def folder_size(path: str) -> int:
    """Bytes under *path*, symlinks not followed."""
    total = 0
    for folder, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError as exc:
                logger.warning("Could not size %s: %s", os.path.join(folder, name), exc)
    return total


def remove_installs() -> None:
    """Delete every llama.cpp install. A running server must be stopped first."""
    for folder in installed_folders():
        shutil.rmtree(folder)
        logger.info("Deleted the llama.cpp build in %s", folder)


def install(
    build: LlamaBuild, progress: Optional[Callable[[int, int], None]] = None
) -> str:
    """Download, check and unpack *build*. A no-op when it is already there.

    Everything is written to a staging folder beside the final one and renamed
    into place only after every archive matched its pin and unpacked cleanly.
    So a cut-off download never leaves a folder that looks installed.

    Args:
        build: The build to install.
        progress: Called with (bytes downloaded, bytes in total).

    Returns:
        The install folder.

    Raises:
        LlamaServerError: A download failed or did not match its pin, or an
            archive held something that is not safe to unpack.
    """
    with _INSTALL_LOCK:
        final = install_dir(build)
        if is_installed(build):
            return final
        parent = os.path.dirname(final)
        os.makedirs(parent, exist_ok=True)
        staging = tempfile.mkdtemp(
            prefix=f".{os.path.basename(final)}.",
            suffix=".pixlstash-partial",
            dir=parent,
        )
        try:
            tree = os.path.join(staging, "tree")
            os.mkdir(tree)
            done = 0
            unpacked = 0
            for archive in build.archives:
                path = os.path.join(staging, archive.file)
                _download_archive(archive, path, done, build.download_bytes, progress)
                done += archive.size
                unpacked += _unpack(path, tree, _MAX_UNPACKED_BYTES - unpacked)
                os.remove(path)
            binary = os.path.join(tree, os.path.basename(server_binary(build)))
            if not os.path.isfile(binary):
                raise LlamaServerError(
                    f"llama.cpp {LLAMA_CPP_BUILD} ({build.variant}) unpacked without "
                    f"{os.path.basename(binary)}"
                )
            if os.name != "nt":
                os.chmod(binary, 0o755)
            with open(
                os.path.join(tree, _INSTALLED_MARKER), "w", encoding="utf-8"
            ) as fh:
                for archive in build.archives:
                    fh.write(f"{archive.sha256}  {archive.file}\n")
            # Another backend sharing this folder may have finished first. Its
            # install is complete and may be running, so it is kept.
            if is_installed(build):
                return final
            if os.path.lexists(final):
                # A folder without its marker: an install that was cut off.
                shutil.rmtree(final)
            try:
                os.replace(tree, final)
            except OSError:
                if is_installed(build):
                    return final
                raise
        except (
            OSError,
            requests.RequestException,
            tarfile.TarError,
            zipfile.BadZipFile,
        ) as exc:
            raise LlamaServerError(
                f"could not install llama.cpp {LLAMA_CPP_BUILD} ({build.variant}): {exc}"
            ) from exc
        finally:
            discard_partial_tree(staging)
        logger.info(
            "Installed llama.cpp %s (%s) in %s", LLAMA_CPP_BUILD, build.variant, final
        )
        return final


def _download_archive(
    archive: Archive,
    path: str,
    done_before: int,
    total: int,
    progress: Optional[Callable[[int, int], None]],
) -> None:
    """Stream *archive* to *path*, refusing it unless size and SHA-256 match."""
    logger.info("Downloading %s (%d bytes)", archive.url, archive.size)
    digest = hashlib.sha256()
    received = 0
    with requests.get(archive.url, stream=True, timeout=(15, 120)) as response:
        response.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in response.iter_content(_DOWNLOAD_CHUNK):
                received += len(chunk)
                if received > archive.size:
                    raise LlamaServerError(
                        f"{archive.url} sent more than the pinned {archive.size} bytes"
                    )
                digest.update(chunk)
                fh.write(chunk)
                if progress is not None:
                    progress(done_before + received, total)
    if received != archive.size:
        raise LlamaServerError(
            f"{archive.url} sent {received} bytes, not the pinned {archive.size}"
        )
    got = digest.hexdigest()
    if got != archive.sha256:
        raise LlamaServerError(
            f"{archive.url} has SHA-256 {got}, not the pinned {archive.sha256}"
        )


def _member_parts(name: str) -> list[str]:
    """The path parts of an archive member, refusing any that could escape."""
    if not name or "\\" in name or name.startswith("/") or ":" in name:
        raise LlamaServerError(f"archive member {name!r} has an unsafe path")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    for part in parts:
        # ".." escapes. On Windows a name ending in a dot or a space is saved
        # without it, and a reserved device name is not a file at all.
        if (
            part == ".."
            or part != part.rstrip(". ")
            or part.split(".")[0].upper() in _WINDOWS_RESERVED
        ):
            raise LlamaServerError(f"archive member {name!r} has an unsafe path")
    return parts


def _common_top(names: list[list[str]]) -> int:
    """1 when every member sits under one top folder, which is then dropped."""
    tops = {parts[0] for parts in names if parts}
    if len(tops) == 1 and any(len(parts) > 1 for parts in names):
        return 1
    return 0


def _unpack(path: str, dest: str, budget: int) -> int:
    """Unpack the archive at *path* into *dest*. Returns the bytes written.

    Only plain files, folders and, in a tarball, symlinks to a sibling file are
    allowed. That covers every llama.cpp build: its tarballs link
    ``libggml.so`` to ``libggml.so.1``. Anything else refuses the whole archive.
    """
    if path.endswith(".zip"):
        return _unpack_zip(path, dest, budget)
    return _unpack_tar(path, dest, budget)


def _unpack_tar(path: str, dest: str, budget: int) -> int:
    written = 0
    with tarfile.open(path, "r:gz") as tar:
        members = tar.getmembers()
        parts_of = [_member_parts(member.name) for member in members]
        strip = _common_top(parts_of)
        for member, parts in zip(members, parts_of):
            parts = parts[strip:]
            if not parts:
                continue
            target = os.path.join(dest, *parts)
            if member.isdir():
                os.makedirs(target, exist_ok=True)
            elif member.isfile():
                written += member.size
                if written > budget:
                    raise LlamaServerError(
                        f"{path} unpacks to more than {budget} bytes"
                    )
                os.makedirs(os.path.dirname(target), exist_ok=True)
                source = tar.extractfile(member)
                with source, open(target, "wb") as fh:
                    shutil.copyfileobj(source, fh, _DOWNLOAD_CHUNK)
                os.chmod(target, 0o755 if member.mode & 0o111 else 0o644)
            elif member.issym():
                link = member.linkname
                if not link or "/" in link or "\\" in link or link in (".", ".."):
                    raise LlamaServerError(
                        f"{path}: {member.name} links outside its folder ({link!r})"
                    )
                os.makedirs(os.path.dirname(target), exist_ok=True)
                os.symlink(link, target)
            else:
                raise LlamaServerError(
                    f"{path}: {member.name} is not a file, folder or sibling link"
                )
    return written


def _unpack_zip(path: str, dest: str, budget: int) -> int:
    written = 0
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        parts_of = [_member_parts(info.filename) for info in infos]
        strip = _common_top(parts_of)
        for info, parts in zip(infos, parts_of):
            parts = parts[strip:]
            if not parts:
                continue
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise LlamaServerError(f"{path}: {info.filename} is a link")
            target = os.path.join(dest, *parts)
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            written += info.file_size
            if written > budget:
                raise LlamaServerError(f"{path} unpacks to more than {budget} bytes")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(info) as source, open(target, "wb") as fh:
                shutil.copyfileobj(source, fh, _DOWNLOAD_CHUNK)
    return written


def _free_port() -> int:
    """A loopback port free right now. The child may still lose a race for it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((_LOOPBACK, 0))
        return sock.getsockname()[1]


def _child_environment(api_key: str) -> dict[str, str]:
    """Our environment without llama.cpp settings, config folders or secrets."""

    def _kept(name: str) -> bool:
        upper = name.upper()
        return not (
            upper.startswith(_DROPPED_PREFIX)
            or any(marker in upper for marker in _SECRET_MARKERS)
            or upper in _CONFIG_DIR_VARIABLES
        )

    env = {name: value for name, value in os.environ.items() if _kept(name)}
    empty = empty_config_dir()
    for name in _CONFIG_DIR_VARIABLES:
        env[name] = empty
    env["LLAMA_API_KEY"] = api_key
    return env


class LlamaServer:
    """One running ``llama-server`` with one model.

    Attributes:
        binary: The server executable.
        model_path: The GGUF language model.
        mmproj_path: The GGUF vision projector.
        gpu_layers: Layers to offload. 0 keeps the whole model on the CPU.
        slots: Requests the server runs at the same time.
        context_per_slot: Tokens each slot holds: the picture, the prompt and
            the answer.
        chat_template: The Jinja text that turns messages into the prompt,
            used in place of the one inside the GGUF.
    """

    def __init__(
        self,
        binary: str,
        model_path: str,
        mmproj_path: str,
        *,
        gpu_layers: int,
        slots: int,
        context_per_slot: int,
        chat_template: str,
    ) -> None:
        self.binary = binary
        self.model_path = model_path
        self.mmproj_path = mmproj_path
        self.gpu_layers = gpu_layers
        self.slots = max(1, int(slots))
        self.context_per_slot = context_per_slot
        self.chat_template = chat_template
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._log_path = ""
        self._port = 0
        self._api_key = ""
        self._http = requests.Session()
        # Never send loopback traffic through a proxy the environment names.
        self._http.trust_env = False

    @property
    def base_url(self) -> str:
        return f"http://{_LOOPBACK}:{self._port}"

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self, timeout_s: float = _START_TIMEOUT_S) -> None:
        """Start the server and wait until the model is loaded.

        Raises:
            LlamaServerError: The server exited or did not become ready.
        """
        with self._lock:
            if self.is_running():
                return
            _stop_orphans(self.binary)
            for attempt in range(1, _START_ATTEMPTS + 1):
                self._spawn()
                try:
                    self._wait_until_ready(timeout_s)
                    break
                except LlamaServerError as exc:
                    self._kill()
                    if _BIND_FAILURE in str(exc) and attempt < _START_ATTEMPTS:
                        logger.warning(
                            "llama-server lost port %d to another process; trying another.",
                            self._port,
                        )
                        continue
                    raise
            _register(self)
            logger.info(
                "llama-server is ready on %s (pid %d, %d slot(s), %d GPU layer(s))",
                self.base_url,
                self._process.pid,
                self.slots,
                self.gpu_layers,
            )

    def stop(self) -> None:
        """Stop the server. Safe to call when it is not running."""
        with self._lock:
            self._kill()

    def chat(
        self, messages: list[dict[str, Any]], options: dict[str, Any], timeout_s: float
    ) -> str:
        """Send one chat completion and return the reply text.

        Args:
            messages: OpenAI-style messages, images as ``image_url`` data URLs.
            options: Sampling options, such as ``temperature`` and ``max_tokens``.
            timeout_s: How long to wait for the whole answer.

        Raises:
            LlamaServerError: The server is not running or answered with an error.
        """
        if not self.is_running():
            raise LlamaServerError(f"llama-server is not running{self._exit_note()}")
        body = {"messages": messages, **options}
        try:
            response = self._http.post(
                f"{self.base_url}/v1/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=(10, timeout_s),
            )
        except requests.RequestException as exc:
            raise LlamaServerError(
                f"llama-server did not answer: {exc}{self._exit_note()}"
            ) from exc
        if response.status_code != 200:
            raise LlamaServerError(
                f"llama-server answered {response.status_code}: {response.text[:500]}"
            )
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LlamaServerError(
                f"llama-server sent an answer without a message: {response.text[:500]}"
            ) from exc
        return content if isinstance(content, str) else ""

    def _command(self) -> list[str]:
        return [
            self.binary,
            "--model",
            self.model_path,
            "--mmproj",
            self.mmproj_path,
            "--host",
            _LOOPBACK,
            "--port",
            str(self._port),
            "--no-webui",
            "--offline",
            "--no-slots",
            "--cors-origins",
            _NO_ORIGIN,
            "--n-gpu-layers",
            str(self.gpu_layers),
            "--parallel",
            str(self.slots),
            "--ctx-size",
            str(self.context_per_slot * self.slots),
            # By default llama-server keeps up to 8 GiB of finished prompts in
            # RAM to use again. The next request is about another picture.
            "--cache-ram",
            "0",
            # Text in a message may hold the model's special tokens. This is
            # the default, but JoyCaption depends on it.
            "--chat-input-special",
            # The text, not --chat-template-file: llama-server opens that file
            # by a narrow path, which on Windows can fail when the install
            # folder has letters outside the system's code page.
            "--chat-template",
            self.chat_template,
        ]

    def _spawn(self) -> None:
        self._port = _free_port()
        self._api_key = secrets.token_urlsafe(32)
        self._log_path = os.path.join(
            os.path.dirname(self.binary),
            f"{_CHILD_PREFIX}{os.getpid()}-{self._port}.log",
        )
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        with open(self._log_path, "wb") as log:
            self._process = subprocess.Popen(
                self._command(),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=_child_environment(self._api_key),
                cwd=os.path.dirname(self.binary),
                **kwargs,
            )
        _record_child(self.binary, self._process.pid)
        logger.info(
            "Started llama-server (pid %d) with %s; its log is %s",
            self._process.pid,
            os.path.basename(self.model_path),
            self._log_path,
        )

    def _wait_until_ready(self, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise LlamaServerError(
                    f"llama-server exited with code {self._process.returncode} "
                    f"while starting: {self._log_tail()}"
                )
            try:
                response = self._http.get(f"{self.base_url}/health", timeout=2)
                if response.status_code == 200:
                    self._refuse_config_files()
                    return
            except requests.RequestException:
                # Not listening yet. The exit check above catches a crash.
                logger.debug("llama-server on port %d is not listening yet", self._port)
            time.sleep(0.25)
        raise LlamaServerError(
            f"llama-server was not ready after {timeout_s:.0f} s: {self._log_tail()}"
        )

    def _refuse_config_files(self) -> None:
        """Refuse a server that loaded a config.ini, which may set any option."""
        try:
            with open(self._log_path, "rb") as fh:
                log = fh.read().decode("utf-8", "replace")
        except OSError as exc:
            raise LlamaServerError(
                f"could not read llama-server's log {self._log_path} to check "
                f"which config it loaded: {exc}"
            ) from exc
        loaded = [line.strip() for line in log.splitlines() if _CONFIG_LOADED in line]
        if loaded:
            raise LlamaServerError(
                "llama-server loaded a config file, which could switch on features "
                "PixlStash keeps off, so it was stopped. Remove or rename the file "
                f"to use JoyCaption: {'; '.join(loaded)}"
            )

    def _kill(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        _unregister(self)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                logger.warning(
                    "llama-server (pid %d) did not stop in %.0f s; killing it.",
                    process.pid,
                    _STOP_TIMEOUT_S,
                )
                process.kill()
                process.wait()
        _forget_child(self.binary, process.pid)
        _remove_quietly(self._log_path)
        logger.info("Stopped llama-server (pid %d)", process.pid)

    def _log_tail(self) -> str:
        try:
            with open(self._log_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - _LOG_TAIL_BYTES))
                return fh.read().decode("utf-8", "replace").strip()
        except OSError as exc:
            return f"(its log {self._log_path} could not be read: {exc})"

    def _exit_note(self) -> str:
        process = self._process
        if process is not None and process.poll() is not None:
            return f" (it exited with code {process.returncode}: {self._log_tail()})"
        return ""


# ---- children that outlive us -------------------------------------------------------------------------------------
#
# A backend that is killed outright (SIGKILL, a crash, a closed laptop lid that
# ends in a forced quit) never runs its atexit hooks, so the server it started
# keeps its memory, often several GB of VRAM. Each start records the child's pid
# under the parent's pid, and the next start stops any child whose parent is gone
# and whose executable is still ours. The executable check is what keeps a reused
# pid from taking down an unrelated process.

_RUNNING: set[LlamaServer] = set()
_RUNNING_LOCK = threading.Lock()
_CHILD_PREFIX = "llama-server-"


def _register(server: LlamaServer) -> None:
    with _RUNNING_LOCK:
        _RUNNING.add(server)


def _unregister(server: LlamaServer) -> None:
    with _RUNNING_LOCK:
        _RUNNING.discard(server)


@atexit.register
def _stop_all() -> None:
    with _RUNNING_LOCK:
        servers = list(_RUNNING)
    for server in servers:
        server.stop()


def _child_file(binary: str, parent_pid: int, child_pid: int) -> str:
    """The empty file that says *parent_pid* started *child_pid*."""
    return os.path.join(
        os.path.dirname(binary), f"{_CHILD_PREFIX}{parent_pid}-{child_pid}.pid"
    )


def _record_child(binary: str, child_pid: int) -> None:
    path = _child_file(binary, os.getpid(), child_pid)
    try:
        with open(path, "w", encoding="utf-8"):
            pass
    except OSError as exc:
        logger.warning(
            "Could not write %s (%s). If this process is killed, llama-server "
            "(pid %d) will not be stopped on the next start.",
            path,
            exc,
            child_pid,
        )


def _forget_child(binary: str, child_pid: int) -> None:
    _remove_quietly(_child_file(binary, os.getpid(), child_pid))


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        logger.debug("%s was already gone", path)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", path, exc)


def _parse_child_file(name: str) -> tuple[int, int] | None:
    """(parent pid, child pid) from a child file's name, or None."""
    if not (name.startswith(_CHILD_PREFIX) and name.endswith(".pid")):
        return None
    parent, _, child = name[len(_CHILD_PREFIX) : -len(".pid")].partition("-")
    if not (parent.isdecimal() and child.isdecimal()):
        return None
    return int(parent), int(child)


def _stop_orphans(binary: str) -> None:
    """Stop servers started from *binary* by a process that no longer runs."""
    folder = os.path.dirname(binary)
    try:
        names = os.listdir(folder)
    except OSError as exc:
        logger.warning("Could not look for stray llama-servers in %s: %s", folder, exc)
        return
    ours = os.path.realpath(binary)
    for name in names:
        pids = _parse_child_file(name)
        if pids is None:
            continue
        parent, child = pids
        if psutil.pid_exists(parent):
            continue
        try:
            process = psutil.Process(child)
            if os.path.realpath(process.exe()) == ours:
                logger.warning(
                    "Stopping llama-server (pid %d), left running by process %d, "
                    "which has exited.",
                    child,
                    parent,
                )
                process.terminate()
                try:
                    process.wait(_STOP_TIMEOUT_S)
                except psutil.TimeoutExpired:
                    logger.warning(
                        "llama-server (pid %d) did not stop; killing it.", child
                    )
                    process.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
            logger.debug("llama-server pid %d is gone or not ours: %s", child, exc)
        _remove_quietly(os.path.join(folder, name))
        for leftover in names:
            if leftover.startswith(f"{_CHILD_PREFIX}{parent}-") and leftover.endswith(
                ".log"
            ):
                _remove_quietly(os.path.join(folder, leftover))
