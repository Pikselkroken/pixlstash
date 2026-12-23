# 1 · Survey of newer replacements for every built-in model (round 1)

**Result:** 15 built-in models were surveyed. 2 are **likely obsolete**, 7 are **maybe**, and 6 are
**still current**. Every row names a candidate or says that none was found. 31 of the 34 published
scores and licence facts were found word for word in a fetched model card. The other 3 come from
papers that were not fetched, and `evidence/claims.csv` marks them that way.

What this round did: I read the list of built-ins from the source code (file and line in
`evidence/builtins.csv`). I ran 23 paced Hugging Face searches to find candidate names
(`evidence/discovery.csv`). Then I made 123 paced requests (4 s apart; three 401s, no 429s) for
release dates, licences, sizes and model cards. I ran no model, so **nothing here is measured on the
app's own pictures or on the owner's Apple M1 with 8 GB**.

## Ratings

The rules are in `code/claims.py`. **Likely obsolete** means a newer model with a free licence
(commercial use allowed) is about the same size and clearly better on a benchmark that both models
report. **Maybe** means a newer free candidate exists but is much larger, or no shared benchmark
compares the two. **Still current** means no newer free candidate does the same job.

| Built-in | Job | On hub since | Params (M) | Licence | Rating | Best candidate | Why |
|---|---|---|---|---|---|---|---|
| CLIP ViT-B/32 laion2b_s34b_b79k | Picture search (also the backbone for the aesthetic and CLIP-IQA scores) | 2022-09-14 | 151.3 | free | **likely obsolete** | facebook/PE-Core-B16-224 (free); apple/MobileCLIP2-S2 (smaller, restricted) | ImageNet zero-shot 78.4 vs 66.6 (+11.8 pts), Apache-2.0. Catch: patch 16 at 224 px is about 4× the image compute of patch 32. MobileCLIP2-S2 is smaller (99M vs 151M) and scores 77.2, but its licence is apple-amlr. |
| all-MiniLM-L6-v2 | Description search | 2022-03-02* | 22.7 | free | **likely obsolete** | Snowflake/snowflake-arctic-embed-xs | Same size (22.6M vs 22.7M), Apache-2.0. MTEB retrieval 50.15 vs 41.95 (+8.2 pts), from the same table. |
| WD ConvNeXt tagger v3 | Booru tags | 2024-03-04 | 98.7 | free | **maybe** | wd-swinv2-tagger-v3 (same size); pixai-tagger-v1.0 (best, 4.9× params) | The same-size SwinV2 sibling gains only +1.2 macro-F1 pts. Bigger gains (ViT-L +2.6, EVA02-L +3.5, PixAI v1.0) cost 3–5× the params. PixAI v1.0 also reads 1008 px input. |
| Florence-2 base | Short captions and object detection | 2024-06-15 | 231.6 | free | **maybe** | SmolVLM-256M-Instruct (same size, Apache) | None of the newer models publishes COCO caption CIDEr or detection mAP, so the two cannot be compared. SmolVLM cannot detect objects. LFM2.5-VL-450M can detect, but its lfm1.0 licence is not free. |
| JoyCaption Beta One | Long captions | 2025-05-11 | 8480 | unstated | **maybe** | Qwen3-VL-4B-Instruct (half the size, Apache) | Its author has released no newer caption model. No shared caption benchmark exists. |
| LAION aesthetic heads (B/32, L/14) | Aesthetic score | 2022-05-21 | 0.6 head | free | **maybe** | One-Align (~8B) or a new head on a newer embedder | On AVA, One-Align scores 0.823 vs 0.721 Spearman, but it is an ~8B model. No small free head with a published gain was found. |
| InsightFace buffalo_l | Face detect + identity (default) | 2023-04-02 | – | non-commercial | **still current** | none free and better; AuraFace (already an option) | buffalo_l itself is non-commercial. Newer AdaFace weights follow non-commercial WebFace data. |
| AuraFace v1 | Face identity (optional free pack) | 2024-08-16 | – | free | **still current** | none found | No newer free face-recognition weights were found. |
| deepghs face_detect v1.4 n | Drawn-face detection | 2023-06-04 | 3.0 | free | **still current** | none | v1.4 n is the newest version in its repo (F1 0.94). |
| facexlib BiSeNet | Face parsing (hairline) | 2021-08-06 | 13.3 | code MIT, data non-commercial | **still current** | none free | The alternatives found are older or non-commercial. |
| SegFormer-B5 ADE20k | Studio: floor segmentation | 2022-03-02* | 84.7 | NVIDIA non-commercial | **maybe** | EoMT-L ADE (MIT) | EoMT-L is newer and free but has about 3.7× the params. No mIoU was fetched for it. |
| SegFormer-B3 clothes | Studio: clothes and body parsing | 2024-02-27 | 47.2 | MIT tag, card links NVIDIA licence | **still current** | none free | Only older siblings, or Sapiens models under a restricted licence. |
| Depth Anything V2 Small | Studio: relative depth | 2024-06-18 | 24.8 | free | **maybe** | DA3-SMALL (Apache) | Newer and free, but about 3× the params and no shared score. |
| Depth Pro | Studio: metric depth and focal length | 2024-11-27 | 952 | apple-amlr | **maybe** | DA3METRIC-LARGE (Apache, 0.35× params) | Newer, smaller and free, but no shared score was fetched. Studio needs a focal length. |
| RTMW-x | Studio: whole-body pose | 2023-11-22 | – | free | **still current** | none free with hands and face | ViTPose++ finds body points only, without hands or face. Sapiens 2 is larger and under its own licence. |

\* For repos that moved to the hub in March 2022, the hub shows the move date, not the real release
date. MiniLM-L6-v2 dates from 2021.

![Published score against size for the four jobs that have a shared benchmark](evidence/score_vs_size.png)

The params for PE-Core-B16, One-Align and the LAION predictor (CLIP L/14 plus its head) are
estimates. Their cards give scores but no parameter count.

![Release date of each built-in and its candidates, with licence and relative size](evidence/timeline.png)

## Side findings

- **Licences, not age, are the bigger risk.** Five built-ins have weights that are not freely
  licensed, or whose licence is unclear: buffalo_l (non-commercial), the SegFormer-B5 ADE20k segmenter
  (NVIDIA non-commercial), the clothes SegFormer (tagged MIT, but its card links the NVIDIA licence),
  BiSeNet (trained on non-commercial CelebAMask-HQ data) and Depth Pro (apple-amlr). JoyCaption
  states no licence at all.
- No model was run. Whether "likely obsolete" holds on PixlStash's own pictures, and at what speed on
  the M1, is for ideas 2 and 3.

## Files

- `evidence/builtins.csv`: one row per built-in, with the rating and the reason.
- `evidence/candidates.csv`: 49 candidates, with date, licence, params and the ratio to the built-in.
- `evidence/claims.csv`: every score or licence fact, with its source and the result of the
  word-for-word check.
- `evidence/discovery.csv`: the raw hub search hits.
- `code/`: `discover.py` → `fetch.py <cache>` → `build_table.py <cache>`. All requests are paced.
  The model cards are cached outside the round.
