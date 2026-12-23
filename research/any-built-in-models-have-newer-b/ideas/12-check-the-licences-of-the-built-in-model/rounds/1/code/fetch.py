"""Fetch every licence source in sources.py into a cache directory.

Requests are spaced PAUSE_S apart and cached, so a rerun only fetches what is
missing. A failed fetch is recorded as <key>.missing with its status. The cache
holds the raw documents and stays out of the round.

Run: python fetch.py <cache_dir>
"""

import pathlib
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from sources import SOURCES

PAUSE_S = 3.0
UA = {"User-Agent": "pixlstash-research/1"}


def get(url: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


def main(cache: pathlib.Path) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    todo = [(k, u) for k, u in SOURCES.items()
            if not (cache / f"{k}.txt").exists() and not (cache / f"{k}.missing").exists()]
    print(f"{len(SOURCES)} sources, {len(todo)} not cached")
    for i, (key, url) in enumerate(todo):
        if i:
            time.sleep(PAUSE_S)
        status, body = get(url)
        if status == 429:
            print("429, backing off 60 s")
            time.sleep(60)
            status, body = get(url)
        if status != 200:
            print(f"{status} {key} {url}")
            (cache / f"{key}.missing").write_text(f"{status} {url}\n")
            continue
        (cache / f"{key}.txt").write_bytes(body)
    print("done")


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]))
