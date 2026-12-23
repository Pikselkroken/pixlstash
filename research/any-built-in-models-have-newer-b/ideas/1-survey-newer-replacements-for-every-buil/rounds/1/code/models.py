"""The built-in models PixlStash ships, and the candidates surveyed against each.

The built-in list is read off the source (file and line in `where`). A built-in
that is not on Hugging Face gets its date, size and licence from a GitHub API
call (`gh`) or, failing that, from the stated source (`fixed`).
"""

# key -> GitHub API path, for built-ins hosted on GitHub.
GITHUB = {
    "laion_aesthetic": "repos/LAION-AI/aesthetic-predictor",
    "improved_aesthetic": "repos/christophschuhmann/improved-aesthetic-predictor",
    "insightface_v07": "repos/deepinsight/insightface/releases/tags/v0.7",
    "insightface_repo": "repos/deepinsight/insightface",
    "facexlib_v020": "repos/xinntao/facexlib/releases/tags/v0.2.0",
    "facexlib_repo": "repos/xinntao/facexlib",
    "mmpose_repo": "repos/open-mmlab/mmpose",
}

BUILTINS = [
    dict(key="clip", job="Picture search embedding (also the aesthetic and CLIP-IQA backbone)",
         name="CLIP ViT-B/32 laion2b_s34b_b79k", repo="laion/CLIP-ViT-B-32-laion2B-s34B-b79K",
         where="pixlstash/tagger_plugins/clip_service.py:30"),
    dict(key="minilm", job="Description (text) search embedding",
         name="all-MiniLM-L6-v2", repo="sentence-transformers/all-MiniLM-L6-v2",
         where="pixlstash/tagger_plugins/sbert.py:18"),
    dict(key="wd", job="Booru-style tags",
         name="WD ConvNeXt tagger v3", repo="SmilingWolf/wd-convnext-tagger-v3",
         where="pixlstash/tagger_plugins/wd14.py:32"),
    dict(key="florence", job="Short captions and object detection",
         name="Florence-2 base (large-ft optional)", repo="microsoft/Florence-2-base",
         where="pixlstash/tagger_plugins/florence2.py:50"),
    dict(key="joycaption", job="Long descriptive captions",
         name="JoyCaption Beta One", repo="fancyfeast/llama-joycaption-beta-one-hf-llava",
         where="pixlstash/tagger_plugins/joycaption.py:27"),
    dict(key="aesthetic", job="Aesthetic score (linear head on CLIP)",
         name="LAION aesthetic v1 (B/32) and sac+logos+ava1 L/14 head", repo=None,
         gh=["laion_aesthetic", "improved_aesthetic"],
         where="pixlstash/tasks/image_embedding_task.py:62"),
    dict(key="buffalo", job="Face detect + identity embedding (default pack)",
         name="InsightFace buffalo_l (SCRFD-10G + ArcFace R50 w600k)", repo=None,
         gh=["insightface_v07", "insightface_repo"],
         where="pixlstash/utils/insightface_model_utils.py:48"),
    dict(key="auraface", job="Face identity embedding (optional free pack)",
         name="AuraFace v1", repo="fal/AuraFace-v1",
         where="pixlstash/utils/insightface_model_utils.py:54"),
    dict(key="animeface", job="Drawn-face detection",
         name="deepghs face_detect v1.4 n (YOLOv8n)", repo="deepghs/anime_face_detection",
         where="pixlstash/inference/anime_face_detector.py:31"),
    dict(key="bisenet", job="Face parsing for skin detail (hairline)",
         name="facexlib BiSeNet", repo=None, gh=["facexlib_v020", "facexlib_repo"],
         where="pixlstash/skin_detail/face_parser.py:42"),
    dict(key="ade", job="Studio: scene segmentation (floor)",
         name="SegFormer-B5 ADE20k 640", repo="nvidia/segformer-b5-finetuned-ade-640-640",
         where="pixlstash/studio_figures/room.py:46"),
    dict(key="clothes", job="Studio / saturation match: clothes and body parsing",
         name="SegFormer-B3 clothes", repo="sayeed99/segformer_b3_clothes",
         where="pixlstash/studio_figures/figures.py:81"),
    dict(key="da2s", job="Studio: relative depth",
         name="Depth Anything V2 Small", repo="depth-anything/Depth-Anything-V2-Small-hf",
         where="pixlstash/studio_figures/room.py:51"),
    dict(key="depthpro", job="Studio: metric depth and focal length",
         name="Depth Pro", repo="apple/DepthPro-hf",
         where="pixlstash/studio_figures/room.py:50"),
    dict(key="rtmw", job="Studio: whole-body pose",
         name="RTMW-x (DWPose-style, cocktail14)", repo=None, gh=["mmpose_repo"],
         where="pixlstash/studio_figures/figures.py:87"),
]

# One row per candidate repo. `why` says what it is in a few words.
CANDIDATES = [
    # picture embedder
    dict(b="clip", repo="google/siglip2-base-patch32-256", why="SigLIP 2, same patch size"),
    dict(b="clip", repo="google/siglip2-base-patch16-224", why="SigLIP 2 base"),
    dict(b="clip", repo="facebook/PE-Core-B16-224", why="Meta Perception Encoder base"),
    dict(b="clip", repo="facebook/PE-Core-S16-384", why="Perception Encoder small"),
    dict(b="clip", repo="apple/MobileCLIP2-S2", why="MobileCLIP 2 mid"),
    dict(b="clip", repo="apple/MobileCLIP2-B", why="MobileCLIP 2 base"),
    # text embedder
    dict(b="minilm", repo="BAAI/bge-small-en-v1.5", why="BGE small"),
    dict(b="minilm", repo="Snowflake/snowflake-arctic-embed-xs", why="Arctic embed, same size"),
    dict(b="minilm", repo="Snowflake/snowflake-arctic-embed-s", why="Arctic embed small"),
    dict(b="minilm", repo="ibm-granite/granite-embedding-small-english-r2", why="Granite r2 small"),
    dict(b="minilm", repo="google/embeddinggemma-300m", why="EmbeddingGemma"),
    # tagger
    dict(b="wd", repo="SmilingWolf/wd-swinv2-tagger-v3", why="same family, SwinV2"),
    dict(b="wd", repo="SmilingWolf/wd-vit-large-tagger-v3", why="same family, ViT-L"),
    dict(b="wd", repo="SmilingWolf/wd-eva02-large-tagger-v3", why="same family, EVA02-L"),
    dict(b="wd", repo="Camais03/camie-tagger-v2", why="Camie tagger v2"),
    dict(b="wd", repo="pixai-labs/pixai-tagger-v1.0", why="PixAI tagger v1.0"),
    # small captioner
    dict(b="florence", repo="HuggingFaceTB/SmolVLM-256M-Instruct", why="SmolVLM 256M"),
    dict(b="florence", repo="HuggingFaceTB/SmolVLM2-500M-Video-Instruct", why="SmolVLM2 500M"),
    dict(b="florence", repo="LiquidAI/LFM2.5-VL-450M", why="Liquid LFM2.5-VL 450M"),
    dict(b="florence", repo="Qwen/Qwen3-VL-2B-Instruct", why="Qwen3-VL 2B"),
    dict(b="florence", repo="vikhyatk/moondream2", why="moondream 2"),
    # long captioner
    dict(b="joycaption", repo="Qwen/Qwen3-VL-4B-Instruct", why="Qwen3-VL 4B"),
    dict(b="joycaption", repo="Qwen/Qwen3-VL-8B-Instruct", why="Qwen3-VL 8B"),
    dict(b="joycaption", repo="John6666/llama-joycaption-beta-one-hf-llava-nf4", why="same model, 4-bit"),
    dict(b="joycaption", repo="LiquidAI/LFM2.5-VL-3B", why="Liquid LFM2.5-VL 3B"),
    # aesthetic
    dict(b="aesthetic", repo="discus0434/aesthetic-predictor-v2-5", why="SigLIP-based aesthetic v2.5"),
    dict(b="aesthetic", repo="fancyfeast/joyquality-siglip2-so400m-512-16-o8eg1n4c", why="JoyQuality (JoyCaption author)"),
    dict(b="aesthetic", repo="Eugeoter/waifu-scorer-v3", why="anime aesthetic head"),
    dict(b="aesthetic", repo="q-future/one-align", why="Q-Align, LMM-based"),
    # faces
    dict(b="buffalo", repo="fal/AuraFace-v1", why="already shipped as option"),
    dict(b="buffalo", repo="minchul/cvlface_adaface_ir101_webface12m", why="AdaFace IR101 (CVLFace)"),
    dict(b="buffalo", repo="deepghs/real_face_detection", why="YOLO real-face detector"),
    dict(b="auraface", repo="minchul/cvlface_adaface_vit_base_kprpe_webface12m", why="AdaFace ViT KP-RPE"),
    dict(b="animeface", repo="deepghs/yolo-face", why="deepghs YOLO face family"),
    # face parser
    dict(b="bisenet", repo="jonathandinu/face-parsing", why="SegFormer-B5 face parsing"),
    dict(b="bisenet", repo="facebook/sapiens-seg-0.3b", why="Sapiens body-part seg"),
    # segmenters
    dict(b="ade", repo="tue-mps/ade20k_semantic_eomt_large_512", why="EoMT large"),
    dict(b="ade", repo="facebook/mask2former-swin-tiny-ade-semantic", why="Mask2Former Swin-T"),
    dict(b="ade", repo="nvidia/segformer-b2-finetuned-ade-512-512", why="smaller same family"),
    dict(b="clothes", repo="mattmdjaga/segformer_b2_clothes", why="older sibling"),
    dict(b="clothes", repo="facebook/sapiens2-pose-0.4b", why="Sapiens 2 (family check)"),
    # depth
    dict(b="da2s", repo="depth-anything/DA3-SMALL", why="Depth Anything 3 small"),
    dict(b="da2s", repo="Ruicheng/moge-2-vits-normal", why="MoGe-2 ViT-S"),
    dict(b="depthpro", repo="depth-anything/DA3METRIC-LARGE", why="DA3 metric"),
    dict(b="depthpro", repo="Ruicheng/moge-2-vitl", why="MoGe-2 ViT-L (metric + focal)"),
    dict(b="depthpro", repo="Ruicheng/moge-2-vitb-normal", why="MoGe-2 ViT-B"),
    # pose
    dict(b="rtmw", repo="facebook/sapiens2-pose-0.4b", why="Sapiens 2 pose"),
    dict(b="rtmw", repo="usyd-community/vitpose-plus-base", why="ViTPose++ base"),
    dict(b="rtmw", repo="yzd-v/DWPose", why="DWPose (predecessor)"),
]
