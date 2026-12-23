"""Are the "free" AuraFace pack's helper models InsightFace's own buffalo_l files?

The AuraFace repo ships five .onnx files and PixlStash downloads all of them
(allow_patterns=["*.onnx"]). Only glintr100.onnx is AuraFace's own recogniser.
This reads the central directory of InsightFace's official buffalo_l.zip with
HTTP range requests (no full download), downloads the four small AuraFace
files, and compares size and CRC-32 file by file. A match on both means the
same bytes, so the file is InsightFace's, under InsightFace's terms.

Run: python compare_packs.py <cache_dir> <out_csv>
"""

import csv
import io
import json
import pathlib
import struct
import sys
import time
import urllib.request
import zipfile
import zlib

BUFFALO_ZIP = "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip"
AURA_REV = "af6d057c9b0ec4071d4c49c80e3539258798b609"  # the revision PixlStash pins
AURA_FILE = "https://huggingface.co/fal/AuraFace-v1/resolve/{rev}/{name}"
AURA_FILES = ["scrfd_10g_bnkps.onnx", "genderage.onnx", "2d106det.onnx", "1k3d68.onnx", "glintr100.onnx"]
ROLE = {"scrfd_10g_bnkps.onnx": "face detector", "genderage.onnx": "gender and age",
        "2d106det.onnx": "2D landmarks (106)", "1k3d68.onnx": "3D landmarks (68)",
        "glintr100.onnx": "identity (AuraFace's own)"}
UA = {"User-Agent": "pixlstash-research/1"}
PAUSE_S = 3.0


def _open(url: str, headers: dict | None = None):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    return urllib.request.urlopen(req, timeout=120)


def zip_listing(url: str) -> dict[str, tuple[int, int]]:
    """{name: (size, crc32)} from the zip's central directory, read by range."""
    with _open(url, {"Range": "bytes=0-0"}) as r:
        total = int(r.headers["Content-Range"].split("/")[1])
    tail_len = 65536
    with _open(url, {"Range": f"bytes={total - tail_len}-{total - 1}"}) as r:
        tail = r.read()
    eocd = tail.rfind(b"PK\x05\x06")
    cd_size, cd_offset = struct.unpack("<II", tail[eocd + 12:eocd + 20])
    with _open(url, {"Range": f"bytes={cd_offset}-{cd_offset + cd_size - 1}"}) as r:
        cd = r.read()
    out, i = {}, 0
    while cd[i:i + 4] == b"PK\x01\x02":
        crc, _csize, usize = struct.unpack("<III", cd[i + 16:i + 28])
        nlen, elen, clen = struct.unpack("<HHH", cd[i + 28:i + 34])
        name = cd[i + 46:i + 46 + nlen].decode()
        out[pathlib.PurePosixPath(name).name] = (usize, crc)
        i += 46 + nlen + elen + clen
    return out


def file_crc(path: pathlib.Path) -> tuple[int, int]:
    crc, size = 0, 0
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            crc = zlib.crc32(chunk, crc)
            size += len(chunk)
    return size, crc & 0xFFFFFFFF


def main(cache: pathlib.Path, out_csv: pathlib.Path) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    listing = zip_listing(BUFFALO_ZIP)
    (cache / "buffalo_l_listing.json").write_text(json.dumps(listing, indent=1))
    by_crc = {v: k for k, v in listing.items()}
    rows = []
    for name in AURA_FILES:
        local = cache / f"auraface__{name}"
        if not local.exists():
            time.sleep(PAUSE_S)
            with _open(AURA_FILE.format(rev=AURA_REV, name=name)) as r:
                local.write_bytes(r.read())
        size, crc = file_crc(local)
        match = by_crc.get((size, crc), "")
        rows.append(dict(auraface_file=name, size_bytes=size, crc32=f"{crc:08x}",
                         identical_buffalo_l_file=match or "none",
                         role=ROLE[name]))
        print(rows[-1])
    with out_csv.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print("buffalo_l.zip holds:", {k: v[0] for k, v in listing.items()})


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]))
