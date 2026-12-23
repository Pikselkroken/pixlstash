"""Build the C and C++ libraries libpixlstash links for HEIC, HEIF and AVIF.

The backend opens these formats with pillow-heif (HEIC and HEIF) and with
Pillow's own AVIF plugin. To give the same pixels, the crate links the same
libraries at the same versions, built with the same options:

- libheif 1.23.7 with libde265 1.1.3, as pillow-heif 1.9.0 builds them
  (``libheif/build_libs.py`` in its sdist). No other codec, so libheif
  refuses an AV1 or JPEG item exactly as pillow-heif does.
- libavif 1.4.2 with dav1d 1.5.3 and libyuv at libavif's pinned commit, as
  Pillow 13.0.0 builds them (``wheels-dependencies.sh``). libyuv does the
  YUV to RGB step; without it the pixels differ.

The libraries are built static, with hidden symbols, into one prefix, with
``avif_shim.c``, which makes the calls Pillow's ``_avif.c`` makes. The crate's
``build.rs`` links them from that prefix when the ``native`` feature is on.

Every source is pinned: a tarball by SHA-256, a git checkout by its full
commit id, which git checks. Nothing unpinned is fetched: libavif's own
``LOCAL`` fetches find their sources in place already.

Usage::

    python libpixlstash/native/build.py [--prefix DIR] [--work DIR] [--jobs N]

The prefix defaults to ``libpixlstash/target/native``, where ``build.rs``
looks; ``LIBPIXLSTASH_NATIVE`` points ``build.rs`` elsewhere. Needs cmake,
ninja, meson, nasm (x86-64) and a C and C++ compiler: on Windows, MSVC's,
from a shell where ``vcvars64.bat`` has run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CRATE = HERE.parent

TARBALLS = {
    "libde265": (
        "https://github.com/strukturag/libde265/releases/download/v1.1.3/libde265-1.1.3.tar.gz",
        "554228bd17788c99a7e63b37ab5634722190e6e2bf60c1dcb01cef328e133905",
    ),
    "libheif": (
        "https://github.com/strukturag/libheif/releases/download/v1.23.7/libheif-1.23.7.tar.gz",
        "f7483e818503ea6224c8863e4a56ac02c7089021a98472c811c12aa19faf2475",
    ),
}

# (repository, full commit id). The tag each commit carries is in the comment.
CHECKOUTS = {
    # v1.4.2
    "libavif": (
        "https://github.com/AOMediaCodec/libavif",
        "c5240fc79fe5c2407e10afd35f5505ef6333ea49",
    ),
    # 1.5.3, the build Pillow 13.0.0's wheels report. GitHub's mirror of
    # code.videolan.org; the commit id is the same.
    "dav1d": (
        "https://github.com/videolan/dav1d",
        "b546257f770768b2c88258c533da38b91a06f737",
    ),
    # AVIF_LIBYUV_TAG in libavif 1.4.2's cmake/Modules/LocalLibyuv.cmake.
    "libyuv": (
        "https://chromium.googlesource.com/libyuv/libyuv",
        "644251f252a84bf8ce91ff0aca86a9b16b069ab8",
    ),
}

# pillow-heif 1.9.0's libheif options, less the encoder (x265), which a
# decoder does not need. Every codec libheif would pick up from the build
# machine is named off, so what is installed there cannot change the build.
LIBHEIF_OPTIONS = [
    "-DWITH_X264=OFF",
    "-DWITH_X264_PLUGIN=OFF",
    "-DWITH_VVDEC=OFF",
    "-DWITH_VVDEC_PLUGIN=OFF",
    "-DWITH_VVENC=OFF",
    "-DWITH_VVENC_PLUGIN=OFF",
    "-DWITH_UVG266=OFF",
    "-DWITH_UVG266_PLUGIN=OFF",
    "-DWITH_FFMPEG_DECODER=OFF",
    "-DWITH_FFMPEG_DECODER_PLUGIN=OFF",
    "-DWITH_WEBCODECS=OFF",
    "-DWITH_UNCOMPRESSED_CODEC=OFF",
    "-DWITH_OPENJPH_DECODER=OFF",
    "-DWITH_OPENJPH_ENCODER=OFF",
    "-DWITH_OpenH264_DECODER=OFF",
    "-DWITH_OpenH264_ENCODER=OFF",
    "-DWITH_HEADER_COMPRESSION=OFF",
    "-DWITH_LIBDE265=ON",
    "-DWITH_LIBDE265_PLUGIN=OFF",
    "-DWITH_X265=OFF",
    "-DWITH_X265_PLUGIN=OFF",
    "-DWITH_AOM_DECODER=OFF",
    "-DWITH_AOM_DECODER_PLUGIN=OFF",
    "-DWITH_AOM_ENCODER=OFF",
    "-DWITH_AOM_ENCODER_PLUGIN=OFF",
    "-DWITH_RAV1E=OFF",
    "-DWITH_RAV1E_PLUGIN=OFF",
    "-DWITH_DAV1D=OFF",
    "-DWITH_DAV1D_PLUGIN=OFF",
    "-DWITH_SvtEnc=OFF",
    "-DWITH_SvtEnc_PLUGIN=OFF",
    "-DWITH_KVAZAAR=OFF",
    "-DWITH_KVAZAAR_PLUGIN=OFF",
    "-DWITH_JPEG_DECODER=OFF",
    "-DWITH_JPEG_ENCODER=OFF",
    "-DWITH_OpenJPEG_DECODER=OFF",
    "-DWITH_OpenJPEG_ENCODER=OFF",
    "-DENABLE_PLUGIN_LOADING=OFF",
    "-DWITH_LIBSHARPYUV=OFF",
    "-DWITH_EXAMPLES=OFF",
    "-DWITH_EXAMPLE_HEIF_VIEW=OFF",
    "-DWITH_GDK_PIXBUF=OFF",
    "-DBUILD_TESTING=OFF",
    "-DCMAKE_DISABLE_FIND_PACKAGE_JPEG=ON",
    "-DCMAKE_DISABLE_FIND_PACKAGE_PNG=ON",
]

# Pillow 13.0.0's libavif options for decoding. Its encoder (aom) and
# libsharpyuv only make AVIF files, so they are left out. Pillow also uses
# link-time optimisation, which a static library for Rust's linker cannot.
LIBAVIF_OPTIONS = [
    "-DAVIF_CODEC_DAV1D=LOCAL",
    "-DAVIF_LIBYUV=LOCAL",
    "-DAVIF_CODEC_AOM=OFF",
    "-DAVIF_LIBSHARPYUV=OFF",
    "-DAVIF_BUILD_APPS=OFF",
    "-DAVIF_BUILD_TESTS=OFF",
    "-DCMAKE_BUILD_TYPE=MinSizeRel",
]

# Every static library linked, in link order. ``build.rs`` reads this list
# from ``link.txt`` in the prefix.
LINK_ORDER = ["pixlstash_native", "heif", "de265", "avif", "yuv", "dav1d"]


# On Windows a header marks its functions as imported from a DLL unless told
# the library is static. libheif reads libde265's header, and the shim
# libavif's, so every build gets the defines. CMake adds CFLAGS and CXXFLAGS
# to its own flags; it does not replace them.
WINDOWS_STATIC_DEFINES = "/DLIBDE265_STATIC_BUILD /DLIBHEIF_STATIC_BUILD"


def _build_env() -> dict[str, str]:
    env = dict(os.environ)
    if sys.platform == "win32":
        for name in ("CFLAGS", "CXXFLAGS"):
            env[name] = f"{env.get(name, '')} {WINDOWS_STATIC_DEFINES}".strip()
    return env


def _run(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
    print("+", " ".join(args), flush=True)
    subprocess.run(args, cwd=cwd, check=True, env=env)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _extract(tar: tarfile.TarFile, target: Path) -> None:
    """Extract a tarball, refusing links and paths outside ``target``.

    Python 3.11.4 and 3.12 do this with the "data" filter. Earlier 3.11
    releases have no filter, so each member is checked here first, with
    the same rules.
    """
    if hasattr(tarfile, "data_filter"):
        tar.extractall(target, filter="data")
        return
    root = target.resolve()
    members = tar.getmembers()
    for member in members:
        if not (member.isfile() or member.isdir()):
            raise SystemExit(f"{tar.name}: refusing {member.name!r}, not a file")
        path = (root / member.name).resolve()
        if os.path.isabs(member.name) or not path.is_relative_to(root):
            raise SystemExit(f"{tar.name}: refusing {member.name!r}, outside")
        member.mode &= 0o755
    tar.extractall(target, members=members)


def _tarball(name: str, downloads: Path, sources: Path) -> Path:
    url, sha256 = TARBALLS[name]
    archive = downloads / url.rsplit("/", 1)[1]
    if not archive.exists() or _sha256(archive) != sha256:
        partial = archive.with_suffix(".part")
        with (
            urllib.request.urlopen(url, timeout=120) as response,
            partial.open("wb") as out,
        ):
            shutil.copyfileobj(response, out)
        got = _sha256(partial)
        if got != sha256:
            partial.unlink()
            raise SystemExit(f"{url}: SHA-256 {got}, expected {sha256}")
        partial.replace(archive)
    target = sources / name
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        _extract(tar, target)
    (inner,) = target.iterdir()
    return inner


def _patch_dav1d_for_msvc(dav1d: Path) -> None:
    """Let MSVC's preprocessor read dav1d's stand-in ``stdatomic.h``.

    The header asks ``defined(__clang__) && __has_include_next(...)``, which
    is false for ``cl``. Current ``cl`` still rejects the undefined
    ``__has_include_next`` (C7780), so the test becomes ``0``: the same
    answer, for the only compiler this build uses on Windows.
    """
    header = dav1d / "include" / "compat" / "msvc" / "stdatomic.h"
    old = "#if defined(__clang__) && __has_include_next(<stdatomic.h>)"
    text = header.read_text()
    if text.count(old) != 1:
        raise SystemExit(f"{header}: the line to patch is not there once")
    header.write_text(text.replace(old, "#if 0 /* libpixlstash: cl, never clang-cl */"))


def _checkout(name: str, target: Path) -> Path:
    url, commit = CHECKOUTS[name]
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    _run(["git", "init", "-q"], target)
    _run(["git", "fetch", "-q", "--depth", "1", url, commit], target)
    _run(
        ["git", "-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"],
        target,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=target,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if head != commit:
        raise SystemExit(f"{url}: checked out {head}, expected {commit}")
    return target


def _cmake(
    source: Path, build: Path, prefix: Path, options: list[str], jobs: int
) -> None:
    if build.exists():
        shutil.rmtree(build)
    build.mkdir(parents=True)
    _run(
        [
            "cmake",
            str(source),
            "-G",
            "Ninja",
            f"-DCMAKE_INSTALL_PREFIX={prefix}",
            "-DCMAKE_INSTALL_LIBDIR=lib",
            f"-DCMAKE_PREFIX_PATH={prefix}",
            "-DBUILD_SHARED_LIBS=OFF",
            "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",
            "-DCMAKE_C_VISIBILITY_PRESET=hidden",
            "-DCMAKE_CXX_VISIBILITY_PRESET=hidden",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
            *options,
        ],
        build,
        _build_env(),
    )
    _run(["cmake", "--build", ".", "--parallel", str(jobs)], build, _build_env())
    _run(["cmake", "--install", "."], build)


def _copy_built(build: Path, prefix: Path, name: str) -> None:
    """Put a static library libavif built but did not install into the prefix."""
    found = [
        p for p in build.rglob(f"*{name}.a") if p.name in (f"lib{name}.a", f"{name}.a")
    ]
    found += [p for p in build.rglob(f"{name}.lib")]
    if not found:
        raise SystemExit(f"libavif's build made no static {name} library")
    shutil.copy2(found[0], prefix / "lib" / found[0].name)


def _msvc_names(prefix: Path) -> None:
    """Give each library the name Rust's MSVC linker looks for, ``NAME.lib``.

    CMake names some ``libNAME.lib``, and meson names dav1d ``libdav1d.a``
    even when MSVC's ``lib.exe`` made it. Either is the same COFF archive.
    """
    lib = prefix / "lib"
    for name in LINK_ORDER:
        wanted = lib / f"{name}.lib"
        if wanted.exists():
            continue
        for other in (f"lib{name}.lib", f"lib{name}.a"):
            if (lib / other).exists():
                shutil.copy2(lib / other, wanted)
                break
        else:
            raise SystemExit(f"no static {name} library in {lib}")


def _check_tools() -> None:
    """Stop at once, naming each missing tool, rather than partway through."""
    tools = ["cmake", "ninja", "meson", "git"]
    if platform.machine().lower() in ("x86_64", "amd64"):
        tools.append("nasm")  # dav1d's assembly; arm64 needs none
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        raise SystemExit(
            f"native/build.py needs {', '.join(missing)} on PATH. meson and "
            'ninja come from pip: pip install "meson==1.6.1" "ninja==1.13.0". '
            "cmake, git and nasm come from the system's package manager."
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--prefix", type=Path, default=CRATE / "target" / "native")
    parser.add_argument("--work", type=Path, default=CRATE / "target" / "native-build")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    args = parser.parse_args()
    _check_tools()
    prefix, work = args.prefix.resolve(), args.work.resolve()
    downloads, sources, builds = work / "downloads", work / "src", work / "build"
    for folder in (downloads, sources, builds):
        folder.mkdir(parents=True, exist_ok=True)
    if prefix.exists():
        # Only a folder this script made, or an empty one, is cleared: a
        # mistyped --prefix must not delete anything else.
        if any(prefix.iterdir()) and not (prefix / "native.json").is_file():
            raise SystemExit(
                f"{prefix} is not empty and was not made by build.py; "
                "give an empty or new folder as --prefix"
            )
        shutil.rmtree(prefix)
    (prefix / "lib").mkdir(parents=True)
    # The marker goes in first, so a run that stops part way leaves a
    # folder the next run may clear. The full record replaces it at the end.
    (prefix / "native.json").write_text('{"complete": false}\n')

    de265 = _tarball("libde265", downloads, sources)
    _cmake(
        de265,
        builds / "libde265",
        prefix,
        [
            "-DCMAKE_BUILD_TYPE=Release",
            "-DENABLE_SDL=OFF",
            "-DENABLE_DECODER=OFF",
            "-DENABLE_ENCODER=OFF",
        ],
        args.jobs,
    )
    heif = _tarball("libheif", downloads, sources)
    _cmake(
        heif,
        builds / "libheif",
        prefix,
        ["-DCMAKE_BUILD_TYPE=Release", *LIBHEIF_OPTIONS],
        args.jobs,
    )

    avif = _checkout("libavif", sources / "libavif")
    dav1d = _checkout("dav1d", avif / "ext" / "dav1d")
    if sys.platform == "win32":
        _patch_dav1d_for_msvc(dav1d)
    _checkout("libyuv", avif / "ext" / "libyuv")
    _cmake(avif, builds / "libavif", prefix, LIBAVIF_OPTIONS, args.jobs)
    for name in ("yuv", "dav1d"):
        if not any((prefix / "lib").glob(f"*{name}.*")):
            _copy_built(builds / "libavif", prefix, name)

    _cmake(HERE, builds / "shim", prefix, ["-DCMAKE_BUILD_TYPE=Release"], args.jobs)
    if sys.platform == "win32":
        _msvc_names(prefix)
    # Each library's own licence text, which a built wheel must carry.
    licences = prefix / "licenses"
    licences.mkdir()
    for name, text in {
        "libde265": de265 / "COPYING",
        "libheif": heif / "COPYING",
        "libavif": avif / "LICENSE",
        "dav1d": avif / "ext" / "dav1d" / "COPYING",
        "libyuv": avif / "ext" / "libyuv" / "LICENSE",
    }.items():
        shutil.copy2(text, licences / f"{name}.txt")
    # build.rs refuses a prefix whose shim, or whose pinned versions and
    # options, are not the ones in the tree.
    shutil.copy2(HERE / "avif_shim.c", prefix / "avif_shim.c")
    shutil.copy2(HERE / "build.py", prefix / "build.py")
    (prefix / "link.txt").write_text("\n".join(LINK_ORDER) + "\n")
    (prefix / "native.json").write_text(
        json.dumps(
            {"link": LINK_ORDER, "tarballs": TARBALLS, "checkouts": CHECKOUTS}, indent=2
        )
        + "\n"
    )
    print(f"native libraries in {prefix}", file=sys.stderr)


if __name__ == "__main__":
    main()
