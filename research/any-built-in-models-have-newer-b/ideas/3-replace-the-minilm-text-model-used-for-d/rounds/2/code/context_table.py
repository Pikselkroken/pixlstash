"""Join round 1's search results with each model's input limit.

Round 2 answers the objection that the picture text must hold the whole
context (description, character names, ComfyUI prompt, model and LoRA names),
so 128 tokens is too few. No new search run: this reads round 1's evidence,
each model's config from the Hugging Face cache, and the token length of the
demo-library descriptions.

Usage:
    HF_HUB_OFFLINE=1 python context_table.py --fixture-db <read-only copy of
        test-data/images/vault.db> --round1 <round 1 evidence dir> --out <evidence dir>
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import statistics
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from huggingface_hub import hf_hub_download  # noqa: E402
from transformers import AutoTokenizer  # noqa: E402

# What each model was trained on, from its model card. MiniLM's sentence
# training used 128-token inputs; the others were trained at their full limit.
TRAINED_TOKENS = {
    "sentence-transformers/all-MiniLM-L6-v2": 128,
    "sentence-transformers/all-MiniLM-L12-v2": 128,
}
MINILM_REV = "c9745ed1d9f207416be6d2e6f8de32d1f16199bf"


def limits(repo: str) -> dict:
    rev = MINILM_REV if repo.endswith("all-MiniLM-L6-v2") else None
    cfg = json.load(open(hf_hub_download(repo, "config.json", revision=rev)))
    try:
        st = json.load(open(hf_hub_download(
            repo, "sentence_bert_config.json", revision=rev)))
        loaded = st.get("max_seq_length")
    except Exception as exc:  # mxbai-xsmall ships no such file
        print(f"{repo}: no sentence_bert_config.json ({exc.__class__.__name__})")
        loaded = None
    positions = cfg.get("max_position_embeddings")
    if cfg.get("model_type") == "roberta":
        positions -= 2  # RoBERTa reserves two positions for padding
    return {
        "layers": cfg.get("num_hidden_layers"),
        "positions": positions,
        "loaded_limit": loaded or positions,
        "trained_tokens": TRAINED_TOKENS.get(repo, positions),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture-db", type=Path, required=True)
    ap.add_argument("--round1", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    con = sqlite3.connect(f"file:{args.fixture_db}?immutable=1", uri=True)
    descs = [d.lower() for (d,) in con.execute(
        "select description from picture where description is not null")]
    con.close()

    models = {r["model"]: r for r in csv.DictReader(open(args.round1 / "models.csv"))}
    summary = {
        r["model"]: r for r in csv.DictReader(open(args.round1 / "summary.csv"))
        if r["mode"] == "prompted"
    }

    rows = []
    for name, m in models.items():
        if m.get("error") or "ref" in name:
            continue
        lim = limits(m["repo"])
        tok = AutoTokenizer.from_pretrained(
            m["repo"], revision=MINILM_REV if "L6" in m["repo"] else None)
        lens = [len(tok(d)["input_ids"]) for d in descs]
        s = summary[name]
        rows.append({
            "model": name, "licence": m["licence"], "params_m": m["params_m"],
            "layers": lim["layers"], "trained_tokens": lim["trained_tokens"],
            "loaded_limit": lim["loaded_limit"], "position_limit": lim["positions"],
            "desc_tokens_median": statistics.median(lens),
            "desc_tokens_max": max(lens),
            "room_after_longest_desc": lim["trained_tokens"] - max(lens),
            "top1_of_58": s["fixture all (58) top1"],
            "top5_of_58": s["fixture all (58) top5"],
            "query_ms_cpu": m["query_ms_cpu"], "doc_ms_mps": m["doc_ms_mps"],
            "needs_query_prompt": "yes" if s["model"] in {
                r["model"] for r in csv.DictReader(open(args.round1 / "summary.csv"))
                if r["mode"] == "no prompt"} else "no",
        })

    with open(args.out / "context_candidates.csv", "w", newline="",
              encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    # Plot: tokens each model reads well, with a description's share marked.
    rows.sort(key=lambda r: (r["trained_tokens"], -float(r["query_ms_cpu"])))
    fig, ax = plt.subplots(figsize=(9, 4.8))
    y = range(len(rows))
    cap = 600
    ax.barh(list(y), [min(r["trained_tokens"], cap) for r in rows],
            color=["#c0392b" if "current" in r["model"] else "#2f5d8a"
                   for r in rows], alpha=0.85)
    desc = rows[0]["desc_tokens_max"]
    ax.axvline(desc, color="black", lw=1, ls="--")
    ax.text(desc + 4, len(rows) - 0.6, f"longest description\n({desc} tokens)",
            fontsize=7, va="top")
    ax.axvline(512, color="grey", lw=0.8, ls=":")
    ax.set_yticks(list(y))
    ax.set_yticklabels([
        f"{r['model']}  [{r['top1_of_58']}/58, {float(r['query_ms_cpu']):.0f} ms]"
        + ("  (4096)" if r["trained_tokens"] > cap else "")
        for r in rows], fontsize=8)
    ax.set_xlim(0, cap)
    ax.set_xlabel("tokens the model was trained to read (bar cut at 600)")
    ax.set_title("Room for prompt and LoRA names after the description\n"
                 "[right description first out of 58, CPU ms per query]")
    fig.tight_layout()
    fig.savefig(args.out / "context_room.png", dpi=130)
    plt.close(fig)
    for r in rows:
        print(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
