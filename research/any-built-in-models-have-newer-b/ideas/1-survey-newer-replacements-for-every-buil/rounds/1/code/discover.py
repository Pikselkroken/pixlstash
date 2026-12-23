"""Stage 1: find candidate repo names on Hugging Face with a few paced searches.

Each query asks the Hub's model search for the most downloaded matches. The
result is a list of names to choose candidates from; it decides nothing.
Requests are spaced PAUSE_S apart so the Hub does not rate-limit us.

Run: python discover.py  ->  ../evidence/discovery.csv
"""

import csv
import json
import pathlib
import time
import urllib.parse
import urllib.request

PAUSE_S = 5.0
HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE.parent / "evidence" / "discovery.csv"

# (job the built-in does, search text, author filter or "")
QUERIES = [
    ("picture embedder (CLIP B/32)", "siglip2-base", "google"),
    ("picture embedder (CLIP B/32)", "MobileCLIP2", "apple"),
    ("picture embedder (CLIP B/32)", "PE-Core", "facebook"),
    ("text embedder (MiniLM)", "embed", "Snowflake"),
    ("text embedder (MiniLM)", "granite-embedding-small", "ibm-granite"),
    ("booru tagger (WD ConvNeXt v3)", "tagger", "SmilingWolf"),
    ("booru tagger (WD ConvNeXt v3)", "tagger", "pixai-labs"),
    ("booru tagger (WD ConvNeXt v3)", "camie-tagger", ""),
    ("small captioner (Florence-2)", "SmolVLM", "HuggingFaceTB"),
    ("small captioner (Florence-2)", "LFM2-VL", "LiquidAI"),
    ("small captioner (Florence-2)", "Qwen3-VL", "Qwen"),
    ("captioner (JoyCaption)", "joycaption", ""),
    ("captioner (JoyCaption)", "", "fancyfeast"),
    ("aesthetic head", "aesthetic", ""),
    ("face detect/recognise (InsightFace)", "face", "deepghs"),
    ("face detect/recognise (InsightFace)", "cvlface", "minchul"),
    ("face parser (BiSeNet)", "face-parsing", ""),
    ("scene segmenter (SegFormer-B5 ADE)", "ade20k_semantic_eomt", "tue-mps"),
    ("clothes segmenter (SegFormer-B3)", "clothes", ""),
    ("relative depth (Depth Anything V2 S)", "DA3", "depth-anything"),
    ("metric depth (Depth Pro)", "moge", "Ruicheng"),
    ("pose (RTMW)", "pose", "usyd-community"),
    ("pose (RTMW)", "sapiens-pose", "facebook"),
]


def search(text: str, author: str) -> list[dict]:
    params = {"sort": "downloads", "direction": "-1", "limit": "8"}
    if text:
        params["search"] = text
    if author:
        params["author"] = author
    url = "https://huggingface.co/api/models?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "pixlstash-research/1"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for i, (job, text, author) in enumerate(QUERIES):
        if i:
            time.sleep(PAUSE_S)
        try:
            hits = search(text, author)
        except Exception as exc:  # report and carry on; one failed query is a gap, not a crash
            print(f"FAILED {text!r}/{author!r}: {exc}")
            rows.append([job, text, author, "", "", "", f"error: {exc}"])
            continue
        for h in hits:
            rows.append([job, text, author, h.get("id"), h.get("createdAt", "")[:10],
                         h.get("downloads", ""), ""])
        print(f"{job:40s} {text or '*'}/{author or '*'}: {[h.get('id') for h in hits]}")
    with OUT.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["job", "query", "author", "repo", "created", "downloads_30d", "error"])
        w.writerows(rows)


if __name__ == "__main__":
    main()
