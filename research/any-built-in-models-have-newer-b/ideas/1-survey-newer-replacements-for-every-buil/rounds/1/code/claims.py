"""Published scores, licence facts and the rating of each built-in.

Every claim names its source. For a Hugging Face model card, `needle` is text
copied from that card; build_table.py checks it is really there. A source that
is a paper was not fetched, and the table says so.

Rating rules, applied by hand to the fetched facts:
- likely obsolete: a newer, freely licensed (commercial use allowed) model does
  the same job, is about the same size or smaller in parameters (or the gap is
  in a part that costs no compute), and beats the built-in clearly on a
  benchmark both report.
- maybe: a newer free candidate exists, but it is much larger or slower, or no
  benchmark compares the two, so only a head-to-head test can tell.
- still current: no newer free candidate does the same job.
"""

HF = "https://huggingface.co/"

# Facts for built-ins that are not Hugging Face repos, or that the hub gets wrong.
BUILTIN_FIXED = {
    "aesthetic": dict(created="2022-05-21", licence="mit (B/32 head); apache-2.0 (L/14 head)",
                      params_m=0.6, weights_mb=4, licence_class="free"),
    "buffalo": dict(created="2023-04-02", licence="non-commercial research (InsightFace models)",
                    weights_mb=289),
    "bisenet": dict(created="2021-08-06", licence="mit (code); weights trained on CelebAMask-HQ, non-commercial data",
                    params_m=13.3, weights_mb=53),
    "rtmw": dict(created="2023-11-22", licence="apache-2.0"),
    "ade": dict(params_m=84.7),
}

# Licences a card states in its text but not in its metadata.
LICENCE_FROM_CARD = {
    "Snowflake/snowflake-arctic-embed-xs": ("apache-2.0", "Arctic is licensed under the [Apache-2]"),
    "jonathandinu/face-parsing": ("non-commercial", "RESTRICTED to **non-commercial research and educational purposes**"),
}

CLAIMS = [
    # picture embedder: ImageNet-1k zero-shot top-1
    dict(b="clip", model="laion/CLIP-ViT-B-32-laion2B-s34B-b79K", benchmark="ImageNet zero-shot top-1",
         value="66.6", source=HF + "laion/CLIP-ViT-B-32-laion2B-s34B-b79K",
         needle="66.6 zero-shot top-1 accuracy on ImageNet-1k"),
    dict(b="clip", model="facebook/PE-Core-B16-224", benchmark="ImageNet zero-shot top-1",
         value="78.4", source=HF + "facebook/PE-Core-B16-224",
         needle="[PE-Core-B16-224](https://huggingface.co/facebook/PE-Core-B16-224) | 78.4"),
    dict(b="clip", model="apple/MobileCLIP2-S2", benchmark="ImageNet zero-shot top-1",
         value="77.2 (35.7M image + 63.4M text params)", source=HF + "apple/MobileCLIP2-S2",
         needle="| 35.7 + 63.4 | 3.6 + 3.3 | 77.2"),
    dict(b="clip", model="apple/MobileCLIP2-B", benchmark="ImageNet zero-shot top-1",
         value="79.4", source=HF + "apple/MobileCLIP2-B", needle="| 86.3 + 63.4 | 10.4 + 3.3 | 79.4"),
    dict(b="clip", model="google/siglip2-base-patch16-224", benchmark="ImageNet zero-shot top-1",
         value="78.2", source="https://arxiv.org/abs/2502.14786 (Table 1)", needle=""),
    # text embedder: MTEB retrieval nDCG@10, all from the same Arctic table
    dict(b="minilm", model="sentence-transformers/all-MiniLM-L6-v2", benchmark="MTEB retrieval nDCG@10",
         value="41.95", source=HF + "Snowflake/snowflake-arctic-embed-xs",
         needle="| all-MiniLM-L6-v2 | 41.95"),
    dict(b="minilm", model="Snowflake/snowflake-arctic-embed-xs", benchmark="MTEB retrieval nDCG@10",
         value="50.15 (22M params)", source=HF + "Snowflake/snowflake-arctic-embed-xs",
         needle="| 50.15 | 22 | 384"),
    dict(b="minilm", model="Snowflake/snowflake-arctic-embed-s", benchmark="MTEB retrieval nDCG@10",
         value="51.98", source=HF + "Snowflake/snowflake-arctic-embed-s", needle="| 51.98 | 33 | 384"),
    dict(b="minilm", model="BAAI/bge-small-en-v1.5", benchmark="MTEB retrieval nDCG@10",
         value="51.68", source=HF + "Snowflake/snowflake-arctic-embed-s", needle="| bge-small-en-v1.5 | 51.68"),
    dict(b="minilm", model="ibm-granite/granite-embedding-small-english-r2", benchmark="BEIR retrieval (15)",
         value="50.9", source=HF + "ibm-granite/granite-embedding-small-english-r2",
         needle="| granite-embedding-small-english-r2 | 47 | 384 | 50.9"),
    # tagger: SmilingWolf's own macro-F1 at P=R
    dict(b="wd", model="SmilingWolf/wd-convnext-tagger-v3", benchmark="WD macro-F1 (P=R)",
         value="0.4419", source=HF + "SmilingWolf/wd-convnext-tagger-v3", needle="F1 = 0.4419"),
    dict(b="wd", model="SmilingWolf/wd-swinv2-tagger-v3", benchmark="WD macro-F1 (P=R)",
         value="0.4541", source=HF + "SmilingWolf/wd-swinv2-tagger-v3", needle="F1 = 0.4541"),
    dict(b="wd", model="SmilingWolf/wd-vit-large-tagger-v3", benchmark="WD macro-F1 (P=R)",
         value="0.4674", source=HF + "SmilingWolf/wd-vit-large-tagger-v3", needle="F1 = 0.4674"),
    dict(b="wd", model="SmilingWolf/wd-eva02-large-tagger-v3", benchmark="WD macro-F1 (P=R)",
         value="0.4772", source=HF + "SmilingWolf/wd-eva02-large-tagger-v3", needle="F1 = 0.4772"),
    dict(b="wd", model="pixai-labs/pixai-tagger-v1.0", benchmark="PixAI common-tag general micro-F1",
         value="0.6660 (vs EVA02-L family 0.6401; WD ConvNeXt not in table)",
         source=HF + "pixai-labs/pixai-tagger-v1.0", needle="| AnimeTIMM EVA02 Large | 0.6401"),
    dict(b="wd", model="Camais03/camie-tagger-v2", benchmark="PixAI common-tag general micro-F1",
         value="0.5775", source=HF + "pixai-labs/pixai-tagger-v1.0", needle="| Camie v2 | 0.5775"),
    # small captioner
    dict(b="florence", model="microsoft/Florence-2-base", benchmark="COCO caption CIDEr / COCO det mAP",
         value="133.0 / 34.7", source=HF + "microsoft/Florence-2-base",
         needle="| Florence-2-base| 0.23B | 133.0 | 118.7 | 70.1 | 34.7"),
    dict(b="florence", model="LiquidAI/LFM2.5-VL-450M", benchmark="licence",
         value="lfm1.0 (not a free licence)", source=HF + "LiquidAI/LFM2.5-VL-450M", needle="license_name: lfm1.0"),
    # long captioner
    dict(b="joycaption", model="fancyfeast/llama-joycaption-beta-one-hf-llava", benchmark="successor check",
         value="newest caption model by its author (hub search, author=fancyfeast)",
         source="evidence/discovery.csv", needle=""),
    # aesthetic: AVA test Spearman/Pearson, all from the Q-Align card
    dict(b="aesthetic", model="LAION aesthetic predictor (retrained on AVA)", benchmark="AVA SRCC/PLCC",
         value="0.721/0.723", source=HF + "q-future/one-align",
         needle="| *Aesthetic Predictor (retrained on AVA_train)* | 0.721/0.723 |"),
    dict(b="aesthetic", model="q-future/one-align", benchmark="AVA SRCC/PLCC",
         value="0.823/0.819 (an ~8B model, mPLUG-Owl2 based)", source=HF + "q-future/one-align",
         needle="| **OneAlign** (IQA+IAA+VQA) | **0.823**/**0.819** |"),
    dict(b="aesthetic", model="fancyfeast/joyquality-siglip2-so400m-512-16-o8eg1n4c", benchmark="licence",
         value="not stated", source=HF + "fancyfeast/joyquality-siglip2-so400m-512-16-o8eg1n4c",
         needle="- **License:** [More Information Needed]"),
    # faces
    dict(b="auraface", model="fal/AuraFace-v1", benchmark="LFW / CFP-FP / AgeDB",
         value="0.9965 / 0.9519 / 0.9610", source=HF + "fal/AuraFace-v1", needle="- CFP-FP: 0.95186"),
    dict(b="buffalo", model="minchul/cvlface_adaface_ir101_webface12m", benchmark="licence",
         value="follows the training data (WebFace, non-commercial)", source=HF + "minchul/cvlface_adaface_ir101_webface12m",
         needle="follow the license of the training dataset"),
    dict(b="animeface", model="deepghs/anime_face_detection", benchmark="F1 (v1.4 n / v1.4 s)",
         value="0.94 / 0.95; v1.4 is the newest version in the repo", source=HF + "deepghs/anime_face_detection",
         needle="| face_detect_v1.4_n | 898 | 3.01M | 0.94"),
    dict(b="animeface", model="deepghs/yolo-face", benchmark="licence",
         value="model-distribution-disclaimer-license", source=HF + "deepghs/yolo-face",
         needle="license_name: model-distribution-disclaimer-license"),
    # face parser
    dict(b="bisenet", model="jonathandinu/face-parsing", benchmark="licence",
         value="non-commercial", source=HF + "jonathandinu/face-parsing",
         needle="RESTRICTED to **non-commercial research and educational purposes**"),
    # segmenters
    dict(b="ade", model="nvidia/segformer-b5-finetuned-ade-640-640", benchmark="ADE20k mIoU (single scale)",
         value="51.0", source="https://arxiv.org/abs/2105.15203 (Table 1)", needle=""),
    dict(b="ade", model="nvidia/segformer-b5-finetuned-ade-640-640", benchmark="licence",
         value="NVIDIA SegFormer licence (non-commercial)", source=HF + "nvidia/segformer-b5-finetuned-ade-640-640",
         needle="The license for this model can be found [here](https://github.com/NVlabs/SegFormer/blob/master/LICENSE)"),
    dict(b="clothes", model="sayeed99/segformer_b3_clothes", benchmark="licence",
         value="tagged MIT, but the card points to the NVIDIA SegFormer licence", source=HF + "sayeed99/segformer_b3_clothes",
         needle="The license for this model can be found [here](https://github.com/NVlabs/SegFormer/blob/master/LICENSE)"),
    # depth
    dict(b="da2s", model="depth-anything/DA3-SMALL", benchmark="size / licence",
         value="0.08B params, Apache 2.0", source=HF + "depth-anything/DA3-SMALL", needle="| **Parameters** | 0.08B |"),
    dict(b="depthpro", model="apple/DepthPro-hf", benchmark="licence",
         value="apple-amlr (research only)", source=HF + "apple/DepthPro-hf", needle="license: apple-amlr"),
    # pose
    dict(b="rtmw", model="RTMW-x", benchmark="COCO-WholeBody AP",
         value="70.2", source="https://arxiv.org/abs/2407.08634 (Table 2)", needle=""),
    dict(b="rtmw", model="usyd-community/vitpose-plus-base", benchmark="COCO keypoint AP (body only, no hands/face)",
         value="81.1 (family best, test-dev)", source=HF + "usyd-community/vitpose-plus-base",
         needle="It obtains 81.1 AP on MS COCO Keypoint test-dev set"),
    dict(b="rtmw", model="facebook/sapiens2-pose-0.4b", benchmark="licence",
         value="Sapiens2 licence (not a standard free licence)", source=HF + "facebook/sapiens2-pose-0.4b",
         needle="license_name: sapiens2-license"),
]

RATINGS = {
    "clip": dict(rating="likely obsolete", best="facebook/PE-Core-B16-224 (free); apple/MobileCLIP2-S2 (smaller, restricted licence)",
                 reason="ImageNet zero-shot 78.4 vs 66.6 (+11.8 pts), Apache-2.0. Catch: patch 16 at 224 px is ~4x the image compute of patch 32; MobileCLIP2-S2 is smaller (99M vs 151M) at 77.2 but apple-amlr."),
    "minilm": dict(rating="likely obsolete", best="Snowflake/snowflake-arctic-embed-xs",
                   reason="Same size (22.6M vs 22.7M params), Apache-2.0, MTEB retrieval 50.15 vs 41.95 (+8.2 pts) in the same table."),
    "wd": dict(rating="maybe", best="SmilingWolf/wd-swinv2-tagger-v3 (same size); pixai-labs/pixai-tagger-v1.0 (best, 4.9x params)",
               reason="Same-size SwinV2 sibling gains only +1.2 macro-F1 pts; bigger gains (ViT-L +2.6, EVA02-L +3.5, PixAI v1.0) cost 3-5x params and, for PixAI, 1008 px input."),
    "florence": dict(rating="maybe", best="HuggingFaceTB/SmolVLM-256M-Instruct (same size, Apache)",
                     reason="Newer small free VLMs exist but none publishes COCO caption CIDEr or detection mAP to compare; SmolVLM has no detection head; LFM2.5-VL-450M detects but is lfm1.0-licensed."),
    "joycaption": dict(rating="maybe", best="Qwen/Qwen3-VL-4B-Instruct (half the size, Apache)",
                       reason="Author has no newer caption model (Beta One, 2025-05, is newest). Qwen3-VL-4B is free and half the size but there is no shared caption benchmark; only a blind rating can tell."),
    "aesthetic": dict(rating="maybe", best="q-future/one-align (~8B) or a new head on a newer embedder",
                      reason="On AVA, One-Align 0.823 vs LAION predictor 0.721 SRCC, but it is an ~8B model; no small free head with a published gain was found (v2.5 card is gated, JoyQuality has no licence)."),
    "buffalo": dict(rating="still current", best="none free and better; fal/AuraFace-v1 (already an option)",
                    reason="buffalo_l is itself non-commercial. Newer AdaFace weights follow non-commercial WebFace data; AuraFace is the only free set found and is already shipped."),
    "auraface": dict(rating="still current", best="none found",
                     reason="No newer face-recognition weights under a free licence were found."),
    "animeface": dict(rating="still current", best="none (v1.4 n is the newest in its repo)",
                      reason="v1.4 n F1 0.94; v1.4 s 0.95 at 3.7x params; the newer deepghs/yolo-face uses a non-standard licence."),
    "bisenet": dict(rating="still current", best="none free",
                    reason="Alternatives found are older (SegFormer face-parsing, 2022) or non-commercial (that one and Sapiens). Note the built-in's weights come from non-commercial CelebAMask-HQ data."),
    "ade": dict(rating="maybe", best="tue-mps/ade20k_semantic_eomt_large_512 (MIT)",
                reason="EoMT-L is newer and MIT where SegFormer weights are NVIDIA non-commercial, but it is ~3.7x the params; no ADE mIoU was fetched for it."),
    "clothes": dict(rating="still current", best="none free",
                    reason="Only older SegFormer siblings or restricted Sapiens models; the built-in's MIT tag conflicts with the NVIDIA licence its card links."),
    "da2s": dict(rating="maybe", best="depth-anything/DA3-SMALL (Apache)",
                 reason="Newer and free, but ~3x params (0.08B vs 0.025B) and no relative-depth score on the card to compare."),
    "depthpro": dict(rating="maybe", best="depth-anything/DA3METRIC-LARGE (Apache, 0.35x params)",
                     reason="Newer, smaller and free where Depth Pro is apple-amlr; no shared metric-depth or focal score was fetched, and Studio needs the focal length Depth Pro gives."),
    "rtmw": dict(rating="still current", best="none free with hands and face",
                 reason="ViTPose++ is body-only; DWPose is the predecessor; Sapiens 2 pose is larger and under its own licence."),
}

# The verified scores above that share a benchmark, as numbers for the
# score-against-size plot: (job, label, params in millions, score, free licence,
# is the built-in). Params from the hub metadata or the card that gives the score.
SCORE_VS_SIZE = [
    ("Picture embedder: ImageNet zero-shot %", "CLIP B/32 (built-in)", 151.3, 66.6, True, True),
    ("Picture embedder: ImageNet zero-shot %", "MobileCLIP2-S2", 99.1, 77.2, False, False),
    ("Picture embedder: ImageNet zero-shot %", "MobileCLIP2-B", 149.7, 79.4, False, False),
    ("Picture embedder: ImageNet zero-shot %", "PE-Core-B16 (~ViT-B/16)", 150.0, 78.4, True, False),
    ("Text embedder: MTEB retrieval nDCG@10", "MiniLM-L6 (built-in)", 22.7, 41.95, True, True),
    ("Text embedder: MTEB retrieval nDCG@10", "arctic-embed-xs", 22.6, 50.15, True, False),
    ("Text embedder: MTEB retrieval nDCG@10", "arctic-embed-s", 33.2, 51.98, True, False),
    ("Text embedder: MTEB retrieval nDCG@10", "bge-small-en-v1.5", 33.4, 51.68, True, False),
    ("Tagger: WD macro-F1 (P=R)", "WD ConvNeXt v3 (built-in)", 98.7, 0.4419, True, True),
    ("Tagger: WD macro-F1 (P=R)", "WD SwinV2 v3", 98.0, 0.4541, True, False),
    ("Tagger: WD macro-F1 (P=R)", "WD ViT-L v3", 315.1, 0.4674, True, False),
    ("Tagger: WD macro-F1 (P=R)", "WD EVA02-L v3", 315.2, 0.4772, True, False),
    ("Aesthetic: AVA Spearman", "LAION predictor (built-in kind)", 428.0, 0.721, True, True),
    ("Aesthetic: AVA Spearman", "One-Align", 8200.0, 0.823, True, False),
]
