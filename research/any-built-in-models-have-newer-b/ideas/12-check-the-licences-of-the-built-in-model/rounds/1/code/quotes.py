"""Each model's answer, and the licence text it rests on, checked word for word.

Every quote is looked up in the fetched source (cache from fetch.py) after
collapsing whitespace and stripping Markdown emphasis. A quote that is not
found is marked "NOT FOUND" and the run fails, so no answer rests on a
paraphrase.

Run: python quotes.py <cache_dir> <evidence_dir>
"""

import csv
import html
import pathlib
import re
import sys

# The three answers the idea allows, plus the split the evidence forced on buffalo_l.
FREE, REPLACE, LABEL = "free to use", "replace", "no free option: label"

# (model, part, its job in PixlStash, source key, quote)
QUOTES = [
    # 1. buffalo_l
    ("buffalo_l", "whole pack", "default face pack", "insightface_readme",
     "The training data containing the annotation (and the models trained with these data) are available for "
     "non-commercial research purposes only."),
    ("buffalo_l", "whole pack", "default face pack", "insightface_readme",
     "Both manual-downloading models from our github repo and auto-downloading models with our python-library "
     "follow the above license policy(which is for non-commercial research purposes only)."),
    ("buffalo_l", "whole pack", "default face pack", "insightface_pkg_readme",
     "The pretrained models provided with this library are for non-commercial research only, whether downloaded "
     "automatically or manually."),
    ("buffalo_l", "whole pack", "default face pack", "insightface_readme",
     "For open-sourced face recognition models (e.g., buffalo_l package), please contact"),
    ("buffalo_l", "identity (glintr100)", "replacement: AuraFace", "auraface_api", '"license:apache-2.0"'),
    ("buffalo_l", "identity (glintr100)", "replacement: AuraFace", "auraface_card",
     "has been trained on commercially and publicly available data sources to enable its usage in commercial "
     "setting"),
    ("buffalo_l", "detector, landmarks, gender/age", "still InsightFace's in the AuraFace pack", "auraface_api",
     '"rfilename":"scrfd_10g_bnkps.onnx"'),
    ("buffalo_l", "detector (candidate)", "free face detector", "mp_blazeface_full_card",
     "License: `apache-2.0` — Stated as Apache License, Version 2.0 in the bundled upstream Google model-card PDF."),
    ("buffalo_l", "detector (candidate)", "free face detector", "yunet_card", "license: bsd-3-clause"),
    ("buffalo_l", "landmarks (candidate)", "free face landmarks", "mp_facelandmarker_card",
     "478-point 3D FaceMesh V2 landmarks"),
    ("buffalo_l", "landmarks (candidate)", "free face landmarks", "mp_facelandmarker_card", "license: apache-2.0"),
    # 2. SegFormer-B5 ADE20k
    ("SegFormer-B5 ADE20k", "weights", "Studio floor segmentation", "segb5_card",
     "The license for this model can be found [here](https://github.com/NVlabs/SegFormer/blob/master/LICENSE)."),
    ("SegFormer-B5 ADE20k", "weights", "Studio floor segmentation", "segformer_license",
     "The Work and any derivative works thereof only may be used or intended for use non-commercially."),
    ("SegFormer-B5 ADE20k", "weights", "Studio floor segmentation", "segformer_license",
     "As used herein, “non-commercially” means for research or evaluation purposes only."),
    ("SegFormer-B5 ADE20k", "candidate EoMT-L", "replacement", "eomt_card", "license: mit"),
    ("SegFormer-B5 ADE20k", "candidate EoMT-L", "replacement", "eomt_license",
     "Permission is hereby granted, free of charge, to any person obtaining a copy"),
    ("SegFormer-B5 ADE20k", "training data (both)", "ADE20K images", "ade20k_terms_page",
     "Researcher shall use the Database only for non-commercial research and educational purposes."),
    # 3. SegFormer-B3 clothes
    ("SegFormer-B3 clothes", "weights", "Studio and saturation match: clothes, hair, face masks", "clothes_card",
     "license: mit"),
    ("SegFormer-B3 clothes", "weights", "Studio and saturation match: clothes, hair, face masks", "clothes_card",
     "The license for this model can be found [here](https://github.com/NVlabs/SegFormer/blob/master/LICENSE)."),
    ("SegFormer-B3 clothes", "weights", "Studio and saturation match: clothes, hair, face masks", "segformer_license",
     "The Work and any derivative works thereof only may be used or intended for use non-commercially."),
    ("SegFormer-B3 clothes", "training data", "ATR human parsing", "atr_dataset_card",
     "### Licensing Information [More Information Needed]"),
    ("SegFormer-B3 clothes", "partial candidate", "hair, skin, clothes as one class", "mp_multiclass_card",
     "`0`: `background` · `1`: `hair` · `2`: `body-skin` · `3`: `face-skin` · `4`: `clothes` · `5`: `others`"),
    ("SegFormer-B3 clothes", "partial candidate", "hair, skin, clothes as one class", "mp_multiclass_card",
     "license: apache-2.0"),
    # 4. BiSeNet
    ("facexlib BiSeNet", "code", "skin detail: hairline", "facexlib_license", "MIT License"),
    ("facexlib BiSeNet", "code", "skin detail: hairline", "facexlib_readme",
     "Note that we just provide a collection of these algorithms. You need to refer to their original LICENCEs "
     "for your intended use."),
    ("facexlib BiSeNet", "training data", "CelebAMask-HQ", "faceparsing_readme",
     "Train the model using CelebAMask-HQ dataset"),
    ("facexlib BiSeNet", "training data", "CelebAMask-HQ", "celebamaskhq_readme",
     "The CelebAMask-HQ dataset is available for non-commercial research purposes only."),
    ("facexlib BiSeNet", "training data", "CelebAMask-HQ", "celebamaskhq_readme",
     "You agree not to reproduce, duplicate, copy, sell, trade, resell or exploit for any commercial purposes, "
     "any portion of the images and any portion of derived data."),
    ("facexlib BiSeNet", "same-data sibling", "jonathandinu/face-parsing", "jd_faceparsing_card",
     "This model is licensed under terms compatible with BOTH the original"),
    ("facexlib BiSeNet", "hair candidate", "MediaPipe hair segmenter", "mp_hair_card",
     "License: `apache-2.0` — Stated as Apache License, Version 2.0 in the bundled upstream Google model-card PDF."),
    # 5. Depth Pro
    ("Depth Pro", "weights", "Studio metric depth and focal length", "depthpro_api", '"license:apple-amlr"'),
    ("Depth Pro", "weights", "Studio metric depth and focal length", "depthpro_card", "License:** Apple-ASCL"),
    ("Depth Pro", "weights (original repo)", "the -hf weights are a conversion of it", "depthpro_orig_license",
     "exclusively for Research Purposes. You agree that any Model Derivatives You may create or that may be "
     "created for You will be limited to Research Purposes as well."),
    ("Depth Pro", "weights (original repo)", "the -hf weights are a conversion of it", "depthpro_orig_license",
     "“Research Purposes” does not include any commercial exploitation, product development or use in any "
     "commercial product or service."),
    ("Depth Pro", "candidate DA3METRIC-LARGE", "metric depth", "da3metric_card", "| **License** | Apache 2.0 |"),
    ("Depth Pro", "candidate DA3METRIC-LARGE", "needs a focal length as input", "da3_readme",
     "use `metric_depth = focal * net_output / 300.`, where `focal` is the focal length in pixels"),
    ("Depth Pro", "candidate camera (focal)", "DA3-BASE / DA3-SMALL estimate the camera", "da3_readme",
     "| ✅ | ✅ | ✅ | | | | Apache 2.0 |"),
    ("Depth Pro", "not a candidate", "DA3 models with metric output in metres", "da3_readme",
     "Note that the output from `DA3NESTED-GIANT-LARGE` is already in meters."),
    ("Depth Pro", "not a candidate", "DA3 models with metric output in metres", "da3_readme",
     "| 1.40B | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | CC BY-NC 4.0 |"),
    # 6. JoyCaption
    ("JoyCaption Beta One", "weights", "long captions (opt-in)", "joycaption_api", '"LLAMA_LICENSE"'),
    ("JoyCaption Beta One", "weights", "long captions (opt-in)", "joycaption_llama_license",
     "LLAMA 3.1 COMMUNITY LICENSE AGREEMENT"),
    ("JoyCaption Beta One", "weights", "long captions (opt-in)", "joycaption_llama_license",
     "You are granted a non-exclusive, worldwide, non-transferable and royalty-free limited license"),
    ("JoyCaption Beta One", "weights", "long captions (opt-in)", "joycaption_llama_license",
     "is greater than 700 million monthly active users in the preceding calendar month, you must request a "
     "license from Meta"),
    ("JoyCaption Beta One", "weights", "long captions (opt-in)", "joycaption_llama_license",
     "prominently display “Built with Llama” on a related website, user interface, blogpost, about page, or "
     "product documentation."),
    ("JoyCaption Beta One", "author's intent", "long captions (opt-in)", "joycaption_gh_readme",
     "Released for free, open weights, no restrictions"),
    ("JoyCaption Beta One", "vision tower", "SigLIP 2 so400m", "siglip2_api", '"license:apache-2.0"'),
    # side check
    ("PixlStash anomaly tagger", "weights", "default-on quality tags", "anomaly_tagger_license",
     "to use, reproduce, distribute, copy, create derivative works of, and make modifications to the DINO "
     "Materials."),
    ("PixlStash anomaly tagger", "weights", "default-on quality tags", "anomaly_tagger_license",
     "including those related to military or warfare purposes, nuclear industries or applications, espionage, or "
     "the development or use of guns or illegal weapons."),
]

# One row per model: the answer the quotes support.
VERDICTS = [
    dict(model="buffalo_l", job="Default face pack: detect, identity, landmarks, gender/age", weights_licence=
         "InsightFace: non-commercial research only", answer=f"split: identity {REPLACE} (AuraFace); detector and landmarks {REPLACE} once a free model is "
         "tested; gender/age {LABEL}",
         free_option="AuraFace (identity, Apache-2.0, already an option); untested free detectors: BlazeFace "
                     "(Apache-2.0), YuNet (BSD-3); landmarks: MediaPipe Face Landmarker (Apache-2.0); "
                     "gender/age: none found",
         catch="4 of the 5 AuraFace files are byte-identical to buffalo_l's (see auraface_vs_buffalo_l.csv), "
               "so the AuraFace pack is still InsightFace's non-commercial detector, landmarks and gender/age. "
               "Skin detail and both Studio face uses load buffalo_l even when AuraFace is chosen."),
    dict(model="SegFormer-B5 ADE20k", job="Studio: floor segmentation",
         weights_licence="NVIDIA SegFormer licence: non-commercial (research or evaluation only)",
         answer=REPLACE, free_option="EoMT-L ADE20K (MIT), 3.7x the params, untested on Studio rooms",
         catch="Both models learned from ADE20K, whose images are for non-commercial research. The weights "
               "licence decides here, but that is a judgement, not a licence text."),
    dict(model="SegFormer-B3 clothes", job="Studio and saturation match: upper, lower, shoes, hair, face",
         weights_licence="Tagged MIT, but the card points to the NVIDIA non-commercial licence; built on "
                         "NVIDIA's non-commercial SegFormer weights",
         answer=LABEL, free_option="none with upper/lower/shoe classes; MediaPipe multiclass (Apache-2.0) has "
                                    "hair, face skin, body skin and one 'clothes' class",
         catch="The app's own plugin header calls this model 'MIT'. The ATR training data has no stated licence."),
    dict(model="facexlib BiSeNet", job="Skin detail: hairline (hair mask)",
         weights_licence="Code MIT; weights trained on CelebAMask-HQ, whose terms cover 'any portion of derived "
                         "data'", answer=f"{REPLACE} (likely)",
         free_option="MediaPipe hair segmenter (Apache-2.0); untested on hairlines",
         catch="No weights licence is stated; the restriction comes from the data terms. The app only uses the "
               "hair class, so a hair-only model can do the job if it is accurate enough."),
    dict(model="Depth Pro", job="Studio: metric depth and focal length",
         weights_licence="Apple Machine Learning Research Model licence: research only. The -hf card text says "
                         "'Apple-ASCL', the tag says apple-amlr; the original weights carry the AMLR text",
         answer=REPLACE, free_option="DA3METRIC-LARGE (Apache-2.0) for depth + DA3-BASE or DA3-SMALL "
                                      "(Apache-2.0) for the focal length",
         catch="DA3METRIC-LARGE alone does not give a focal length; it needs one. The DA3 models that output "
               "metres directly are CC BY-NC. The pair is untested (idea 13)."),
    dict(model="JoyCaption Beta One", job="Long captions (off by default)",
         weights_licence="Llama 3.1 Community Licence (shipped as LLAMA_LICENSE); SigLIP 2 vision tower Apache-2.0",
         answer=FREE, free_option="n/a",
         catch="Commercial use is allowed below 700 million monthly users, with 'Built with Llama' attribution "
               "and Meta's use policy. The survey's 'states no licence' was the missing tag, not a missing "
               "licence. The app already labels it correctly."),
]


def norm(text: str) -> str:
    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("**", "").replace("<ins>", "").replace("</ins>", "")
    text = re.sub(r"\[([^\]]*)\]\((?!https://github.com/NVlabs)[^)]*\)", r"\1", text)  # keep the one link we quote
    text = re.sub(r"[#]{2,}\s*", "### ", text)
    return re.sub(r"\s+", " ", text).strip()


def main(cache: pathlib.Path, evidence: pathlib.Path) -> None:
    from sources import SOURCES

    rows, missing = [], 0
    for model, part, job, key, quote in QUOTES:
        path = cache / f"{key}.txt"
        doc = norm(path.read_text(errors="replace")) if path.exists() else ""
        q = norm(quote)
        found = q in doc or q.replace(" |", "|").replace("| ", "|") in doc.replace(" |", "|").replace("| ", "|")
        missing += not found
        rows.append(dict(model=model, part=part, job=job, source=SOURCES[key], quote=quote,
                         verbatim="yes" if found else "NOT FOUND"))
    with (evidence / "licence_quotes.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    with (evidence / "verdicts.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(VERDICTS[0]))
        w.writeheader()
        w.writerows(VERDICTS)
    print(f"{len(rows)} quotes, {len(rows) - missing} found verbatim, {missing} not found")
    for r in rows:
        if r["verbatim"] != "yes":
            print("  NOT FOUND:", r["model"], "|", r["quote"][:90])
    if missing:
        sys.exit(1)


if __name__ == "__main__":
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    main(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]))
