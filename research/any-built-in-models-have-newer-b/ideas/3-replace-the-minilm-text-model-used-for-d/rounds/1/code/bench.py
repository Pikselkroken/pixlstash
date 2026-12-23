"""Benchmark small text embedders as a replacement for all-MiniLM-L6-v2.

Ranks picture descriptions for each query, the way PixlStash's description
search does (cosine between the query vector and each picture's text vector),
and records where the expected description lands.

Two query sets:

* ``regression``: the six queries in tests/regression/semantic_search_cpu.json.
  Their expected description is the recorded top hit. The corpus is those six
  descriptions plus every description in the demo-library fixture, as
  distractors.
* ``fixture``: queries/targets in queries_fixture.tsv, written by hand against
  the demo-library descriptions before any model was run.

Picture text is built as the app builds it (TextEmbeddingWorkflow.encode):
"A picture of <names>. " + description, joined with ". " and lower-cased.
Queries are lower-cased too.

Usage:
    python bench.py --fixture-db <read-only copy of test-data/images/vault.db>
        --regression <repo>/tests/regression/semantic_search_cpu.json
        --out <round>/evidence
"""

from __future__ import annotations

import argparse
import csv
import gc
import json
import os
import sqlite3
import statistics
import sys
import time
from pathlib import Path

import numpy as np
import torch
from huggingface_hub import snapshot_download
from sentence_transformers import SentenceTransformer

HERE = Path(__file__).resolve().parent
RETRIEVAL_PROMPT = "Represent this sentence for searching relevant passages: "

# name, repo, revision (None = latest), query prompt, document prompt, licence, release
MODELS = [
    ("all-MiniLM-L6-v2 (current)", "sentence-transformers/all-MiniLM-L6-v2",
     "c9745ed1d9f207416be6d2e6f8de32d1f16199bf", "", "", "Apache-2.0", "2021"),
    ("all-MiniLM-L12-v2", "sentence-transformers/all-MiniLM-L12-v2", None,
     "", "", "Apache-2.0", "2021"),
    ("snowflake-arctic-embed-xs", "Snowflake/snowflake-arctic-embed-xs", None,
     RETRIEVAL_PROMPT, "", "Apache-2.0", "2024"),
    ("snowflake-arctic-embed-s", "Snowflake/snowflake-arctic-embed-s", None,
     RETRIEVAL_PROMPT, "", "Apache-2.0", "2024"),
    ("mxbai-embed-xsmall-v1", "mixedbread-ai/mxbai-embed-xsmall-v1", None,
     "", "", "Apache-2.0", "2024"),
    ("granite-embedding-30m-english", "ibm-granite/granite-embedding-30m-english",
     None, "", "", "Apache-2.0", "2024"),
    ("bge-small-en-v1.5", "BAAI/bge-small-en-v1.5", None,
     RETRIEVAL_PROMPT, "", "MIT", "2023"),
    ("gte-small", "thenlper/gte-small", None, "", "", "MIT", "2023"),
    ("e5-small-v2", "intfloat/e5-small-v2", None, "query: ", "passage: ", "MIT",
     "2023"),
    # Over the size budget; references for what a bigger model would buy.
    ("bge-base-en-v1.5 (ref, 110M)", "BAAI/bge-base-en-v1.5", None,
     RETRIEVAL_PROMPT, "", "MIT", "2023"),
    ("embeddinggemma-300m (ref, 308M)", "google/embeddinggemma-300m", None,
     "task: search result | query: ", "title: none | text: ", "Gemma terms",
     "2025"),
]


def app_text(names: list[str], description: str) -> str:
    """Build a picture's embedding text as TextEmbeddingWorkflow does."""
    flat = []
    if names:
        if len(names) == 1:
            flat.append(f"A picture of {names[0]}. ")
        else:
            flat.append(
                "A picture of " + ", ".join(names[:-1]) + f" and {names[-1]}. "
            )
    flat.append(description)
    return ". ".join(t for t in flat if t).lower()


def load_corpus(fixture_db: Path, regression: Path):
    con = sqlite3.connect(f"file:{fixture_db}?immutable=1", uri=True)
    chars: dict[int, list[str]] = {}
    for pid, name in con.execute(
        "select distinct f.picture_id, c.name from face f "
        "join character c on c.id = f.character_id"
    ):
        chars.setdefault(pid, []).append(name)
    docs = {}
    for pid, desc in con.execute(
        "select id, description from picture where description is not null"
    ):
        docs[str(pid)] = app_text(sorted(chars.get(pid, [])), desc)
    con.close()

    reg = json.loads(regression.read_text(encoding="utf-8"))
    reg_queries = []
    for i, row in enumerate(reg["queries"]):
        # test_semantic_search links each single-face test picture to
        # "Esmeralda Vault", so the app embeds the name with the description.
        rid = f"reg{i + 1}"
        docs[rid] = app_text(["Esmeralda Vault"], row["top_description"])
        reg_queries.append(("regression", rid, row["query"]))

    fix_queries = []
    with open(HERE / "queries_fixture.tsv", encoding="utf-8") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            assert row["target_id"] in docs, row
            fix_queries.append((row["style"], row["target_id"], row["query"]))
    return docs, reg_queries + fix_queries


def disk_mb(repo: str, revision: str | None) -> float:
    """Size of the weight file the app would load (safetensors preferred)."""
    # Only what SentenceTransformer loads: no ONNX / OpenVINO copies.
    path = Path(snapshot_download(
        repo, revision=revision,
        allow_patterns=["*.json", "*.txt", "*.model", "model.safetensors",
                        "1_Pooling/*", "2_Dense/*", "3_Dense/*", "modules.json"],
    ))
    for pattern in ("model.safetensors", "pytorch_model.bin"):
        hits = list(path.glob(pattern))
        if hits:
            return os.path.getsize(hits[0].resolve()) / 1e6
    return float("nan")


def time_queries(model, queries, prompt, repeats=3) -> float:
    """Median milliseconds to encode one query on its own, as search does."""
    for q in queries[:5]:
        model.encode([prompt + q], show_progress_bar=False)
    times = []
    for _ in range(repeats):
        for q in queries:
            t0 = time.perf_counter()
            model.encode([prompt + q], show_progress_bar=False)
            times.append((time.perf_counter() - t0) * 1000)
    return statistics.median(times)


def time_docs(model, texts, prompt) -> float:
    """Milliseconds per description when encoding the corpus in batches."""
    model.encode([prompt + t for t in texts[:32]], show_progress_bar=False)
    t0 = time.perf_counter()
    model.encode([prompt + t for t in texts], batch_size=32, show_progress_bar=False)
    return (time.perf_counter() - t0) * 1000 / len(texts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture-db", type=Path, required=True)
    ap.add_argument("--regression", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    docs, queries = load_corpus(args.fixture_db, args.regression)
    doc_ids = list(docs)
    doc_texts = [docs[d] for d in doc_ids]
    q_texts = [q.lower() for _, _, q in queries]
    print(f"{len(doc_ids)} descriptions, {len(queries)} queries", flush=True)

    torch.set_num_threads(os.cpu_count() or 4)
    per_query_rows = []
    model_rows = []
    for name, repo, rev, qp, dp, licence, year in MODELS:
        if args.only and args.only not in name:
            continue
        print(f"== {name}", flush=True)
        try:
            size = disk_mb(repo, rev)
            cpu = SentenceTransformer(repo, revision=rev, device="cpu")
        except Exception as exc:  # gated or missing model: record and go on
            print(f"   skipped: {exc}", flush=True)
            model_rows.append({"model": name, "repo": repo, "error": str(exc)[:200]})
            continue
        params = sum(p.numel() for p in cpu.parameters()) / 1e6
        dim = cpu.get_sentence_embedding_dimension()

        for mode, qprompt, dprompt in (("prompted", qp, dp), ("no prompt", "", "")):
            if mode == "no prompt" and not (qp or dp):
                continue
            dvec = cpu.encode(
                [dprompt + t for t in doc_texts], batch_size=32,
                normalize_embeddings=True, show_progress_bar=False,
            )
            qvec = cpu.encode(
                [qprompt + q for q in q_texts], batch_size=32,
                normalize_embeddings=True, show_progress_bar=False,
            )
            sims = qvec @ dvec.T
            for (style, target, q), row in zip(queries, sims):
                order = np.argsort(-row)
                rank = int(np.where(np.array(doc_ids)[order] == target)[0][0]) + 1
                tscore = float(row[doc_ids.index(target)])
                best_other = float(
                    max(s for d, s in zip(doc_ids, row) if d != target)
                )
                per_query_rows.append({
                    "model": name, "mode": mode, "style": style,
                    "target": target, "query": q, "rank": rank,
                    "target_score": round(tscore, 4),
                    "best_other_score": round(best_other, 4),
                    "top_hit": doc_ids[order[0]],
                })

        q_ms_cpu = time_queries(cpu, q_texts, qp)
        d_ms_cpu = time_docs(cpu, doc_texts, dp)
        del cpu
        d_ms_mps = float("nan")
        if torch.backends.mps.is_available():
            mps = SentenceTransformer(repo, revision=rev, device="mps")
            d_ms_mps = time_docs(mps, doc_texts, dp)
            del mps
            torch.mps.empty_cache()
        model_rows.append({
            "model": name, "repo": repo, "licence": licence, "year": year,
            "params_m": round(params, 1), "weights_mb": round(size, 1),
            "dim": dim, "query_ms_cpu": round(q_ms_cpu, 2),
            "doc_ms_cpu": round(d_ms_cpu, 2), "doc_ms_mps": round(d_ms_mps, 2),
        })
        print(f"   {model_rows[-1]}", flush=True)
        # Save after every model so a stopped run keeps what it finished.
        write_results(args.out, per_query_rows, model_rows)
        gc.collect()
    return 0


def write_results(out: Path, per_query_rows: list, model_rows: list) -> None:
    for fname, rows in (("per_query.csv", per_query_rows), ("models.csv", model_rows)):
        if not rows:
            continue
        keys = list(dict.fromkeys(k for r in rows for k in r))
        with open(out / fname, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=keys)
            w.writeheader()
            w.writerows(rows)


if __name__ == "__main__":
    sys.exit(main())
