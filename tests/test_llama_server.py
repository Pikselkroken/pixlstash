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
import time
import zipfile

import psutil
import pytest
import requests
from PIL import Image

from pixlstash.tagger_plugins import joycaption, llama_server
from pixlstash.tagger_plugins.llama_server import (
    Archive,
    LlamaBuild,
    LlamaServer,
    LlamaServerError,
)

posix_only = pytest.mark.skipif(
    os.name == "nt", reason="the stand-in server is a script run by its shebang"
)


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


@pytest.mark.parametrize("name", ["../evil.dll", "C:/evil.dll", "a\\..\\evil.dll"])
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
    monkeypatch.setattr(
        llama_server, "builtin_model_dir", lambda: str(tmp_path / "models")
    )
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
    assert os.listdir(tmp_path / "models" / "llama.cpp") == []


def test_an_archive_without_the_server_installs_nothing(tmp_path, monkeypatch):
    path = _tar(tmp_path / "x.tar.gz", [("llama-b1/lib.so", "file", "x")])
    with open(path, "rb") as fh:
        build = _fake_build(tmp_path, monkeypatch, fh.read())

    with pytest.raises(LlamaServerError, match="without llama-server"):
        llama_server.install(build)
    assert os.listdir(tmp_path / "models" / "llama.cpp") == []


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
    json.dump({{"argv": sys.argv, "llama_env": sorted(k for k in os.environ if k.startswith("LLAMA_"))}}, fh)
mode = open(os.path.join(here, "mode")).read().strip() if os.path.exists(os.path.join(here, "mode")) else "serve"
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
    )


def _started(binary):
    return json.loads((binary.parent / "started.json").read_text())


@posix_only
def test_the_server_listens_on_loopback_and_keeps_its_key_off_the_command_line(
    fake_binary, monkeypatch
):
    # A variable the user's shell might carry must not reach the child: it
    # would switch on what the command line leaves off.
    monkeypatch.setenv("LLAMA_ARG_TOOLS", "all")
    server = _server(fake_binary)
    try:
        server.start(timeout_s=30)
        started = _started(fake_binary)
        argv = started["argv"]
        assert argv[argv.index("--host") + 1] == "127.0.0.1"
        assert argv[argv.index("--ctx-size") + 1] == str(2 * 2048)
        assert "--no-webui" in argv
        assert not any(server._api_key in arg for arg in argv)
        assert started["llama_env"] == ["LLAMA_API_KEY"]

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


def test_the_header_names_the_repo_the_plugin_downloads():
    assert joycaption.JoyCaptionPlugin.models[0]["name"] == joycaption.GGUF_REPO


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
    assert options["min_p"] == 0.0
    assert "logit_bias" not in joycaption._sampling_options({})


def test_the_cpu_runs_one_picture_at_a_time_and_a_card_runs_a_batch():
    assert joycaption.JoyCaptionService("cpu")._slots_for(8) == 1
    assert joycaption.JoyCaptionService("cuda")._slots_for(8) == 8


def test_the_larger_file_and_more_slots_cost_more():
    plugin = joycaption.JoyCaptionPlugin()
    q4 = plugin.estimated_vram_mb(1, {"precision": "q4_k", "tag_batch_size": 1})
    q8 = plugin.estimated_vram_mb(1, {"precision": "q8_0", "tag_batch_size": 1})
    wide = plugin.estimated_vram_mb(1, {"precision": "q4_k", "tag_batch_size": 8})
    assert joycaption._BASE_VRAM_MB <= q4 < q8
    assert wide > q4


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


def test_a_download_that_does_not_match_its_pin_is_deleted(tmp_path, monkeypatch):
    bad = tmp_path / "model.gguf"
    bad.write_bytes(b"not the model")
    monkeypatch.setattr(
        joycaption,
        "hub_files_local_first",
        lambda repo, names, rev: [str(bad), str(bad)],
    )
    with pytest.raises(RuntimeError, match="not the pinned"):
        joycaption.JoyCaptionPlugin().download({"precision": "q4_k"})
    assert not bad.exists()


def _picture(tmp_path, name, color):
    path = tmp_path / name
    Image.new("RGB", (900, 600), color).save(path)
    return str(path)


@posix_only
def test_joycaption_sends_the_picture_and_prompt_to_the_server(
    tmp_path, fake_binary, monkeypatch
):
    monkeypatch.setattr(llama_server, "install", lambda build: None)
    monkeypatch.setattr(llama_server, "server_binary", lambda build: str(fake_binary))
    monkeypatch.setattr(
        joycaption, "_cached_gguf", lambda files: ["/m/model.gguf", "/m/proj.gguf"]
    )
    plugin = joycaption.JoyCaptionPlugin()
    plugin.setup("cpu")
    plugin.init({"precision": "q4_k"})
    try:
        path = _picture(tmp_path, "red.png", "red")
        sent = json.loads(
            plugin.generate_descriptions(
                [path], {"description_prompt": "Describe it.", "max_new_tokens": 40}
            )[path]
        )
        system, user = sent["messages"]
        assert system == {"role": "system", "content": joycaption._SYSTEM_PROMPT}
        image, text = user["content"]
        assert text == {"type": "text", "text": "Describe it."}
        url = image["image_url"]["url"]
        assert url.startswith("data:image/png;base64,")
        sent_image = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
        assert max(sent_image.size) == 640
        assert sent_image.getpixel((0, 0)) == (255, 0, 0)
        assert sent["max_tokens"] == 40
        argv = _started(fake_binary)["argv"]
        assert argv[argv.index("--n-gpu-layers") + 1] == "0"
        assert argv[argv.index("--model") + 1] == "/m/model.gguf"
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
        text = messages[1]["content"][1]["text"]
        if text == "refuse":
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


def test_tags_come_back_for_the_right_pictures_in_a_parallel_batch(tmp_path):
    colors = {"red": (255, 0, 0), "green": (0, 128, 0), "blue": (0, 0, 255)}

    def answer(server, messages, options):
        url = messages[1]["content"][0]["image_url"]["url"]
        image = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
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
