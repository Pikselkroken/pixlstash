"""Stage 2: fetch metadata and model cards for every built-in and candidate.

For each Hugging Face repo: one API call (release date, licence, file sizes,
parameter count) and one model-card fetch (for the published scores). For the
built-ins that do not live on Hugging Face, one GitHub API call each. Requests
are spaced PAUSE_S apart. Everything lands in a cache directory (the raw data,
which stays out of the round); build_table.py reads it.

Run: python fetch.py <cache_dir>
"""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import time
import urllib.error
import urllib.request

from models import BUILTINS, CANDIDATES, GITHUB

PAUSE_S = 4.0
UA = {"User-Agent": "pixlstash-research/1"}


def get(url: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


def safe(name: str) -> str:
    return name.replace("/", "__")


def main(cache: pathlib.Path) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    repos = sorted({b["repo"] for b in BUILTINS if b.get("repo")}
                   | {c["repo"] for c in CANDIDATES})
    jobs = []
    for r in repos:
        jobs.append((f"https://huggingface.co/api/models/{r}?blobs=true", cache / f"{safe(r)}.api.json"))
        jobs.append((f"https://huggingface.co/{r}/raw/main/README.md", cache / f"{safe(r)}.README.md"))
    for key, path in GITHUB.items():
        jobs.append((f"https://api.github.com/{path}", cache / f"gh__{key}.json"))
    todo = [(u, p) for u, p in jobs
            if not p.exists() and not p.with_suffix(p.suffix + ".missing").exists()]
    print(f"{len(jobs)} requests, {len(todo)} not cached, ~{len(todo) * PAUSE_S / 60:.1f} min")
    for i, (url, path) in enumerate(todo):
        if i:
            time.sleep(PAUSE_S)
        status, body = get(url)
        if status == 429:  # rate-limited: back off once, hard, then retry
            print("429, backing off 60 s")
            time.sleep(60)
            status, body = get(url)
        if status != 200:
            print(f"{status} {url}")
            path.with_suffix(path.suffix + ".missing").write_text(str(status))
            continue
        path.write_bytes(body)
    print("done")


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]))
