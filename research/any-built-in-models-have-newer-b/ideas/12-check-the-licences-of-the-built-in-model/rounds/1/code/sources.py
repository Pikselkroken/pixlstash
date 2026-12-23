"""Every licence source this round reads: one key per document, and its URL.

The keys are what quotes.py cites. Hugging Face model cards, the repos' own
LICENSE files, the upstream code repos' LICENSE/README files and, where a
licence leans on the training data, that dataset's terms.
"""

HF_RAW = "https://huggingface.co/{repo}/raw/main/{path}"
HF_API = "https://huggingface.co/api/models/{repo}?blobs=true"
GH_RAW = "https://raw.githubusercontent.com/{repo}/{ref}/{path}"


def hf(repo: str, path: str = "README.md") -> str:
    return HF_RAW.format(repo=repo, path=path)


def api(repo: str) -> str:
    return HF_API.format(repo=repo)


def gh(repo: str, path: str, ref: str = "master") -> str:
    return GH_RAW.format(repo=repo, ref=ref, path=path)


SOURCES: dict[str, str] = {
    # 1. InsightFace buffalo_l (default face pack), and the SCRFD detector it shares with AuraFace
    "insightface_readme": gh("deepinsight/insightface", "README.md"),
    "insightface_pkg_readme": gh("deepinsight/insightface", "python-package/README.md"),
    "insightface_modelzoo": gh("deepinsight/insightface", "model_zoo/README.md"),
    "insightface_scrfd": gh("deepinsight/insightface", "detection/scrfd/README.md"),
    "insightface_license": gh("deepinsight/insightface", "LICENSE"),
    "auraface_api": api("fal/AuraFace-v1"),
    "auraface_card": hf("fal/AuraFace-v1"),
    # 2. SegFormer-B5 ADE20k (Studio floor) and its candidate
    "segb5_api": api("nvidia/segformer-b5-finetuned-ade-640-640"),
    "segb5_card": hf("nvidia/segformer-b5-finetuned-ade-640-640"),
    "segformer_license": gh("NVlabs/SegFormer", "LICENSE"),
    "eomt_api": api("tue-mps/ade20k_semantic_eomt_large_512"),
    "eomt_card": hf("tue-mps/ade20k_semantic_eomt_large_512"),
    "eomt_license": gh("tue-mps/eomt", "LICENSE", "master"),
    "dinov2_license": gh("facebookresearch/dinov2", "LICENSE", "main"),
    "ade20k_terms": gh("CSAILVision/ADE20K", "README.md", "main"),
    # 3. SegFormer-B3 clothes (Studio, saturation match)
    "clothes_api": api("sayeed99/segformer_b3_clothes"),
    "clothes_card": hf("sayeed99/segformer_b3_clothes"),
    "mitb3_api": api("nvidia/mit-b3"),
    "mitb3_card": hf("nvidia/mit-b3"),
    "atr_dataset_card": "https://huggingface.co/datasets/mattmdjaga/human_parsing_dataset/raw/main/README.md",
    # 4. facexlib BiSeNet face parser (skin detail)
    "facexlib_license": gh("xinntao/facexlib", "LICENSE"),
    "facexlib_readme": gh("xinntao/facexlib", "README.md"),
    "faceparsing_readme": gh("zllrunning/face-parsing.PyTorch", "README.md"),
    "faceparsing_license": gh("zllrunning/face-parsing.PyTorch", "LICENSE"),
    "celebamaskhq_readme": gh("switchablenorms/CelebAMask-HQ", "README.md"),
    "jd_faceparsing_api": api("jonathandinu/face-parsing"),
    "jd_faceparsing_card": hf("jonathandinu/face-parsing"),
    # Google MediaPipe segmenters, a free candidate for the hair and clothes masks
    "mp_hair_api": api("litert-community/MediaPipe-ImageSegmenter-Hair"),
    "mp_hair_card": hf("litert-community/MediaPipe-ImageSegmenter-Hair"),
    "mp_multiclass_api": api("litert-community/MediaPipe-ImageSegmenter-Selfie-Multiclass"),
    "mp_multiclass_card": hf("litert-community/MediaPipe-ImageSegmenter-Selfie-Multiclass"),
    "ade20k_terms_page": "https://ade20k.csail.mit.edu/terms",
    # Free candidates for the buffalo_l parts AuraFace does not replace (detector, landmarks)
    "mp_blazeface_full_card": hf("litert-community/MediaPipe-FaceDetector-BlazeFace-Full-Range"),
    "mp_facelandmarker_card": hf("litert-community/MediaPipe-FaceLandmarker"),
    "yunet_card": hf("litert-community/YuNet-Face-LiteRT"),
    # 5. Depth Pro (Studio metric depth and focal length) and its candidate
    "depthpro_api": api("apple/DepthPro-hf"),
    "depthpro_card": hf("apple/DepthPro-hf"),
    "depthpro_license": gh("apple/ml-depth-pro", "LICENSE", "main"),
    # DepthPro-hf has no LICENSE file; it is a conversion of apple/DepthPro, which has one.
    "depthpro_orig_api": api("apple/DepthPro"),
    "depthpro_orig_license": hf("apple/DepthPro", "LICENSE"),
    "da3metric_api": api("depth-anything/DA3METRIC-LARGE"),
    "da3metric_card": hf("depth-anything/DA3METRIC-LARGE"),
    "da3_readme": gh("ByteDance-Seed/Depth-Anything-3", "README.md", "main"),
    # 6. JoyCaption Beta One (long captions)
    "joycaption_api": api("fancyfeast/llama-joycaption-beta-one-hf-llava"),
    "joycaption_card": hf("fancyfeast/llama-joycaption-beta-one-hf-llava"),
    "joycaption_llama_license": hf("fancyfeast/llama-joycaption-beta-one-hf-llava", "LLAMA_LICENSE"),
    "joycaption_gh_readme": gh("fpgaminer/joycaption", "README.md", "main"),
    "llama31_license": gh("meta-llama/llama-models", "models/llama3_1/LICENSE", "main"),
    "siglip2_api": api("google/siglip2-so400m-patch14-384"),
    # Side check: the default-on PixlStash anomaly tagger, which the survey did not list
    "anomaly_tagger_api": api("PersonalJeebus/pixlvault-anomaly-tagger"),
    "anomaly_tagger_license": hf("PersonalJeebus/pixlvault-anomaly-tagger", "LICENSE.md"),
}
