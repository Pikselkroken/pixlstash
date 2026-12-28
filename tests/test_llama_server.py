"""llama-server: the pinned build, its install, the child process, and JoyCaption on it.

No real model runs here: a llama-server is a 25-850 MB download and the model
another 5.8 GB. A small Python script stands in for the binary. It answers the
same HTTP API, checks the key the way llama-server does, and records how it
was started, so the tests can see what the real one would be given.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from types import SimpleNamespace

import psutil
import pytest
import requests
from PIL import Image

from pixlstash.resources import arbiter as arbiter_module
from pixlstash.tagger_plugins import joycaption, llama_server
from pixlstash.tagger_plugins.llama_server import (
    Archive,
    LlamaBuild,
    LlamaServer,
    LlamaServerError,
)
from tests import arbiter_fakes

posix_only = pytest.mark.skipif(
    os.name == "nt", reason="the stand-in server is a script run by its shebang"
)


@pytest.fixture(autouse=True)
def _engine_root(tmp_path, monkeypatch):
    """Every build, stamp and config folder goes to this test's own folder."""
    root = tmp_path / "engine-root"
    monkeypatch.setenv("PIXLSTASH_LLAMA_CPP_DIR", str(root))
    return root


# ---------------------------------------------------------------------------
# Which build
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "device, system, machine, amd, variant",
    [
        ("mps", "Darwin", "arm64", False, "macos-arm64"),
        ("cpu", "Darwin", "arm64", False, "macos-arm64"),
        ("cuda", "Linux", "x86_64", False, "linux-x64-cuda"),
        ("cuda", "Linux", "x86_64", True, "linux-x64-vulkan"),
        ("cpu", "Linux", "x86_64", True, "linux-x64-cpu"),
        ("cuda", "Windows", "AMD64", False, "windows-x64-cuda"),
        ("cpu", "Windows", "AMD64", False, "windows-x64-cpu"),
    ],
)
def test_each_platform_gets_its_own_build(
    monkeypatch, device, system, machine, amd, variant
):
    monkeypatch.setattr(llama_server, "is_amd_gpu_host", lambda: amd)
    assert llama_server.select_build(device, system, machine).variant == variant


@pytest.mark.parametrize(
    "system, machine",
    [("Darwin", "x86_64"), ("Linux", "aarch64"), ("FreeBSD", "amd64")],
)
def test_a_platform_without_a_build_is_refused_by_name(system, machine):
    with pytest.raises(LlamaServerError, match=f"{system} {machine}"):
        llama_server.select_build("cpu", system, machine)


def test_every_pinned_archive_belongs_to_the_pinned_build():
    """A hash copied from another release would make every install fail."""
    for build in llama_server.BUILDS.values():
        for archive in build.archives:
            assert len(archive.sha256) == 64
            assert archive.size > 0
            assert f"/download/{llama_server.LLAMA_CPP_BUILD}/" in archive.url
            if archive.file.startswith("llama-"):
                assert archive.file.startswith(f"llama-{llama_server.LLAMA_CPP_BUILD}-")


# ---------------------------------------------------------------------------
# Unpacking
# ---------------------------------------------------------------------------


def _tar(path, members):
    """Write a tarball. Each member is (name, kind, payload or link target)."""
    with tarfile.open(path, "w:gz") as tar:
        for name, kind, value in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                data = value.encode()
                info.size = len(data)
                info.mode = 0o755 if name.endswith("server") else 0o644
                tar.addfile(info, io.BytesIO(data))
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = value
                tar.addfile(info)
            elif kind == "hard":
                info.type = tarfile.LNKTYPE
                info.linkname = value
                tar.addfile(info)
    return str(path)


def test_a_tarball_unpacks_without_its_top_folder_and_keeps_sibling_links(tmp_path):
    archive = _tar(
        tmp_path / "a.tar.gz",
        [
            ("llama-b1/", "dir", None),
            ("llama-b1/llama-server", "file", "binary"),
            ("llama-b1/libggml.so.1", "file", "library"),
            ("llama-b1/libggml.so", "sym", "libggml.so.1"),
        ],
    )
    dest = tmp_path / "out"
    dest.mkdir()

    written = llama_server._unpack(archive, str(dest), 10_000)

    assert written == len("binary") + len("library")
    assert sorted(os.listdir(dest)) == ["libggml.so", "libggml.so.1", "llama-server"]
    assert os.readlink(dest / "libggml.so") == "libggml.so.1"
    assert os.stat(dest / "llama-server").st_mode & stat.S_IXUSR


@pytest.mark.parametrize(
    "members, why",
    [
        ([("top/../../evil", "file", "x")], "unsafe path"),
        ([("/etc/evil", "file", "x")], "unsafe path"),
        ([("top/lib.so", "sym", "../../etc/passwd")], "links outside"),
        ([("top/lib.so", "sym", "/etc/passwd")], "links outside"),
        ([("top/a", "file", "x"), ("top/b", "hard", "top/a")], "not a file"),
        ([("top/big", "file", "x" * 2000)], "more than"),
    ],
)
def test_a_hostile_tarball_is_refused(tmp_path, members, why):
    archive = _tar(tmp_path / "a.tar.gz", members)
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(LlamaServerError, match=why):
        llama_server._unpack(archive, str(dest), 1000)
    assert not (tmp_path / "evil").exists()


def test_a_flat_zip_unpacks_in_place(tmp_path):
    path = tmp_path / "w.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("llama-server.exe", "binary")
        archive.writestr("ggml.dll", "library")
    dest = tmp_path / "out"
    dest.mkdir()

    llama_server._unpack(str(path), str(dest), 10_000)

    assert sorted(os.listdir(dest)) == ["ggml.dll", "llama-server.exe"]


@pytest.mark.parametrize(
    "name",
    [
        "../evil.dll",
        "C:/evil.dll",
        "a\\..\\evil.dll",
        "CON",
        "aux.txt",
        "lib/com1.dll",
        "llama-server.exe. ",
        "llama-server.exe.",
    ],
)
def test_a_zip_member_that_escapes_is_refused(tmp_path, name):
    path = tmp_path / "w.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, "x")
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(LlamaServerError, match="unsafe path"):
        llama_server._unpack(str(path), str(dest), 10_000)


def test_a_zip_link_is_refused(tmp_path):
    path = tmp_path / "w.zip"
    info = zipfile.ZipInfo("ggml.dll")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(info, "/etc/passwd")
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(LlamaServerError, match="is a link"):
        llama_server._unpack(str(path), str(dest), 10_000)


# ---------------------------------------------------------------------------
# Installing: nothing is unpacked that did not match its pin
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        return None

    def iter_content(self, size):
        for start in range(0, len(self._body), 7):
            yield self._body[start : start + 7]


def _fake_build(tmp_path, monkeypatch, body: bytes, *, sha=None, size=None):
    """A one-archive build whose download serves *body*."""
    archive = Archive(
        "llama-test.tar.gz",
        sha or hashlib.sha256(body).hexdigest(),
        len(body) if size is None else size,
    )
    build = LlamaBuild("linux-x64-cpu", (archive,), gpu=False)
    monkeypatch.setattr(llama_server.requests, "get", lambda *a, **k: _Response(body))
    return build


def _good_tarball(tmp_path) -> bytes:
    path = _tar(
        tmp_path / "good.tar.gz",
        [
            ("llama-b1/llama-server", "file", "#!/bin/sh\n"),
            ("llama-b1/lib.so", "file", "x"),
        ],
    )
    with open(path, "rb") as fh:
        return fh.read()


def test_an_install_that_matches_its_pin_is_complete(tmp_path, monkeypatch):
    build = _fake_build(tmp_path, monkeypatch, _good_tarball(tmp_path))
    seen = []

    folder = llama_server.install(build, progress=lambda done, total: seen.append(done))

    assert llama_server.is_installed(build)
    assert sorted(os.listdir(folder)) == [
        ".pixlstash-installed",
        "lib.so",
        "llama-server",
    ]
    assert seen[-1] == build.download_bytes
    # Nothing but the install itself is left beside it.
    assert os.listdir(os.path.dirname(folder)) == [os.path.basename(folder)]


@pytest.mark.parametrize(
    "change, why",
    [
        ({"sha": "0" * 64}, "not the pinned"),
        ({"size": 10}, "more than the pinned"),
        ({"size": 10**9}, "not the pinned"),
    ],
)
def test_an_archive_that_does_not_match_its_pin_installs_nothing(
    tmp_path, monkeypatch, change, why
):
    build = _fake_build(tmp_path, monkeypatch, _good_tarball(tmp_path), **change)

    with pytest.raises(LlamaServerError, match=why):
        llama_server.install(build)

    assert not llama_server.is_installed(build)
    assert os.listdir(llama_server.engine_root()) == []


def test_an_archive_without_the_server_installs_nothing(tmp_path, monkeypatch):
    path = _tar(tmp_path / "x.tar.gz", [("llama-b1/lib.so", "file", "x")])
    with open(path, "rb") as fh:
        build = _fake_build(tmp_path, monkeypatch, fh.read())

    with pytest.raises(LlamaServerError, match="without llama-server"):
        llama_server.install(build)
    assert os.listdir(llama_server.engine_root()) == []


def test_an_install_another_backend_finished_first_is_kept(tmp_path, monkeypatch):
    """Two backends can share the folder. The second must not delete the first's
    finished install, which may already be running."""
    build = _fake_build(tmp_path, monkeypatch, _good_tarball(tmp_path))
    real_download = llama_server._download_archive

    def _other_backend_finishes(archive, path, *args):
        real_download(archive, path, *args)
        folder = llama_server.install_dir(build)
        os.makedirs(folder)
        for name in ("llama-server", ".pixlstash-installed"):
            with open(os.path.join(folder, name), "w") as fh:
                fh.write("the other backend's")

    monkeypatch.setattr(llama_server, "_download_archive", _other_backend_finishes)

    folder = llama_server.install(build)

    with open(os.path.join(folder, "llama-server")) as fh:
        assert fh.read() == "the other backend's"
    assert os.listdir(llama_server.engine_root()) == [os.path.basename(folder)]


def test_the_engine_is_not_kept_in_the_relocatable_model_folder(tmp_path, monkeypatch):
    """The model folder can be moved to a drive other accounts write to. The
    engine is a program we run, so it stays in the private user data folder."""
    monkeypatch.delenv("PIXLSTASH_LLAMA_CPP_DIR")
    monkeypatch.setattr(llama_server, "user_data_dir", lambda app: str(tmp_path / app))
    monkeypatch.setenv("PIXLSTASH_BUILTIN_MODEL_DIR", str(tmp_path / "moved"))

    root = llama_server.engine_root()

    assert root == str(tmp_path / "pixlstash" / "llama.cpp")
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(root).st_mode) == 0o700


# ---------------------------------------------------------------------------
# The child process, played by a stand-in script
# ---------------------------------------------------------------------------

_FAKE_SERVER = """\
#!{python}
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
opts = dict(zip(args[::2], args[1::2]))
count_file = os.path.join(here, "starts")
starts = int(open(count_file).read()) + 1 if os.path.exists(count_file) else 1
open(count_file, "w").write(str(starts))
with open(os.path.join(here, "started.json"), "w") as fh:
    json.dump({{"argv": sys.argv, "env": dict(os.environ)}}, fh)
mode = open(os.path.join(here, "mode")).read().strip() if os.path.exists(os.path.join(here, "mode")) else "serve"
if mode == "config":
    print("using config file: /etc/llama.cpp/config.ini", flush=True)
    print("load_model: a long load log " * 400, flush=True)
if mode == "crash":
    print("error loading model: out of memory", flush=True)
    sys.exit(3)
if mode == "bind-once" and starts == 1:
    print("start: couldn't bind HTTP server socket, hostname: 127.0.0.1", flush=True)
    sys.exit(1)
key = os.environ["LLAMA_API_KEY"]

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, {{"status": "ok"}})

    def do_POST(self):
        if self.headers.get("Authorization") != "Bearer " + key:
            return self._send(401, {{"error": "invalid api key"}})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("max_tokens") == 13:
            return self._send(400, {{"error": "a picture it cannot read"}})
        self._send(200, {{"choices": [{{"message": {{"content": "  " + json.dumps(body) + "  "}}}}]}})

HTTPServer((opts["--host"], int(opts["--port"])), Handler).serve_forever()
"""


@pytest.fixture
def fake_binary(tmp_path):
    folder = tmp_path / "engine"
    folder.mkdir()
    binary = folder / "llama-server"
    binary.write_text(_FAKE_SERVER.format(python=sys.executable))
    binary.chmod(0o755)
    return binary


def _server(binary, slots=2):
    return LlamaServer(
        str(binary),
        "/models/m.gguf",
        "/models/p.gguf",
        gpu_layers=0,
        slots=slots,
        context_per_slot=2048,
        chat_template="{{ messages }}",
    )


def _started(binary):
    return json.loads((binary.parent / "started.json").read_text())


def _option(argv, name):
    """The value given to *name*, or None when it is not on the command line."""
    return argv[argv.index(name) + 1] if name in argv else None


def test_the_server_keeps_no_finished_prompts_in_ram():
    """llama-server keeps up to 8 GiB of them unless it is told not to."""
    assert _option(_server("llama-server")._command(), "--cache-ram") == "0"


@posix_only
def test_the_server_listens_on_loopback_and_keeps_its_key_off_the_command_line(
    fake_binary, monkeypatch
):
    # A variable the user's shell might carry must not reach the child: it
    # would switch on what the command line leaves off. Nor may a credential
    # the child has no use for.
    monkeypatch.setenv("LLAMA_ARG_TOOLS", "all")
    monkeypatch.setenv("HF_TOKEN", "test-hf-token")
    monkeypatch.setenv("SOME_SERVICE_API_KEY", "test-key")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_binary.parent / "user-config"))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    server = _server(fake_binary)
    try:
        server.start(timeout_s=30)
        started = _started(fake_binary)
        argv = started["argv"]
        assert argv[argv.index("--host") + 1] == "127.0.0.1"
        assert argv[argv.index("--ctx-size") + 1] == str(2 * 2048)
        assert "--no-webui" in argv
        assert "--no-slots" in argv
        assert argv[argv.index("--cors-origins") + 1].endswith(".invalid")
        assert not any(server._api_key in arg for arg in argv)
        env = started["env"]
        assert sorted(k for k in env if k.upper().startswith("LLAMA_")) == [
            "LLAMA_API_KEY"
        ]
        assert "HF_TOKEN" not in env and "SOME_SERVICE_API_KEY" not in env
        assert env["PATH"] == os.environ["PATH"], "ordinary variables are kept"
        # The user's llama.cpp config folder is not where the child looks.
        empty = llama_server.empty_config_dir()
        assert env["XDG_CONFIG_HOME"] == env["APPDATA"] == empty
        assert os.listdir(empty) == []

        # The key is what gets in, and nothing else does.
        anonymous = requests.Session()
        anonymous.trust_env = False
        denied = anonymous.post(f"{server.base_url}/v1/chat/completions", json={})
        assert denied.status_code == 401

        reply = server.chat([{"role": "user", "content": "hi"}], {"temperature": 0}, 10)
        assert json.loads(reply)["temperature"] == 0
    finally:
        server.stop()


@posix_only
def test_stopping_the_server_ends_the_process_and_leaves_no_files(fake_binary):
    server = _server(fake_binary)
    server.start(timeout_s=30)
    pid = server._process.pid
    assert any(name.endswith(".pid") for name in os.listdir(fake_binary.parent))

    server.stop()

    assert not server.is_running()
    assert (
        not psutil.pid_exists(pid)
        or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    )
    leftovers = [
        n for n in os.listdir(fake_binary.parent) if n.startswith("llama-server-")
    ]
    assert leftovers == []


@posix_only
def test_a_server_that_dies_while_starting_says_why_and_is_not_retried(fake_binary):
    (fake_binary.parent / "mode").write_text("crash")
    server = _server(fake_binary)

    with pytest.raises(LlamaServerError, match="code 3.*out of memory"):
        server.start(timeout_s=30)

    assert (fake_binary.parent / "starts").read_text() == "1"
    assert not server.is_running()


@posix_only
def test_a_server_that_loaded_a_config_file_is_stopped(fake_binary):
    """/etc/llama.cpp/config.ini cannot be hidden by the environment, and it
    may switch on shell tools. Its line comes early in a long load log."""
    (fake_binary.parent / "mode").write_text("config")
    server = _server(fake_binary)

    with pytest.raises(LlamaServerError, match="config file.*/etc/llama.cpp"):
        server.start(timeout_s=30)

    assert not server.is_running()
    assert (fake_binary.parent / "starts").read_text() == "1"


@posix_only
def test_a_port_lost_to_another_process_is_tried_again(fake_binary):
    (fake_binary.parent / "mode").write_text("bind-once")
    server = _server(fake_binary)
    try:
        server.start(timeout_s=30)
        assert server.is_running()
        assert (fake_binary.parent / "starts").read_text() == "2"
    finally:
        server.stop()


@posix_only
def test_an_answer_after_the_server_died_says_so(fake_binary):
    server = _server(fake_binary)
    server.start(timeout_s=30)
    server._process.kill()
    server._process.wait()

    with pytest.raises(LlamaServerError, match="not running"):
        server.chat([], {}, 5)
    server.stop()


def _dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


@posix_only
def test_a_server_left_by_a_dead_backend_is_stopped_and_no_other_process_is(tmp_path):
    """The exe check is what keeps a reused pid from taking down a stranger."""
    folder = tmp_path / "engine"
    folder.mkdir()
    # Our "binary" is the interpreter itself, so the child's exe matches it.
    binary = folder / "llama-server"
    binary.symlink_to(os.path.realpath(sys.executable))
    ours = subprocess.Popen([str(binary), "-c", "import time; time.sleep(60)"])
    stranger = subprocess.Popen(["sleep", "60"])
    parent_alive = subprocess.Popen([str(binary), "-c", "import time; time.sleep(60)"])
    try:
        dead = _dead_pid()
        (folder / f"llama-server-{dead}-{ours.pid}.pid").touch()
        (folder / f"llama-server-{dead}-{stranger.pid}.pid").touch()
        (folder / f"llama-server-{dead}-123.log").touch()
        (folder / f"llama-server-{os.getpid()}-{parent_alive.pid}.pid").touch()

        llama_server._stop_orphans(str(binary))

        assert ours.wait(10) is not None
        assert stranger.poll() is None, "a process that is not llama-server was stopped"
        assert parent_alive.poll() is None, (
            "a server whose backend still runs was stopped"
        )
        assert sorted(os.listdir(folder)) == sorted(
            ["llama-server", f"llama-server-{os.getpid()}-{parent_alive.pid}.pid"]
        )
    finally:
        for process in (ours, stranger, parent_alive):
            process.kill()
            process.wait()


# ---------------------------------------------------------------------------
# JoyCaption on top
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "saved, used",
    [
        ("q4_k", "q4_k"),
        ("Q8_0", "q8_0"),
        ("nf4", "q4_k"),
        ("int8", "q8_0"),
        ("bf16", "q8_0"),
        ("fp16", "q8_0"),
        (None, "q4_k"),
        ("something-else", "q4_k"),
    ],
)
def test_a_saved_precision_still_means_something(saved, used):
    """Settings saved by the transformers build hold nf4/int8/bf16/fp16."""
    assert joycaption.resolve_precision(saved) == used


def test_the_header_names_the_repos_the_plugin_downloads():
    named = [model["name"] for model in joycaption.JoyCaptionPlugin.models]
    assert named == [joycaption.GGUF_REPO, joycaption.PROJECTOR_REPO]


def test_suppressed_tokens_become_a_ban_the_server_understands():
    options = joycaption._sampling_options(
        {
            "temperature": 0.2,
            "top_k": 5,
            "top_p": 0.9,
            "max_new_tokens": 99,
            "suppress_tokens": "791, 2028",
        }
    )
    assert options["logit_bias"] == [[791, False], [2028, False]]
    assert options["max_tokens"] == 99
    # The order of the transformers build, and none of llama.cpp's other samplers.
    assert options["samplers"] == ["temperature", "top_k", "top_p"]
    assert "logit_bias" not in joycaption._sampling_options({})


def test_the_cpu_runs_one_picture_at_a_time_and_a_card_runs_a_batch():
    assert joycaption.JoyCaptionService("cpu")._slots_for(8) == 1
    assert joycaption.JoyCaptionService("cuda")._slots_for(8) == 8


def test_the_larger_file_and_more_slots_cost_more():
    plugin = joycaption.JoyCaptionPlugin()
    q4 = plugin.estimated_vram_mb(1, {"precision": "q4_k", "tag_batch_size": 1})
    q8 = plugin.estimated_vram_mb(1, {"precision": "q8_0", "tag_batch_size": 1})
    wide = plugin.estimated_vram_mb(1, {"precision": "q4_k", "tag_batch_size": 8})
    assert joycaption._WEIGHTS["q4_k"].size_mb < q4 < q8
    assert wide > q4


@pytest.mark.parametrize("precision, in_ram_mb", [("q4_k", 281), ("q8_0", 532)])
def test_the_token_embeddings_count_only_where_the_gpu_works_in_ram(
    monkeypatch, precision, in_ram_mb
):
    """llama.cpp keeps them in RAM beside a card, so they take no VRAM there."""
    plugin = joycaption.JoyCaptionPlugin()
    asked = {"precision": precision, "tag_batch_size": 1}
    monkeypatch.setattr(joycaption, "is_apple_silicon", lambda: False)
    on_a_card = plugin.estimated_vram_mb(1, asked)
    monkeypatch.setattr(joycaption, "is_apple_silicon", lambda: True)

    assert plugin.estimated_vram_mb(1, asked) - on_a_card == in_ram_mb


@pytest.mark.parametrize(
    "card_mb, limit_gb, precision, asked, slots",
    [
        (8188, 6, "q4_k", 4, 1),
        # The default limit of a 12 GB card, then more.
        (12281, 6, "q4_k", 4, 1),
        (12281, 8, "q4_k", 4, 4),
        (12281, 10, "q8_0", 4, 4),
        (12281, 10, "q8_0", 5, 1),
        # A card that is not measured, such as an AMD one, has no enforced limit.
        (None, 6, "q4_k", 4, 4),
    ],
)
def test_the_vram_limit_decides_how_many_pictures_are_tagged_at_once(
    monkeypatch, card_mb, limit_gb, precision, asked, slots
):
    """Four at once are over the default limit of a 12 GB card, one is not. The
    arbiter has read no card yet, as when the first batch loads its model."""
    monkeypatch.setattr(arbiter_fakes, "TOTAL", card_mb or 0)
    arb, _, _ = arbiter_fakes.make(measurable=card_mb is not None, thread=False)
    arb.set_pixlstash_cap_gb(limit_gb)
    monkeypatch.setattr(arbiter_module, "_arbiter", arb)

    parameters = {"precision": precision, "tag_batch_size": asked}
    assert joycaption._tag_batch_size(parameters) == slots
    if asked == 4:
        assert joycaption._tag_batch_size({"precision": precision}) == slots


def test_needs_download_asks_about_the_chosen_file(monkeypatch):
    asked = []
    monkeypatch.setattr(
        joycaption, "_cached_gguf", lambda files: asked.extend(files) or None
    )
    assert joycaption.JoyCaptionPlugin().needs_download({"precision": "int8"})
    assert [f.filename for f in asked] == [
        joycaption._WEIGHTS["q8_0"].filename,
        joycaption._PROJECTOR.filename,
    ]


def _cached(tmp_path, body: bytes):
    """A file as the Hub cache keeps it: a link in a snapshot to a blob."""
    blob = tmp_path / "blobs" / "abc"
    blob.parent.mkdir(exist_ok=True)
    blob.write_bytes(body)
    link = tmp_path / "snapshots" / "model.gguf"
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(blob)
    return link, blob


def _pinned(body: bytes, size=None):
    return joycaption.GgufFile(
        "test/repo",
        "test-revision",
        "model.gguf",
        hashlib.sha256(body).hexdigest(),
        len(body) if size is None else size,
    )


@posix_only
@pytest.mark.parametrize("wrong", ["content", "size"])
def test_a_cached_file_that_is_not_the_pinned_one_is_deleted_blob_and_all(
    tmp_path, wrong
):
    """Deleting only the link would not help: the Hub client relinks the blob it
    still has instead of downloading it again."""
    link, blob = _cached(tmp_path, b"not the model")
    pinned = (
        _pinned(b"the model 123")
        if wrong == "content"
        else _pinned(b"not the model", size=99)
    )

    with pytest.raises(RuntimeError, match="not the pinned"):
        joycaption._verify(str(link), pinned)

    assert not os.path.lexists(link)
    assert not blob.exists()


@posix_only
def test_a_file_is_hashed_once_until_it_changes(tmp_path, monkeypatch):
    body = b"the model"
    link, blob = _cached(tmp_path, body)
    pinned = _pinned(body)
    hashed = []
    real_sha = joycaption._sha256_of
    monkeypatch.setattr(
        joycaption, "_sha256_of", lambda path: hashed.append(path) or real_sha(path)
    )

    joycaption._verify(str(link), pinned)
    joycaption._verify(str(link), pinned)
    assert len(hashed) == 1, "a checked file was hashed again"

    os.utime(blob, ns=(1, 1))
    joycaption._verify(str(link), pinned)
    assert len(hashed) == 2, "a file that changed was not hashed again"


def test_loading_checks_the_files_it_was_handed(monkeypatch):
    """Files already in the shared cache, from another tool, are checked too."""
    checked = []
    monkeypatch.setattr(
        joycaption,
        "hub_files_local_first",
        lambda repo, names, rev: [f"/cache/{repo}/{rev}/{name}" for name in names],
    )
    monkeypatch.setattr(
        joycaption, "_verify", lambda path, gguf: checked.append(gguf.filename)
    )
    paths = joycaption._verified_gguf(
        [joycaption._WEIGHTS["q8_0"], joycaption._PROJECTOR]
    )
    assert checked == [
        joycaption._WEIGHTS["q8_0"].filename,
        joycaption._PROJECTOR.filename,
    ]
    # The weights and the projector are in two repos.
    assert paths == [
        f"/cache/{joycaption.GGUF_REPO}/{joycaption.GGUF_REVISION}/"
        f"{joycaption._WEIGHTS['q8_0'].filename}",
        f"/cache/{joycaption.PROJECTOR_REPO}/{joycaption.PROJECTOR_REVISION}/"
        f"{joycaption._PROJECTOR.filename}",
    ]


def test_a_cached_model_is_looked_up_in_both_repos(tmp_path, monkeypatch):
    cached = tmp_path / "cached.gguf"
    cached.touch()
    present = {
        (gguf.repo, gguf.filename, gguf.revision)
        for gguf in (joycaption._WEIGHTS["q4_k"], joycaption._PROJECTOR)
    }
    monkeypatch.setattr(
        "huggingface_hub.try_to_load_from_cache",
        lambda repo, name, revision: (
            str(cached) if (repo, name, revision) in present else None
        ),
    )
    plugin = joycaption.JoyCaptionPlugin()
    assert not plugin.needs_download({"precision": "q4_k"})
    assert plugin.needs_download({"precision": "q8_0"})


def test_the_model_artifact_is_both_repos(monkeypatch):
    """One entry to the user, so its size and its deletion cover both."""

    def _repo(repo_id, commit, size):
        return SimpleNamespace(
            repo_id=repo_id,
            size_on_disk=size,
            revisions=[SimpleNamespace(commit_hash=commit)],
        )

    deleted = []

    def _delete_revisions(*commits):
        return SimpleNamespace(execute=lambda: deleted.extend(commits))

    cache = SimpleNamespace(
        repos=[
            _repo(joycaption.GGUF_REPO, "weights", 5),
            _repo("someone/else", "other", 100),
            _repo(joycaption.PROJECTOR_REPO, "projector", 1),
        ],
        delete_revisions=_delete_revisions,
    )
    monkeypatch.setattr("huggingface_hub.scan_cache_dir", lambda: cache)
    plugin = joycaption.JoyCaptionPlugin()

    artifacts = plugin.list_downloaded_artifacts()
    assert [(a["name"], a["size_bytes"]) for a in artifacts] == [("base", 6)]

    plugin.delete_artifact("base")
    assert deleted == ["weights", "projector"]


def test_the_engine_artifact_can_be_found_by_the_delete_route(monkeypatch):
    """The route matches artifacts on "name"."""
    os.makedirs(os.path.join(llama_server.engine_root(), "b1-linux-x64-cpu"))
    monkeypatch.setattr(
        "huggingface_hub.scan_cache_dir", lambda: SimpleNamespace(repos=[])
    )
    artifacts = joycaption.JoyCaptionPlugin().list_downloaded_artifacts()
    assert [a["name"] for a in artifacts] == ["engine"]


def _picture(tmp_path, name, color):
    path = tmp_path / name
    Image.new("RGB", (900, 600), color).save(path)
    return str(path)


def _joined_by_llama_server(content):
    """The one text llama-server makes of a message's parts for the template.

    A picture becomes a marker. A newline goes between two texts, and none
    next to a picture (``common_chat_msg::to_json_oaicompat``).
    """
    joined = ""
    after_picture = False
    for part in content:
        is_picture = part["type"] == "image_url"
        if joined and not is_picture and not after_picture:
            joined += "\n"
        joined += "<picture>" if is_picture else part["text"]
        after_picture = is_picture
    return joined


@posix_only
def test_joycaption_sends_the_picture_and_prompt_to_the_server(
    tmp_path, fake_binary, monkeypatch
):
    monkeypatch.setattr(llama_server, "install", lambda build: None)
    monkeypatch.setattr(llama_server, "server_binary", lambda build: str(fake_binary))
    asked = []
    monkeypatch.setattr(
        joycaption,
        "_verified_gguf",
        lambda files: (
            asked.extend(f.filename for f in files) or ["/m/model.gguf", "/m/proj.gguf"]
        ),
    )
    plugin = joycaption.JoyCaptionPlugin()
    plugin.setup("cpu")
    plugin.init({"precision": "q4_k"})
    try:
        path = str(tmp_path / "edges.png")
        edges = bytes(i % 256 for i in range(900 * 600))
        picture = Image.frombytes("L", (900, 600), edges).convert("RGB")
        picture.save(path)
        sent = json.loads(
            plugin.generate_descriptions(
                [path],
                {"description_prompt": "\n Describe\nit. ", "max_new_tokens": 40},
            )[path]
        )
        system, user = sent["messages"]
        assert system == {"role": "system", "content": joycaption._SYSTEM_PROMPT}
        # The model was trained with the picture between these two tokens.
        assert _joined_by_llama_server(user["content"]) == (
            "<|reserved_special_token_70|><picture><|reserved_special_token_71|>"
            "Describe\nit. "
        )
        url = user["content"][1]["image_url"]["url"]
        assert url.startswith("data:image/png;base64,")
        sent_image = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
        squashed = picture.resize((384, 384), Image.LANCZOS)
        assert sent_image.size == squashed.size
        assert sent_image.tobytes() == squashed.tobytes()
        assert sent["max_tokens"] == 40
        argv = _started(fake_binary)["argv"]
        assert argv[argv.index("--n-gpu-layers") + 1] == "0"
        assert argv[argv.index("--model") + 1] == "/m/model.gguf"
        template = _option(argv, "--chat-template")
        for text in (
            "{{- bos_token }}",
            "'<|start_header_id|>' + message['role'] + '<|end_header_id|>\\n\\n'",
            "'Cutting Knowledge Date: December 2023\\nToday Date: 26 July 2024\\n\\n'",
            "message['content'] + '<|eot_id|>'",
            "'<|start_header_id|>assistant<|end_header_id|>\\n\\n'",
        ):
            assert text in template
        assert "--chat-input-special" in argv
        # Loading checks the files, as a download does.
        assert asked == [
            joycaption._WEIGHTS["q4_k"].filename,
            joycaption._PROJECTOR.filename,
        ]
    finally:
        plugin.unload()
    assert not plugin.is_loaded()


class _Server:
    """A started server whose answers the test decides."""

    def __init__(self, answer):
        self.answer = answer
        self.running = True

    def is_running(self):
        return self.running

    def stop(self):
        self.running = False

    def chat(self, messages, options, timeout):
        return self.answer(self, messages, options)


def _loaded(answer):
    plugin = joycaption.JoyCaptionPlugin()
    plugin.setup("cuda")
    plugin.service._server = _Server(answer)
    plugin.service._model_device = "cuda"
    return plugin


def test_a_picture_the_server_refuses_gets_no_caption_and_the_rest_do(tmp_path):
    def answer(server, messages, options):
        if messages[1]["content"][-1]["text"].endswith("refuse"):
            raise LlamaServerError("llama-server answered 400")
        return "a caption"

    plugin = _loaded(answer)
    path = _picture(tmp_path, "a.png", "blue")
    assert plugin.generate_descriptions([path], {"description_prompt": "refuse"}) == {
        path: None
    }
    assert plugin.generate_descriptions([path], {"description_prompt": "go"}) == {
        path: "a caption"
    }


def test_a_server_that_died_fails_the_batch_instead_of_clearing_captions(tmp_path):
    """A None would clear the caption for good. A dead server says nothing about
    the picture, so the batch fails and the pictures are tried again later."""

    def answer(server, messages, options):
        server.running = False
        raise LlamaServerError("llama-server did not answer")

    paths = [_picture(tmp_path, f"{i}.png", "green") for i in range(3)]
    with pytest.raises(LlamaServerError):
        _loaded(answer).generate_descriptions(paths, {})
    with pytest.raises(LlamaServerError):
        _loaded(answer).tag_images(paths, {"tag_batch_size": 2})


def test_tags_come_back_for_the_right_pictures_in_a_parallel_batch(
    tmp_path,
):
    colors = {"red": (255, 0, 0), "green": (0, 128, 0), "blue": (0, 0, 255)}
    sizes = set()

    def answer(server, messages, options):
        url = messages[1]["content"][1]["image_url"]["url"]
        image = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
        sizes.add(image.size)
        name = next(n for n, rgb in colors.items() if image.getpixel((0, 0)) == rgb)
        # The slower first answers make the batch finish out of order.
        time.sleep({"red": 0.2, "green": 0.1, "blue": 0.0}[name])
        return f"{name}, 1girl"

    paths = {name: _picture(tmp_path, f"{name}.png", name) for name in colors}
    broken = str(tmp_path / "broken.png")
    with open(broken, "wb") as fh:
        fh.write(b"not a picture")

    results = _loaded(answer).tag_images(
        [paths["red"], broken, paths["green"], paths["blue"]], {"tag_batch_size": 3}
    )

    assert results[broken] == []
    for name, path in paths.items():
        assert [tag.tag for tag in results[path]] == [name, "1girl"]
    assert sizes == {(384, 384)}


def test_deleting_the_engine_stops_the_server_first(monkeypatch):
    order = []
    plugin = _loaded(lambda *a: "")
    monkeypatch.setattr(plugin.service, "unload", lambda: order.append("unload"))
    monkeypatch.setattr(llama_server, "remove_installs", lambda: order.append("remove"))

    plugin.delete_artifact("engine")

    assert order == ["unload", "remove"]
    with pytest.raises(ValueError):
        plugin.delete_artifact("weights")


def test_a_new_device_stops_the_old_server():
    plugin = _loaded(lambda *a: "")
    old = plugin.service._server
    plugin.setup("cpu")
    assert not old.running
    assert plugin.service._device == "cpu"


@pytest.mark.parametrize(
    "setting", [{"precision": "q8_0"}, {"precision": "q4_k", "slots": 4}]
)
def test_a_changed_setting_stops_the_old_server_before_the_new_one_starts(
    monkeypatch, setting
):
    """Both on the card at once would take twice the memory the batch asked for."""
    service = _loaded(lambda *a: "").service
    old = service._server
    running_at_start = []
    monkeypatch.setattr(
        service, "_init", lambda: running_at_start.append(old.is_running())
    )

    service.ensure_ready(**setting)

    assert running_at_start == [False]
    assert service._precision == setting["precision"]


def test_a_folder_cut_off_before_its_marker_is_installed_again(tmp_path, monkeypatch):
    """The marker is written last, so a folder without it may be missing files."""
    build = _fake_build(tmp_path, monkeypatch, _good_tarball(tmp_path))
    folder = llama_server.install_dir(build)
    os.makedirs(folder)
    with open(os.path.join(folder, "llama-server"), "w") as fh:
        fh.write("half")

    assert not llama_server.is_installed(build)
    llama_server.install(build)

    assert llama_server.is_installed(build)
    assert sorted(os.listdir(folder)) == [
        ".pixlstash-installed",
        "lib.so",
        "llama-server",
    ]


def test_the_download_route_fetches_the_files_the_saved_settings_ask_for(
    monkeypatch,
):
    """It used to ask with no parameters, so an owner who chose Q8_0 was told
    nothing was needed, or was given Q4_K."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from pixlstash.routes import taggers
    from pixlstash.server import API_V1_PREFIX

    calls = []
    downloaded = threading.Event()

    class _Plugin:
        def needs_download(self, parameters=None):
            calls.append(("needs_download", parameters))
            return True

        def download(self, parameters=None, progress_callback=None):
            calls.append(("download", parameters))
            downloaded.set()

    settings = {"plugins": {"joycaption": {"params": {"precision": "q8_0"}}}}
    manager = SimpleNamespace(
        get_plugin=lambda name: _Plugin() if name == "joycaption" else None,
        fill_defaults=lambda parsed: parsed,
    )
    monkeypatch.setattr(taggers, "get_tagger_plugin_manager", lambda: manager)
    stub_server = SimpleNamespace(
        auth=SimpleNamespace(
            ensure_secure_when_required=lambda request: None,
            get_user_for_request=lambda request: SimpleNamespace(
                tagger_settings=json.dumps(settings)
            ),
        )
    )
    app = FastAPI()
    # Mounted where the server mounts it; the test client adds the prefix.
    app.include_router(taggers.create_router(stub_server), prefix=API_V1_PREFIX)

    response = TestClient(app).post("/taggers/joycaption/download")

    assert response.status_code == 202, response.text
    assert downloaded.wait(5)
    assert calls == [
        ("needs_download", {"precision": "q8_0"}),
        ("download", {"precision": "q8_0"}),
    ]
