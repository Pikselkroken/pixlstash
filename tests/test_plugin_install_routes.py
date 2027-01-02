"""Settings > Plugins: the catalogue and the one-click install (#3297).

The install runs pip and writes code the server imports, so the authz tests
come first and go both ways: a READ token and a remote owner are refused, a
local owner is let through. The rest checks what the GUI promises: only a
catalogue name installs, any package waits for agreement, and a second install
is refused while one runs.

pip is never run. ``_run_to_end`` in :mod:`pixlstash.plugin_install` is
replaced by a fake that writes a canned ``--report``, and the plugins
repository is a zip served through a patched ``requests.get``.
"""

from __future__ import annotations

import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from pixlstash import plugin_install
from pixlstash.server import Server
from pixlstash.services import plugin_install_service
from tests.network_vectors import LAN_IPV4
from tests.utils import authz_enforcing, bearer_client, mint_read_token, remote_host_ops

API = "/api/v1"
CATALOGUE = f"{API}/plugins/catalogue"
INSTALL = f"{API}/plugins/install"

FILTER = """
from typing import Any

from pixlstash.image_plugins.base import ImagePlugin


class Sepia(ImagePlugin):
    name = "sepia"
    display_name = "Sepia"
    author = "Ada <ada@example.com>"
    license = "MIT"

    def parameter_schema(self) -> list[dict[str, Any]]:
        return []

    def run(self, images, parameters, progress_callback=None, error_callback=None):
        return images
"""

CAPTIONER = """
from typing import Any

from pixlstash.tagger_plugins.base import TaggerPlugin


class Booru(TaggerPlugin):
    name = "booru"
    display_name = "Booru tagger"
    supports_descriptions = True

    def parameter_schema(self) -> list[dict[str, Any]]:
        return []

    def needs_download(self, parameters=None) -> bool:
        return False

    def init(self, parameters) -> None:
        pass

    def unload(self) -> None:
        pass

    def is_loaded(self) -> bool:
        return True
"""

_SHA = "0" * 64


class _FakeResponse:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc_info) -> None:
        pass

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start : start + chunk_size]


def _repository() -> bytes:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        root = "PixlStash-plugins-main/plugins"
        bundle.writestr(f"{root}/image/sepia/sepia.py", FILTER)
        bundle.writestr(f"{root}/image/sepia/requirements.txt", "torch\n")
        bundle.writestr(f"{root}/captioning/booru_plugin/__init__.py", CAPTIONER)
    return archive.getvalue()


@pytest.fixture(scope="module")
def env():
    """One real Server for the module, owner logged in, gate enforcing.

    ``trusted_proxies=["testclient"]`` lets a test set the caller's address
    with ``X-Forwarded-For``; without it the in-process peer is loopback.
    """
    tmp = tempfile.TemporaryDirectory()
    cfg = os.path.join(tmp.name, "server-config.json")
    with open(cfg, "w") as fh:
        json.dump({"port": 8000, "trusted_proxies": ["testclient"]}, fh)
    server = Server(cfg)
    server.__enter__()
    try:
        owner = TestClient(server.api, raise_server_exceptions=True)
        r = owner.post(
            f"{API}/login",
            json={"username": "owner", "password": "example-owner-password"},
        )
        assert r.status_code == 200, r.text
        token = mint_read_token(owner, "plugin-install-routes")
        with authz_enforcing(server):
            yield {"server": server, "owner": owner, "token": token}
    finally:
        server.__exit__(None, None, None)
        tmp.cleanup()


@pytest.fixture(autouse=True)
def sandbox(monkeypatch, tmp_path):
    """A scratch plugin folder, the fake repository, a fake pip, a fresh state."""
    monkeypatch.setattr(
        plugin_install, "user_data_dir", lambda _app: str(tmp_path / "data")
    )
    archive = _repository()
    monkeypatch.setattr(
        plugin_install.requests,
        "get",
        lambda url, timeout=None, stream=False: _FakeResponse(archive),
    )
    pip = {"report": [], "installed": {}, "calls": []}

    def fake_run(command, **kwargs):
        pip["calls"].append((command, kwargs))
        if "--report" in command:
            entries = [
                {
                    "metadata": {"name": name, "version": version},
                    "is_direct": False,
                    "download_info": {
                        "url": f"https://files.pythonhosted.org/{name}-{version}.whl",
                        "archive_info": {"hashes": {"sha256": _SHA}},
                    },
                }
                for name, version in pip["report"]
            ]
            Path(command[command.index("--report") + 1]).write_text(
                json.dumps({"install": entries}), encoding="utf-8"
            )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    def fake_version(name):
        if name in pip["installed"]:
            return pip["installed"][name]
        raise plugin_install.PackageNotFoundError(name)

    monkeypatch.setattr(plugin_install, "_run_to_end", fake_run)
    monkeypatch.setattr(plugin_install, "metadata_version", fake_version)
    with plugin_install_service._lock:
        plugin_install_service._state.clear()
        plugin_install_service._state["status"] = plugin_install_service.IDLE
        plugin_install_service._pending_restart.clear()
    yield pip
    # No thread may outlive the patches it runs under.
    _settled()


def _settled(timeout: float = 10.0) -> dict:
    """Wait for the background install to stop running and return its status."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = plugin_install_service.status()
        if status["status"] != plugin_install_service.RUNNING:
            return status
        time.sleep(0.02)
    raise AssertionError(f"the install never finished: {status}")


def _xff(ip):
    return {"X-Forwarded-For": ip}


def _installed(tmp_path, kind_dir, name) -> bool:
    """Whether *name* is in the user plugin folder, as a module or a package."""
    return any((tmp_path / "data" / kind_dir / "user").glob(f"{name}*"))


# ---- authz: refused --------------------------------------------------------


def test_a_read_token_cannot_install_or_read_the_install(env):
    reader = bearer_client(env["server"], env["token"])
    assert reader.post(INSTALL, json={"name": "sepia"}).status_code == 403
    assert reader.get(INSTALL).status_code == 403
    assert reader.get(CATALOGUE).status_code == 403
    # Nothing was started on the reader's behalf.
    assert plugin_install_service.status()["status"] == plugin_install_service.IDLE


def test_a_remote_owner_cannot_install_or_read_the_install(env):
    owner = env["owner"]
    with remote_host_ops(env["server"], False):
        r = owner.post(INSTALL, json={"name": "sepia"}, headers=_xff("8.8.8.8"))
        assert r.status_code == 403 and "restricted to local" in r.text, r.text
        assert "allow_remote_host_ops" in r.text
        r = owner.get(INSTALL, headers=_xff("8.8.8.8"))
        assert r.status_code == 403 and "restricted to local" in r.text, r.text
        # The catalogue still lists, and tells the pane it cannot install.
        r = owner.get(CATALOGUE, headers=_xff("8.8.8.8"))
        assert r.status_code == 200, r.text
        assert r.json()["can_install"] is False
    assert plugin_install_service.status()["status"] == plugin_install_service.IDLE


# ---- authz: allowed --------------------------------------------------------


def test_a_local_owner_installs_a_published_filter(env, tmp_path):
    owner = env["owner"]
    r = owner.get(CATALOGUE, headers=_xff(LAN_IPV4))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["can_install"] is True
    by_name = {entry["name"]: entry for entry in body["plugins"]}
    assert by_name["sepia"]["kind"] == "image"
    assert by_name["sepia"]["installed"] is False
    assert by_name["booru"]["kind"] == "captioning"

    r = owner.post(
        INSTALL, json={"name": "sepia", "skip_packages": True}, headers=_xff(LAN_IPV4)
    )
    assert r.status_code == 200, r.text
    status = _settled()
    assert status["status"] == "done", status
    assert status["packages_skipped"] is True
    # Image filters are rescanned on every list, so no restart.
    assert status["restart_required"] is False
    assert _installed(tmp_path, "image-plugins", "sepia")

    r = owner.get(INSTALL, headers=_xff(LAN_IPV4))
    assert r.status_code == 200 and r.json()["status"] == "done"
    installed = {
        e["name"]: e["installed"] for e in owner.get(CATALOGUE).json()["plugins"]
    }
    assert installed["sepia"] is True


def test_an_installed_plugin_is_not_installed_again(env, tmp_path):
    """The pane offers no --force, so the CLI's hint would mislead."""
    owner = env["owner"]
    for _attempt in range(2):
        r = owner.post(INSTALL, json={"name": "sepia", "skip_packages": True})
        assert r.status_code == 200, r.text
        status = _settled()
    assert status["status"] == "failed", status
    assert status["message"] == (
        f"{status['display_name']} is already installed. Check again to update "
        "the list."
    )


def test_a_captioning_plugin_waits_for_a_restart(env, tmp_path):
    r = env["owner"].post(INSTALL, json={"name": "booru"})
    assert r.status_code == 200, r.text
    status = _settled()
    assert status["status"] == "done", status
    assert status["restart_required"] is True
    assert status["pending_restart"] == ["Booru tagger"]
    assert _installed(tmp_path, "tagger-plugins", "booru")


# ---- only the catalogue ----------------------------------------------------


def test_only_a_published_name_installs(env, tmp_path):
    owner = env["owner"]
    # A path or a URL never reaches the installer.
    for name in ("/home/me/evil", "../sepia", "https://example.com/x.zip", "Sepia"):
        r = owner.post(INSTALL, json={"name": name})
        assert r.status_code == 422, (name, r.text)
    # Neither do the CLI's other sources.
    r = owner.post(INSTALL, json={"name": "sepia", "ref": "evil"})
    assert r.status_code == 422, r.text

    r = owner.post(INSTALL, json={"name": "not_published"})
    assert r.status_code == 200, r.text
    status = _settled()
    assert status["status"] == "failed"
    assert "has no plugin called 'not_published'" in status["message"]
    assert not _installed(tmp_path, "image-plugins", "not_published")


# ---- pip's answer ----------------------------------------------------------


def test_replacing_an_installed_package_waits_for_agreement(
    env, tmp_path, sandbox, monkeypatch
):
    monkeypatch.setenv("PIXLSTASH_DESKTOP_SESSION", "test-session-token")
    sandbox["report"] = [("torch", "9.9.0"), ("tinylib", "1.0")]
    sandbox["installed"] = {"torch": "2.8.0"}
    owner = env["owner"]

    owner.post(INSTALL, json={"name": "sepia"})
    status = _settled()
    assert status["status"] == "needs_confirmation", status
    assert [
        (c["name"], c["installed"], c["version"], c["moves"]) for c in status["changes"]
    ] == [("tinylib", None, "1.0", False), ("torch", "2.8.0", "9.9.0", True)]
    # Asked, not done: no plugin file and no pip install.
    assert not _installed(tmp_path, "image-plugins", "sepia")
    assert all("--report" in command for command, _ in sandbox["calls"])

    # Agreeing to only some of the packages is not agreement.
    keys = [c["key"] for c in status["changes"]]
    owner.post(INSTALL, json={"name": "sepia", "accept": keys[:1]})
    assert _settled()["status"] == "needs_confirmation"

    owner.post(INSTALL, json={"name": "sepia", "accept": keys})
    status = _settled()
    assert status["status"] == "done", status
    assert status["restart_required"] is True
    assert _installed(tmp_path, "image-plugins", "sepia")
    command, kwargs = sandbox["calls"][-1]
    assert "--no-deps" in command
    assert any(pin.startswith("torch @ ") for pin in command)
    # pip runs setup.py of what it fetches: it must not inherit the session.
    for _, kwargs in sandbox["calls"]:
        assert "PIXLSTASH_DESKTOP_SESSION" not in kwargs["env"]


def _agree(owner) -> dict:
    """Install sepia and agree to every package it lists."""
    owner.post(INSTALL, json={"name": "sepia"})
    asked = _settled()
    assert asked["status"] == "needs_confirmation", asked
    keys = [change["key"] for change in asked["changes"]]
    owner.post(INSTALL, json={"name": "sepia", "accept": keys})
    return _settled()


def test_a_new_package_waits_for_agreement(env, tmp_path, sandbox):
    """New by name is not new by content: this one writes the app's `cv2`."""
    sandbox["report"] = [("opencv-python-headless", "4.0")]
    env["owner"].post(INSTALL, json={"name": "sepia"})
    assert _settled()["status"] == "needs_confirmation"
    assert not _installed(tmp_path, "image-plugins", "sepia")
    assert all("--report" in command for command, _ in sandbox["calls"])

    status = _agree(env["owner"])
    assert status["status"] == "done", status
    assert "--no-deps" in sandbox["calls"][-1][0]


@pytest.mark.parametrize("in_use", [True, False])
def test_a_new_package_over_a_loaded_module_waits_for_a_restart(
    env, tmp_path, sandbox, monkeypatch, in_use
):
    """As `opencv-python-headless` does to `cv2`: new by name, so nothing moves,
    but the old module stays in memory."""
    sandbox["report"] = [("tinylib-headless", "1.0")]
    site = tmp_path / "site"
    module = site / "tinylib" / "__init__.py"
    module.parent.mkdir(parents=True)
    module.write_text("VERSION = 'old'\n")
    monkeypatch.syspath_prepend(str(site))
    if in_use:
        importlib.import_module("tinylib")
    fake_run = plugin_install._run_to_end

    def installing(command, **kwargs):
        if "--report" not in command:
            module.write_text("VERSION = 'new'\n")
            info = site / "tinylib_headless-1.0.dist-info"
            info.mkdir()
            (info / "METADATA").write_text("Name: tinylib-headless\nVersion: 1.0\n")
            (info / "RECORD").write_text("tinylib/__init__.py,,\n")
        return fake_run(command, **kwargs)

    monkeypatch.setattr(plugin_install, "_run_to_end", installing)
    try:
        status = _agree(env["owner"])
    finally:
        sys.modules.pop("tinylib", None)
    assert status["status"] == "done", status
    assert [change["moves"] for change in status["changes"]] == [False]
    assert status["restart_required"] is in_use
    assert status["pending_restart"] == (["Sepia"] if in_use else [])


def test_a_failed_package_install_can_be_retried(env, tmp_path, sandbox, monkeypatch):
    sandbox["report"] = [("tinylib", "1.0")]
    fake_run = plugin_install._run_to_end

    def failing_install(command, **kwargs):
        result = fake_run(command, **kwargs)
        if "--no-deps" in command:
            return subprocess.CompletedProcess(
                command, 1, stderr="Collecting tinylib\nERROR: No space left\n"
            )
        return result

    with monkeypatch.context() as broken:
        broken.setattr(plugin_install, "_run_to_end", failing_install)
        status = _agree(env["owner"])
    assert status["status"] == "failed", status
    assert status["plugin_installed"] is False
    assert "ERROR: No space left" in status["message"]
    assert not _installed(tmp_path, "image-plugins", "sepia")

    assert _agree(env["owner"])["status"] == "done"
    assert _installed(tmp_path, "image-plugins", "sepia")


def test_a_pip_that_hangs_ends_the_install(env, sandbox, monkeypatch):
    """Only one install runs at a time, so this one would block the rest."""
    sandbox["report"] = [("tinylib", "1.0")]
    fake_run = plugin_install._run_to_end

    def hanging(hangs):
        def run(command, **kwargs):
            if hangs in command:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return fake_run(command, **kwargs)

        return run

    with monkeypatch.context() as stuck:
        stuck.setattr(plugin_install, "_run_to_end", hanging("--report"))
        env["owner"].post(INSTALL, json={"name": "sepia"})
        status = _settled()
    assert status["status"] == "failed", status
    assert "did not finish" in status["message"]

    with monkeypatch.context() as stuck:
        stuck.setattr(plugin_install, "_run_to_end", hanging("--no-deps"))
        status = _agree(env["owner"])
    assert status["status"] == "failed", status
    assert "did not finish" in status["message"]


# ---- one at a time ---------------------------------------------------------


def test_a_second_install_is_refused_while_one_runs(env, monkeypatch):
    release = threading.Event()
    started = threading.Event()
    real_plan = plugin_install.plan_install

    def slow_plan(root, **kwargs):
        started.set()
        assert release.wait(10), "the test never released the install"
        return real_plan(root, **kwargs)

    monkeypatch.setattr(plugin_install, "plan_install", slow_plan)
    owner = env["owner"]
    try:
        assert owner.post(INSTALL, json={"name": "sepia"}).status_code == 200
        assert started.wait(10)
        r = owner.post(INSTALL, json={"name": "booru"})
        assert r.status_code == 409, r.text
        assert "Wait for it to finish" in r.json()["detail"]
    finally:
        release.set()
    assert _settled()["name"] == "sepia"
