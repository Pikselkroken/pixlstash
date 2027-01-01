"""Unit tests for the desktop-runtime build script.

These cover the SHA256 verification added to ``fetch_standalone_python`` so a
truncated / redirect-HTML / tampered CPython tarball is rejected (and never
cached as valid) instead of failing confusingly later at ``tarfile.open``, how
the PixlStash wheel is installed, and which packages the runtime loads first.
No network is touched: the downloads and pip are stubbed.
"""

import hashlib
import importlib.util
import io
import runpy
import site
import sys
import urllib.error
from pathlib import Path

import pytest

# The build script lives under scripts/ (not an installed package), so load it
# by path rather than importing pixlstash.*.
_SCRIPT = (
    Path(__file__).resolve().parent.parent / "scripts" / "build_desktop_runtime.py"
)
_spec = importlib.util.spec_from_file_location("build_desktop_runtime", _SCRIPT)
build_desktop_runtime = importlib.util.module_from_spec(_spec)
sys.modules["build_desktop_runtime"] = build_desktop_runtime
_spec.loader.exec_module(build_desktop_runtime)

TRIPLE = "x86_64-unknown-linux-gnu"


def _write_fake_archive(path: Path, body: bytes) -> str:
    path.write_bytes(body)
    return hashlib.sha256(body).hexdigest()


def test_download_rejected_on_sha256_mismatch(tmp_path, monkeypatch):
    """A downloaded body whose digest differs from the published one is refused."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    dest_dir = tmp_path / "out"
    dest_dir.mkdir()

    # The "published" checksum the script will compare against.
    monkeypatch.setattr(
        build_desktop_runtime,
        "fetch_expected_sha256",
        lambda triple: "0" * 64,
    )

    # Simulate a download that writes a body NOT matching the expected digest
    # (e.g. an HTML redirect page or a truncated tarball).
    def fake_download(url, dest):
        dest.write_bytes(b"<html>404 not found</html>")

    monkeypatch.setattr(build_desktop_runtime, "download", fake_download)

    with pytest.raises(SystemExit) as exc:
        build_desktop_runtime.fetch_standalone_python(TRIPLE, dest_dir, cache_dir)
    assert "SHA256 verification" in str(exc.value)

    # The bad body must NOT have been cached under the real asset name.
    cached = cache_dir / build_desktop_runtime.pbs_asset_name(TRIPLE)
    assert not cached.exists()
    # The temp .part file must be cleaned up too.
    assert not (cached.with_suffix(cached.suffix + ".part")).exists()


def test_poisoned_cache_is_dropped_and_redownloaded(tmp_path, monkeypatch):
    """A pre-existing cached file that no longer matches is dropped, not trusted."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    dest_dir = tmp_path / "out"
    dest_dir.mkdir()

    cached = cache_dir / build_desktop_runtime.pbs_asset_name(TRIPLE)
    _write_fake_archive(cached, b"poisoned-old-body")  # wrong digest on purpose

    good_body = b"the-only-trusted-bytes"
    expected = hashlib.sha256(good_body).hexdigest()
    monkeypatch.setattr(
        build_desktop_runtime, "fetch_expected_sha256", lambda triple: expected
    )

    downloaded = {"called": False}

    def fake_download(url, dest):
        downloaded["called"] = True
        dest.write_bytes(good_body)

    monkeypatch.setattr(build_desktop_runtime, "download", fake_download)

    # We only care that the mismatched cache was dropped and a fresh, verified
    # download happened; stub extraction to avoid needing a real tar (our fake
    # body is not a valid gzip tar).
    class _FakeTar:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extractall(self, dest):
            (Path(dest) / "python").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        build_desktop_runtime.tarfile, "open", lambda *a, **k: _FakeTar()
    )

    result = build_desktop_runtime.fetch_standalone_python(TRIPLE, dest_dir, cache_dir)

    assert downloaded["called"] is True
    assert result == dest_dir / "python"
    # The cache now holds the good, verified body.
    assert cached.read_bytes() == good_body


def test_published_checksum_is_read_from_the_release_sha256sums(monkeypatch):
    """Releases publish one SHA256SUMS file, not a checksum file per asset."""
    name = build_desktop_runtime.pbs_asset_name(TRIPLE)
    stripped = name.replace("install_only", "install_only_stripped")
    sums = f"{'a' * 64}  {stripped}\n{'b' * 64}  {name}\n"

    def fake_urlopen(url):
        if url.endswith("/SHA256SUMS"):
            return io.BytesIO(sums.encode())
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)

    monkeypatch.setattr(build_desktop_runtime.urllib.request, "urlopen", fake_urlopen)

    assert build_desktop_runtime.fetch_expected_sha256(TRIPLE) == "b" * 64


def test_wheel_install_takes_dependencies_from_pypi_and_keeps_torch(
    tmp_path, monkeypatch
):
    """The PyTorch index lags PyPI on torch's dependencies, so the wheel install
    re-resolves them all (eager) while holding torch to the build just installed."""
    calls = []
    monkeypatch.setattr(
        build_desktop_runtime,
        "pip_install",
        lambda py, args, cache_dir: calls.append(args),
    )
    versions = {"torch": "2.15.0+cpu", "torchvision": "0.29.2+cpu"}
    monkeypatch.setattr(
        build_desktop_runtime, "installed_version", lambda py, d: versions[d]
    )
    wheel = tmp_path / "pixlstash-0-py3-none-any.whl"

    build_desktop_runtime.populate_env(Path("python"), wheel, "cpu", tmp_path)

    last = calls[-1]
    assert last[-1] == str(wheel)
    assert last[last.index("--upgrade-strategy") + 1] == "eager"
    pins = Path(last[last.index("-c") + 1]).read_text().split()
    assert pins == ["torch==2.15.0+cpu", "torchvision==0.29.2+cpu"]


@pytest.mark.parametrize("options", [[], ["--reuse-env"]], ids=["full", "reuse-env"])
@pytest.mark.parametrize("target_os, arch", [("linux", "x64"), ("win", "x64")])
def test_runtime_loads_its_own_packages_before_the_users(
    tmp_path, monkeypatch, target_os, arch, options
):
    """An old package in the user's folder must not replace a bundled one. The
    folder stays in use, because pip puts a plugin's packages there."""
    wheel = tmp_path / "pixlstash-0-py3-none-any.whl"
    wheel.touch()
    out = tmp_path / "out"
    stdlib = out / "python" / ("Lib" if target_os == "win" else "lib/python3.12")
    stdlib.mkdir(parents=True)
    for step in ("pip_install", "populate_env", "strip_env", "installed_version"):
        monkeypatch.setattr(build_desktop_runtime, step, lambda *args: "0")
    monkeypatch.setattr(
        build_desktop_runtime,
        "fetch_standalone_python",
        lambda *args: stdlib.mkdir(parents=True) or out / "python",
    )
    start_files = []
    monkeypatch.setattr(
        build_desktop_runtime,
        "compile_bytecode",
        lambda *args: start_files.extend(stdlib.glob("sitecustomize.py")),
    )
    command = ["build", "--os", target_os, "--arch", arch, "--accel", "cpu"]
    command += ["--wheel", str(wheel), "--output-dir", str(out), *options]
    monkeypatch.setattr(sys, "argv", command)
    build_desktop_runtime.main()
    assert start_files, "the start file must be there when the bytecode is built"

    overlay, user, linked, bundled = (
        str(tmp_path / name) for name in ("overlay", "user", "linked", "bundled")
    )
    monkeypatch.setattr(site, "getusersitepackages", lambda: user)
    monkeypatch.setattr(site, "getsitepackages", lambda: [bundled])
    # "linked" is a folder a .pth file in the user's folder added.
    monkeypatch.setattr(sys, "path", [overlay, str(stdlib), user, linked, bundled])
    runpy.run_path(str(start_files[0]))
    assert sys.path == [overlay, str(stdlib), bundled, user, linked]

    monkeypatch.setattr(sys, "path", [overlay, str(stdlib), bundled])
    runpy.run_path(str(start_files[0]))
    assert sys.path == [overlay, str(stdlib), bundled]
