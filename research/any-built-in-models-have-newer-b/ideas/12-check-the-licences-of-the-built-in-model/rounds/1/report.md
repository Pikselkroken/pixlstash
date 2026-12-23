# 12 · Licences of the built-in models that are not freely licensed (round 1)

**Result:** each of the six models has an answer, and each answer rests on licence text. 48 quotes
were checked word for word against 51 fetched documents, and all 48 were found
(`evidence/licence_quotes.csv`). A test with every quote changed found none of them, so the check can fail.
Two of the idea's assumptions did not hold:

1. **AuraFace does not free the face pipeline.** 4 of the 5 files in the AuraFace pack are byte for byte
   InsightFace's own buffalo_l files: the detector, both landmark models and gender/age. Only the identity
   model is AuraFace's. Also, 3 of the 6 places that load a face pack always load buffalo_l, whatever the user
   chose.
2. **JoyCaption does have a licence.** It ships Meta's Llama 3.1 Community Licence word for word, and that
   licence allows commercial use. It is free to use.

Method: the model list comes from the app's source at commit `2cc0f962c`. 51 documents were fetched, 3 s
apart: model cards, LICENSE files, dataset terms and Hugging Face API records. AuraFace and buffalo_l were
compared by size and CRC-32. buffalo_l's sizes and checksums were read from the central directory of
InsightFace's official `buffalo_l.zip` using range requests. No model was run, and **no candidate was tried
on the app's pictures**.

![Each restricted part, its licence today, and its best free option](evidence/licence_map.png)

## The answers

| Model | Job in PixlStash | Licence of the weights (quoted in `licence_quotes.csv`) | Answer | Free option |
|---|---|---|---|---|
| **buffalo_l** (default face pack) | detect faces, identity, landmarks, gender/age | InsightFace: "for non-commercial research purposes only", for both manual and automatic downloads | **Split.** Identity: **replace** with AuraFace. Detector and landmarks: **replace** once a free model is tested. Gender/age: **label** | AuraFace glintr100 (Apache-2.0, "trained on commercially and publicly available data"). Untested: BlazeFace (Apache-2.0), YuNet (BSD-3), MediaPipe Face Landmarker (Apache-2.0, 478 points). Gender/age: none found |
| **SegFormer-B5 ADE20k** | Studio: find the floor | NVIDIA SegFormer licence: "only may be used or intended for use non-commercially", which means "research or evaluation purposes only" | **Replace** | EoMT-L ADE20K (MIT). It has 3.7× the parameters and is untested on Studio rooms |
| **SegFormer-B3 clothes** | Studio and saturation match: upper, lower, shoes, hair, face | Tagged MIT, but the card says "The license for this model can be found [here]" and links the NVIDIA non-commercial licence | **No free option: label** | None with upper, lower and shoe classes. MediaPipe multiclass (Apache-2.0) has only one "clothes" class |
| **facexlib BiSeNet** | Skin detail: the hair mask for the hairline | Code is MIT. The weights come from CelebAMask-HQ, whose terms forbid commercial use of "any portion of derived data" | **Replace (likely)** | MediaPipe hair segmenter (Apache-2.0). The app uses only the hair class, but this is untested on hairlines |
| **Depth Pro** | Studio: metric depth and focal length | `apple/DepthPro` LICENSE: "exclusively for Research Purposes", which "does not include … use in any commercial product". The `-hf` copy the app uses is a conversion of it | **Replace** | DA3METRIC-LARGE (Apache-2.0) for depth, plus DA3-BASE or DA3-SMALL (Apache-2.0) to estimate the camera |
| **JoyCaption Beta One** | Long captions (off by default) | `LLAMA_LICENSE` is the Llama 3.1 Community Licence, word for word (apart from one space). It is royalty-free. A licence from Meta is needed only above 700 million monthly users. It also requires "Built with Llama" | **Free to use** | Not needed. The app's plugin header already names this licence |

Full rows, with the catch for each model, are in `evidence/verdicts.csv`.

## Catches the idea did not expect

**The AuraFace pack** (`evidence/auraface_vs_buffalo_l.csv`, AuraFace revision `af6d057c`, the one the app pins):

| AuraFace file | Role | Same bytes as buffalo_l's |
|---|---|---|
| scrfd_10g_bnkps.onnx | face detector | det_10g.onnx |
| genderage.onnx | gender and age | genderage.onnx |
| 2d106det.onnx | 2D landmarks | 2d106det.onnx |
| 1k3d68.onnx | 3D landmarks | 1k3d68.onnx |
| glintr100.onnx | identity | none (AuraFace's own) |

The app downloads all `*.onnx` files. Face extraction then loads every one of them. So a user who picks
AuraFace "for commercial use" still runs four InsightFace models that are not for commercial use.

**Places that ignore the user's face-pack choice** (`evidence/app_call_sites.csv`): Studio figures
(`figures.py:614`, detection plus gender/age), Studio swap (`swap.py:58`) and skin detail
(`skin_detail_service.py:102` calls `build_landmark_app()` with its default, buffalo_l). Each one downloads
and runs buffalo_l even when the user chose AuraFace.

**Depth Pro's labels disagree.** The `-hf` card says "License: Apple-ASCL", which is the permissive Apple
sample-code licence. Its tag says `apple-amlr`. The original `apple/DepthPro` repo ships the AMLR text, which
allows research use only. The `-hf` weights are converted from those weights, so the AMLR text applies.

**DA3METRIC-LARGE alone cannot replace Depth Pro.** Its output becomes metres only with a known focal length:
"`metric_depth = focal * net_output / 300.`". Studio gets the focal length from Depth Pro. The DA3 models
that output metres directly (Nested Giant-Large) are CC BY-NC. The free models that estimate the camera are
DA3-BASE and DA3-SMALL. Whether their focal length is good enough on one photo is a question for idea 13.

**The app's labels.** The saturation-match plugin calls the clothes model "MIT", but its own card points to the
NVIDIA non-commercial licence. The UI shows no model licences at all. They appear only in plugin headers and
in the CLI listing. So the "label" answer needs new UI, not just new text.

**Training data is a judgement.** Both ADE20K models, the NVIDIA one and the free EoMT, learned from images
licensed "only for non-commercial research and educational purposes". Here the licence on the weights decides
the answer. BiSeNet is different: it has no licence on its weights, and its dataset's terms name "derived
data" directly. A lawyer may draw these lines in other places.

## Side check

The default-on PixlStash anomaly tagger, which the survey did not list, is under the DINOv3 Licence. That
licence allows use, copying and derivative works, including commercial use. It forbids military, nuclear,
espionage and weapons uses and anything under ITAR. So it is free to use for PixlStash's purposes. The app
already names this licence.

## What this does not show

- No free candidate was run. BlazeFace, YuNet, MediaPipe hair, EoMT-L and the DA3 pair are free on paper only.
  Whether they do the job as well on the app's pictures, and at what speed on the M1, is untested.
- This is a reading of licence texts, not legal advice.

## Files

- `code/sources.py`: the 51 documents. `code/fetch.py <cache>` fetches them, paced.
- `code/compare_packs.py <cache> <csv>`: the AuraFace vs buffalo_l byte comparison.
- `code/quotes.py <cache> <evidence>`: the answers and the word-for-word quote check.
- `code/plot.py <repo> <evidence>`: the map and the call-site table.
