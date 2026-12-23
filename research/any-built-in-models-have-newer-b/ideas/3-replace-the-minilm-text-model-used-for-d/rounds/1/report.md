# Idea 3, round 1: replace all-MiniLM-L6-v2 for description search

**Verdict: negative.** None of the newer small text embedders ranks the right description
first clearly more often than MiniLM. The best ones (bge-small, e5-small) score +2 of 58
queries, which is not significant. All the ones that do better have 33M parameters and take
2–4× longer per query on CPU.

## Setup

- **Corpus:** 117 picture texts. 111 are the descriptions in the demo-library fixture
  (`test-data/images/vault.db`, read from a read-only copy, as the owner allowed in q1). The other 6
  are the expected descriptions recorded in `tests/regression/semantic_search_cpu.json`.
  Each text is built as `TextEmbeddingWorkflow.encode` builds it (`"a picture of <name>. . <description>"`,
  lower-cased).
- **Queries:**
  - The 6 regression queries.
  - 58 queries written by hand against the fixture descriptions before any model ran
    (`code/queries_fixture.tsv`). 30 are *short*, the way a person types into a search box.
    28 are *paraphrases* that avoid the description's own words.
- **Scoring:** cosine between the query and each text, then the rank of the expected text.
  This tests only the SBERT component of search, not the CLIP or tag signals it is mixed with.
- **Prompts:** each model's recommended query and passage prompts are used ("prompted").
  "No prompt" means a pure drop-in swap.
- **Timing:** Apple M1 with 8 GiB.
  - *query ms*: the median time to encode one query on CPU at batch size 1. On Metal, search
    encodes queries on the CPU copy, so this is the latency search adds.
  - *doc ms*: the time per description when encoding in batches of 32.

## Quality

![Top-1 and top-5 hits on the 58 fixture queries, per model](evidence/top1_top5.png)

| model | params | top-1 / 58 | top-5 / 58 | MRR | short top-1 / 30 | paraphrase top-1 / 28 | top-1 wins / losses vs MiniLM | McNemar p | regression top-1 / 6 |
|---|---|---|---|---|---|---|---|---|---|
| **all-MiniLM-L6-v2 (current)** | 22.7M | **49** | 56 | 0.900 | 27 | 22 | — | — | 6 |
| bge-small-en-v1.5 | 33.4M | 51 | 56 | 0.922 | 27 | 24 | 5 / 3 | 0.73 | 6 |
| e5-small-v2 | 33.4M | 51 | 55 | 0.908 | 26 | 25 | 4 / 2 | 0.69 | 6 |
| gte-small | 33.4M | 50 | 57 | 0.920 | 27 | 23 | 3 / 2 | 1.00 | 6 |
| snowflake-arctic-embed-s | 33.2M | 50 | 55 | 0.902 | 27 | 23 | 4 / 3 | 1.00 | 6 |
| mxbai-embed-xsmall-v1 | 24.1M | 49 | 56 | 0.895 | 27 | 22 | 1 / 1 | 1.00 | 6 |
| all-MiniLM-L12-v2 | 33.4M | 47 | 57 | 0.891 | 26 | 21 | 2 / 4 | 0.69 | 6 |
| snowflake-arctic-embed-xs | 22.6M | 47 | 54 | 0.878 | 26 | 21 | 3 / 5 | 0.73 | 6 |
| granite-embedding-30m-english | 30.3M | 46 | 55 | 0.872 | 24 | 22 | 2 / 5 | 0.45 | 6 |
| *bge-base-en-v1.5 (reference, over budget)* | 109.5M | 51 | 58 | 0.931 | 27 | 24 | 5 / 3 | 0.73 | 6 |

- **Regression set:** every model ranks all 6 regression queries first, so this set does not
  tell the models apart.
- **Ceiling:** even bge-base, at five times the size, gets only the same 51 / 58. This test
  material leaves little headroom above MiniLM.
- **Without prompts:** a drop-in swap with no query prompt is *worse* than MiniLM for the
  Snowflake models (42 / 58) and for bge-small (48 / 58). Using these models needs the prompts
  added to the code, and they hurt most on paraphrased queries.
- **EmbeddingGemma-300m** could not be downloaded: it is gated behind Google's licence
  acceptance (HTTP 401). It is also 13× MiniLM's size and not under a standard free licence,
  so it is out of scope for the question anyway.

## Size and speed

![Quality against CPU query time](evidence/quality_vs_speed.png)

| model | weights MB | query ms, CPU | doc ms, CPU | doc ms, Metal | licence |
|---|---|---|---|---|---|
| **all-MiniLM-L6-v2 (current)** | 91 | **12.2** | 7.6 | 2.5 | Apache-2.0 |
| mxbai-embed-xsmall-v1 | 48 | 8.8 | 36.1 | 2.7 | Apache-2.0 |
| snowflake-arctic-embed-xs | 90 | 14.1 | 6.6 | 2.5 | Apache-2.0 |
| granite-embedding-30m-english | 61 | 13.6 | 63.4 | 4.6 | Apache-2.0 |
| all-MiniLM-L12-v2 | 134 | 24.7 | 12.9 | 4.8 | Apache-2.0 |
| snowflake-arctic-embed-s | 133 | 25.0 | 16.9 | 4.7 | Apache-2.0 |
| bge-small-en-v1.5 | 134 | 28.2 | 22.6 | 4.8 | MIT |
| gte-small | 67 (fp16) | 42.2 | 119.1 | 4.2 | MIT |
| e5-small-v2 | 134 | 51.3 | 21.4 | 4.9 | MIT |
| *bge-base-en-v1.5* | 438 | 205.2 | 620.2 | 33.8 | MIT |

- **Memory:** the run took place while the machine was short of memory. An earlier attempt was
  stopped for that reason. So the CPU timings are noisy. For example, gte-small and bge-small
  share one architecture, yet their times differ by 1.5× (query) and 5× (doc).
- **Metal:** the Metal batch timings are steadier. Every 33M model takes about 2× MiniLM's
  time there, which fits their 12 layers against MiniLM's 6.
- **Same speed, no gain:** the two models as fast as MiniLM (arctic-embed-xs and mxbai-xsmall)
  are no better than it at search.

## Input length (not tested in this round)

| | MiniLM-L6-v2 | bge-small / e5-small / gte-small |
|---|---|---|
| input limit as loaded (the app sets none) | 256 tokens | 512 tokens |
| input length it was trained on | 128 tokens | 512 tokens |
| demo descriptions, median / longest | 92 / 115 tokens | 92 / 115 tokens |

- **Descriptions fit:** a description alone fits within every model's limit.
- **Long prompts get cut:** the app embeds the description, then the character descriptions,
  then the ComfyUI prompt, then the model and LoRA names. MiniLM silently drops everything after
  token 256, which is the tail of a long prompt and the names.
- **Long prompts drown the description:** the models average over every token they read, so a
  long prompt can outweigh the description in the vector even when nothing is cut.
- **Why this round could not see it:** only 1 of the 111 demo pictures has a prompt. See
  follow-ups 3.1 and 3.2.

## What this means for the question

MiniLM is not obsolete for this job. On this material, the 2023–2024 small embedders buy at most
two more correct first hits out of 58. That gain is within noise. They cost twice the compute per
description and per query. They also need new search floors (`SEARCH_MATCH_FLOORS["sbert"] = 0.45`
is calibrated to MiniLM) and a re-embedding of every picture.

**Limits of this round:**

- The fixture is narrow: 111 portrait-style Florence-2 captions, mostly faces.
- The queries were written by one author.
- The regression "expected" answers are MiniLM's own past top hits, which favours MiniLM
  slightly. They were all semantically correct, and every model agreed with them.
- A library with more varied content, or captions from a different model, could separate the
  models more.
