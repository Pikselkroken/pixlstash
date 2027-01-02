"""Known base models - the folding table behind base-model tab-completion.

``model.base_model`` is **free text** and stays that way (see ``hub/schema.py``:
an enum would reject every model that ships after this release). This module
never constrains what can be stored. It does two jobs:

* **folds** an arriving string to a canonical label, so a caller that wants
  ``sdxl_base_v1-0``, ``SDXL``, ``sdxl base`` and ``stable diffusion xl`` to
  group as one rather than four can ask for that;
* **seeds tab-completion** with models we already know about, so the field is
  useful on a fresh install with an empty library.

**The shelf stores what this module identified, beside the raw column.**
:func:`identify` matches a file's evidence - the base model its metadata
declares, and its filename - against this table, and the scanner writes the
answer to ``model.base_model_canonical`` with where it came from in
``model.base_model_source``. The shelf's *Base model* sort and filter run on
``COALESCE(base_model_canonical, base_model)``. ``base_model`` itself is never
rewritten: it is the trainer's own string and the evidence a better matcher in
a later release would want to re-read. ``GET /adapters`` and ``GET
/checkpoints`` still carry :func:`fold`'s answer as ``base_model_folded`` for a
row nothing has identified yet, and ``GET /models/base-models`` serves
:func:`completions` to the *Set base model* field.

An unrecognised string is not an error. It is stored verbatim, displayed
verbatim, and - the moment it lands on a ``model`` row - becomes a completion
target like any other. That is why there is no user-base-model table: the user's
own list is ``SELECT DISTINCT base_model FROM model``, which is already written
by the time it matters. Callers pass it to :func:`completions` as *extra*.

**Spacing and case are normalised away, never enumerated.** :func:`_norm` maps
``Z-Image Turbo``, ``z image turbo``, ``Z_Image_Turbo``, ``ZIMAGETURBO`` and
``z.image.turbo`` onto one key, so the alias lists below carry only genuinely
different strings: Civitai ``baseModel`` labels, kohya ``ss_base_model_version``
values, HuggingFace repo ids and vendor codenames. Adding a spacing or case
variant to an alias list means the normaliser was bypassed somewhere.

**Evidence is ranked by quality, not by where it came from.** An exact
normalised match from any source beats a fuzzy one from any source; within a
tier the file's declared metadata beats its filename (:data:`SOURCE_RANK`). A
person's value (``user``) outranks every scan, so nothing here clobbers it.
Civitai's by-hash answer (``civitai``, written only when the owner asks for an
online lookup) sits between a declaration and a filename match.

**Containment for filenames, edit distance for declared values, never the
reverse.** A filename is a soup of tokens (``ilxl_example_v3_fp16-000012``) where
only containment means anything; a declared value is one person's attempt at
one name, where a typo is plausible. Containment is safe to apply only under
two guards: the **longest alias wins**, because ``flux`` is a substring of
``flux2`` and the shorter would file every FLUX.2 adapter under FLUX.1, and an
alias shorter than :data:`_MIN_CONTAINED_ALIAS` never matches by containment
at all, so ``mj`` and ``sd3`` do not fire off an incidental substring, and nor
does an alias that is an ordinary word (:data:`_NOT_CONTAINED`: ``pony`` in
``ponytail``), which only counts as a whole filename token. A fuzzy
answer is still an answer the shelf marks as guessed. Stdlib ``difflib`` is
enough at this table's size; ``rapidfuzz`` would buy speed nobody waits on.

**``family`` is architecture, the canonical name is compatibility.** A Pony V6
adapter *loads* on SDXL and produces mush; Pony V7 moved to AuraFlow, so a V6
adapter will not load on V7 at all despite the shared name. Grouping by name
gets both cases wrong, which is why family is stored rather than derived.
``modality`` keeps a clone's companion proposals from crossing from image to
video (or back), and lets the clone dialog say a LoRA was trained for the
other kind of model.

This is code and not a table, on the same ruling made for the built-in tagger
models (``tagger_plugins/registry.py``): a declaration maintained beside the
parser that consumes it, which a database copy could only fall out of sync with.

**Maintaining it.** The table grows with PixlStash releases, never from what
sits on one machine's disk: review it before cutting a release
(``docs/release-test-plan.md``) and add what has shipped since. A new entry
carries a canonical label a person would recognise, its ``family`` (load
compatibility, which is not derivable from the name - see Pony V6 vs V7 above),
its ``modality``, and only aliases that differ in letters or digits. Every new
entry or alias is user-visible, because files already on a shelf are identified
by it on their next scan, so it gets a ``changelog.d/`` fragment. An alias two
entries claim stops the server booting (:func:`_build_index`), by design.
"""

from __future__ import annotations

import difflib
import functools
import re
from typing import Iterable, Mapping, Optional

from pixlstash.utils.model_utils import derive_model_name

# Canonical label -> {family, modality, aliases} and the tile it draws.
#
# Aliases are matched normalised (see _norm), so DO NOT add spacing or casing
# variants - only strings that differ in their letters and digits.
#
# The tile a model with no icon wears on a workflow card (:func:`model_tile`):
# ``mark`` is the short name people write for the model, on one or two lines
# read together (SD over 3.5 reads SD3.5), acronyms in capitals and words in
# title case; ``role`` is the tab that tells same-named releases apart (BASE,
# REFI, EDIT, RAW, HD); ``few_step`` puts a bolt on the tab instead;
# ``file_version`` takes the second line from the filename (Qwen 2511);
# ``maker`` picks the tile colour from :data:`MAKERS` and its glyph from
# :data:`MAKER_GLYPHS`, or ``icon`` one of the owner's from
# :data:`FAMILY_ICONS`. A release prints ``band`` (else the mark's first line)
# across a band and ``version`` (else the mark's second line, or with
# ``file_version`` the filename's) beside the glyph (:func:`release_lines`),
# and so do its fine-tunes and LoRAs, told apart by the tab
# (:func:`model_tile`). A release with no glyph wears ``letters`` in its place, else
# its name's first two capitals or first two letters (:func:`glyph_letters`).
# Every ``mark`` line must fit the card's 32px tile's 28px line at
# 8.25px, and no band be wider than "Chroma", which
# ``frontend/e2e/specs/model-tile-names.spec.js`` measures in Chromium; a
# fine-tune's own second line is not measured.
# Closed models carry none: they never exist as files.
KNOWN_BASE_MODELS: dict[str, dict] = {
    # --- Stable Diffusion line ---------------------------------------------
    "SD 1.5": {
        "family": "sd15",
        "modality": "image",
        "mark": ["SD", "1.5"],
        "maker": "Stability AI",
        "aliases": [
            "sd15",
            "sd v1-5",
            "stable diffusion 1.5",
            "runwayml/stable-diffusion-v1-5",
            "v1-5-pruned",
            "stable-diffusion-v1",
            "sd_v1",
            "stable-diffusion-v1-4",
        ],
    },
    "SD 2.1": {
        "family": "sd21",
        "modality": "image",
        "mark": ["SD", "2.1"],
        "maker": "Stability AI",
        "aliases": [
            "sd21",
            "sd v2-1",
            "stable diffusion 2.1",
            "stabilityai/stable-diffusion-2-1",
            "stable-diffusion-v2-512",
            "stable-diffusion-v2-768-v",
            "sd_v2",
            "SD 2.1 768",
        ],
    },
    "SDXL 1.0": {
        "family": "sdxl",
        "modality": "image",
        "mark": ["SDXL", "1.0"],
        "maker": "Stability AI",
        "aliases": [
            "sdxl",
            "sdxl base",
            "sdxl_base_v1-0",
            "sd_xl",
            "stable diffusion xl",
            "stabilityai/stable-diffusion-xl-base-1.0",
            "stable-diffusion-xl-v1-base",
            "sdxl-base-0.9",
            "stable-diffusion-xl-base-0.9",
        ],
    },
    "SD 3.5": {
        "family": "sd35",
        "modality": "image",
        "mark": ["SD", "3.5"],
        "maker": "Stability AI",
        "aliases": [
            "sd35",
            "sd3.5",
            "sd3",
            "stable diffusion 3.5",
            "stabilityai/stable-diffusion-3.5-large",
            "sd3.5 large",
            "sd3.5 large turbo",
            "sd3.5 medium",
            "stable-diffusion-3-5-large",
            "stable-diffusion-3.5-medium",
        ],
    },
    # --- FLUX and descendants ----------------------------------------------
    "FLUX.1 dev": {
        "family": "flux1",
        "modality": "image",
        "mark": ["F1D"],
        "version": "1",
        "band": "Dev",
        "maker": "Black Forest Labs",
        "aliases": [
            "flux1d",
            "flux.1 d",
            "flux dev",
            "flux1",
            "black-forest-labs/FLUX.1-dev",
        ],
    },
    "FLUX.1 schnell": {
        "family": "flux1",
        "modality": "image",
        "mark": ["F1S"],
        "version": "1",
        "band": "Schnell",
        "few_step": True,
        "maker": "Black Forest Labs",
        "aliases": [
            "flux1s",
            "flux.1 s",
            "flux schnell",
            "black-forest-labs/FLUX.1-schnell",
        ],
    },
    "FLUX.2": {
        "family": "flux2",
        "modality": "image",
        "mark": ["Flux", "2"],
        "maker": "Black Forest Labs",
        "aliases": [
            "flux2",
            "flux 2 dev",
            "flux.2 dev",
            "black-forest-labs/FLUX.2-dev",
            "Flux.2 D",
        ],
    },
    # The small FLUX.2s: a 4-step distilled build and an undistilled base, at
    # 4B and 9B. Named apart for the tile, but in FLUX.2's family: a family
    # is part of a workflow's identity, and Klein runs have always been flux2.
    "FLUX.2 Klein": {
        "family": "flux2",
        "modality": "image",
        "mark": ["Flux", "Klein"],
        "version": "2",
        "band": "Klein",
        "few_step": True,
        "maker": "Black Forest Labs",
        "aliases": [
            "flux2klein",
            # ai-toolkit's header value (`ss_base_model_version`) for Klein runs.
            "flux2_klein_4b",
            "flux2_klein_9b",
            "Flux.2 Klein 4B-base",
            "Flux.2 Klein 9B-base",
            "flux2_klein_base_4b",
            "flux2_klein_base_9b",
            "black-forest-labs/FLUX.2-klein-4B",
            "black-forest-labs/FLUX.2-klein-9B",
        ],
    },
    "Chroma1 HD": {
        "family": "chroma",
        "modality": "image",
        "mark": ["CHRO"],
        "band": "Chroma",
        "role": "HD",
        "icon": "chroma",
        "aliases": [
            "chroma",
            "chroma1",
            "chroma hd",
            "chroma unlocked",
            "lodestones/Chroma1-HD",
        ],
    },
    "Chroma1 Base": {
        "family": "chroma",
        "modality": "image",
        "mark": ["CHRO"],
        "band": "Chroma",
        "role": "BASE",
        "icon": "chroma",
        "aliases": ["chroma1base", "lodestones/Chroma1-Base"],
    },
    "Chroma1 Radiance": {
        "family": "chroma",
        "modality": "image",
        "mark": ["CHRO"],
        "band": "Chroma",
        "icon": "chroma",
        "aliases": ["chroma radiance", "lodestones/Chroma1-Radiance"],
    },
    # --- Alibaba ------------------------------------------------------------
    "Z-Image Turbo": {
        "family": "zimage",
        "modality": "image",
        "mark": ["ZIT"],
        "letters": "Z",
        "few_step": True,
        "maker": "Alibaba",
        # `zit`: the community's short name, matched only as a whole filename
        # token (shorter than `_MIN_CONTAINED_ALIAS`), as in `clementine-zit`.
        "aliases": ["zimageturbo", "zit", "Tongyi-MAI/Z-Image-Turbo"],
    },
    # Bare "zimage" resolves here, not to Turbo: the unqualified string most
    # often means the family, and Base is the fine-tuning target. Turbo has to
    # be asked for by name.
    "Z-Image Base": {
        "family": "zimage",
        "modality": "image",
        "mark": ["ZIB"],
        "letters": "Z",
        "maker": "Alibaba",
        "aliases": ["zimagebase", "zimage", "zib", "Tongyi-MAI/Z-Image-Base"],
    },
    "Z-Image Edit": {
        "family": "zimage",
        "modality": "image",
        "mark": ["ZI"],
        "letters": "Z",
        "role": "EDIT",
        "maker": "Alibaba",
        "aliases": ["zimageedit", "Tongyi-MAI/Z-Image-Edit"],
    },
    "Qwen-Image": {
        "family": "qwen",
        "modality": "image",
        "mark": ["Qwen"],
        "file_version": True,
        "maker": "Qwen",
        "aliases": ["qwen", "qwenimage", "Qwen/Qwen-Image"],
    },
    "Qwen-Image-Edit": {
        "family": "qwen",
        "modality": "image",
        "mark": ["Qwen"],
        "role": "EDIT",
        "file_version": True,
        "maker": "Qwen",
        "aliases": [
            "qwenimageedit",
            "Qwen/Qwen-Image-Edit",
            "Qwen-Image-Edit-2509",
            "Qwen-Image-Edit-2511",
            "Qwen-Image-Edit-Plus",
            # SimpleTuner numbers the same three releases.
            "qwen_image-edit-v1",
            "qwen_image-edit-v2",
            "qwen_image-edit-v3",
        ],
    },
    "Wan 2.2": {
        "family": "wan",
        "modality": "video",
        "mark": ["Wan", "2.2"],
        "maker": "Alibaba",
        "aliases": [
            "wan22",
            "wan2.2",
            "wan video",
            "wan video 14b",
            "Wan-AI/Wan2.2-T2V-A14B",
            "Wan Video 2.2 T2V-A14B",
            "Wan Video 2.2 I2V-A14B",
            "Wan Video 2.2 TI2V-5B",
            # ai-toolkit's header values (`ss_base_model_version`).
            "wan_2.2_14b",
            "wan22_14b_i2v",
            "wan_2.2_5b",
        ],
    },
    "Wan 2.7": {
        "family": "wan",
        "modality": "video",
        "mark": ["Wan", "2.7"],
        "maker": "Alibaba",
        "aliases": [
            "wan27",
            "wan2.7",
            "Wan Video 2.7",
            "Wan Image 2.7",
        ],
    },
    # --- Krea ----------------------------------------------------------------
    "Krea 2 Raw": {
        "family": "krea2",
        "modality": "image",
        "mark": ["Krea", "2"],
        "role": "RAW",
        "maker": "Krea",
        "aliases": ["krea2raw", "krea raw"],
    },
    "Krea 2 Turbo": {
        "family": "krea2",
        "modality": "image",
        "mark": ["Krea", "2"],
        "few_step": True,
        "maker": "Krea",
        "aliases": ["krea2turbo", "krea turbo"],
    },
    "Krea 2": {
        "family": "krea2",
        "modality": "image",
        "mark": ["Krea", "2"],
        "maker": "Krea",
        "aliases": ["krea2", "krea"],
    },
    # --- Tencent --------------------------------------------------------------
    "HunyuanImage 3.0": {
        "family": "hunyuan_image",
        "modality": "image",
        "mark": ["HUNY", "3.0"],
        "maker": "Tencent Hunyuan",
        "aliases": ["hunyuanimage", "hunyuanimage3"],
    },
    "HunyuanVideo 1.5": {
        "family": "hunyuan_video",
        "modality": "video",
        "mark": ["HUNY", "1.5"],
        "maker": "Tencent Hunyuan",
        "aliases": ["hunyuanvideo", "hunyuan", "tencent/HunyuanVideo"],
    },
    # --- Lightricks -----------------------------------------------------------
    "LTX-2.3": {
        "family": "ltx2",
        "modality": "video",
        "mark": ["LTXV", "2.3"],
        "maker": "Lightricks",
        "aliases": [
            "ltx23",
            "ltxv2",
            "ltx2",
            "LTXV 2.3",
        ],
    },
    "LTXV 13B": {
        "family": "ltxv",
        "modality": "video",
        "mark": ["LTXV", "13B"],
        "maker": "Lightricks",
        "aliases": ["ltxv", "ltx video", "ltx", "Lightricks/LTX-Video"],
    },
    # --- MiniMax --------------------------------------------------------------
    "MiniMax H3": {
        "family": "minimax_h3",
        "modality": "video",
        "mark": ["MINI", "H3"],
        "maker": "MiniMax",
        "aliases": [],
    },
    # MiniMax's own still-image model (2026-11), not H3 video drawing a frame:
    # ComfyUI loads it as another architecture (`minimax_h3_image`), so an H3
    # video LoRA is no LoRA for it.
    "MiniMax H3 Image": {
        "family": "minimax_h3_image",
        "modality": "image",
        "mark": ["MINI", "H3I"],
        "maker": "MiniMax",
        "aliases": ["MiniMaxAI/MiniMax-H3-Image"],
    },
    # --- OpenMOSS -------------------------------------------------------------
    "MOSS-Image": {
        "family": "moss_image",
        "modality": "image",
        "mark": ["MOSS"],
        "aliases": [],
    },
    # --- SDXL-architecture community bases ------------------------------------
    # family='sdxl' is the load-compatibility fact; the canonical name is the
    # works-properly fact. Both are needed and neither implies the other.
    "Pony Diffusion V6 XL": {
        "family": "sdxl",
        "modality": "image",
        "mark": ["PDXL"],
        "icon": "pony",
        "aliases": ["pony", "ponyv6", "pony xl", "ponydiffusionv6xl"],
    },
    "Pony V7": {
        "family": "auraflow",
        "modality": "image",
        "mark": ["Pony"],
        "version": "V7",
        "icon": "pony",
        "aliases": ["ponyv7", "pony diffusion v7"],
    },
    "Illustrious XL": {
        "family": "sdxl",
        "modality": "image",
        "mark": ["ILXL"],
        "icon": "illustrious",
        "aliases": [
            "illustrious",
            "illustriousxl",
            "ilxl",
            "Illustrious 0.1",
            "Illustrious 1.0",
            "Illustrious 1.1",
            "Illustrious 2.0",
            "Illustrious-XL-v0.1",
            "Illustrious-XL-v1.0",
            "Illustrious-XL-v1.1",
            "Illustrious-XL-v2.0",
        ],
    },
    "NoobAI-XL": {
        "family": "sdxl",
        "modality": "image",
        "mark": ["Noob"],
        "aliases": [
            "noobai",
            "noobaixl",
            "NoobAI 1.0",
            "NoobAI 1.1",
            "NoobAI-XL-1.0",
            "NoobAI-XL-1.1",
        ],
    },
    "Animagine XL": {
        "family": "sdxl",
        "modality": "image",
        "mark": ["ANIM"],
        "aliases": [
            "animagine",
            "animaginexl",
            "Animagine 3.1",
            "Animagine 4.0",
            "animagine-xl-3.1",
            "animagine-xl-4.0",
        ],
    },
    # --- Other open bases ------------------------------------------------------
    "AuraFlow": {
        "family": "auraflow",
        "modality": "image",
        "mark": ["Aura"],
        "maker": "fal",
        "aliases": [
            "auraflow",
            "fal/AuraFlow",
            "AuraFlow-v0.1",
            "AuraFlow-v0.2",
            "AuraFlow-v0.3",
        ],
    },
    "Sana": {
        "family": "sana",
        "modality": "image",
        "mark": ["Sana"],
        "maker": "NVIDIA",
        "aliases": ["sana", "nvidia sana"],
    },
    "HiDream-I1": {
        "family": "hidream",
        "modality": "image",
        "mark": ["HIDR", "I1"],
        "aliases": ["hidream", "hidreami1"],
    },
    "Lumina-Image 2.0": {
        "family": "lumina",
        "modality": "image",
        "mark": ["LUMI", "2.0"],
        "band": "Lumina",
        "aliases": [
            "lumina",
            "luminaimage",
            "lumina2",
        ],
    },
    "Kolors": {
        "family": "kolors",
        "modality": "image",
        "mark": ["KOLO"],
        "band": "Kolors",
        "maker": "Kuaishou Kolors",
        "aliases": ["kolors", "kwai kolors"],
    },
    "PixArt-Sigma": {
        "family": "pixart",
        "modality": "image",
        "mark": ["PIXA"],
        "band": "PixArt",
        "aliases": ["pixart", "pixartsigma"],
    },
    # ByteDance's video and image restoration model, loaded by its own nodes
    # rather than a checkpoint loader.
    "SeedVR2": {
        "family": "seedvr2",
        "modality": "video",
        "mark": ["Seed", "VR2"],
        "version": "2",
        "band": "SeedVR",
        "maker": "ByteDance",
        "aliases": [
            "seedvr2",
            "ByteDance-Seed/SeedVR2-3B",
            "ByteDance-Seed/SeedVR2-7B",
        ],
    },
    # Ideogram's open-weights releases (its own fp8, nf4 and int8 files, a
    # Comfy-Org repackage, LoRAs), 4.6 among them: its files already read as
    # Ideogram 4, and `ideogram4.6` is the arch ai-toolkit writes into a 4.6
    # LoRA's header. Ideogram 3.0 below is cloud-only.
    "Ideogram 4": {
        "family": "ideogram",
        "modality": "image",
        "mark": ["IDEO", "4"],
        "maker": "Ideogram",
        "aliases": [
            "ideogram4",
            "ideogram v4",
            "ideogram4.6",
            "Ideogram 4.0",
        ],
    },
    # --- Closed / API-only -----------------------------------------------------
    # Recorded so an image can be tagged with its origin. family='closed' is the
    # marker for "never trained against locally": nothing attaches an adapter to
    # one of these, and UI that implies local loading must filter them out.
    "GPT Image 2": {
        "family": "closed",
        "modality": "image",
        "aliases": ["gptimage2", "gpt-image"],
    },
    "Nano Banana Pro": {
        "family": "closed",
        "modality": "image",
        "aliases": ["nanobananapro", "nano banana", "nanobanana2"],
    },
    "Midjourney V8.1": {
        "family": "closed",
        "modality": "image",
        "aliases": ["midjourney", "mj", "mjv8"],
    },
    "Ideogram 3.0": {
        "family": "closed",
        "modality": "image",
        "aliases": ["ideogram", "ideogram3"],
    },
    "Imagen 4": {
        "family": "closed",
        "modality": "image",
        "aliases": ["imagen", "imagen4"],
    },
    "Seedream 4.5": {
        "family": "closed",
        "modality": "image",
        "aliases": ["seedream", "seedream45"],
    },
    "MAI-Image 2.5": {
        "family": "closed",
        "modality": "image",
        "aliases": ["maiimage", "mai image"],
    },
}


# Architecture family -> the support-file layouts it loads, per support kind.
#
# The one bridge between the two ``family`` vocabularies: the base-model
# families above and the tensor layouts `adapter_header.family_from_header`
# stores on a VAE or text encoder (``vae_4ch``, ``vae_16ch``, ``clip_l``,
# ``clip_h``, ``clip_g``, ``t5_xxl``, ``umt5_xxl``). It is a **declaration, not
# evidence**: a layout that fits says the file will load, not that it was made
# for this family (SD 1.5's and SDXL's VAEs share ``vae_4ch``, FLUX's and SD
# 3.5's share ``vae_16ch``, and neither pair is interchangeable), so `propose_companions` reaches for it only when no recipe
# answers and labels what it proposes as coming from here.
#
# Only what that vocabulary can say, and only what is certain. A family whose
# companion has no recognised layout (FLUX.2, Qwen-Image, Krea 2, the Qwen and
# Gemma encoders, the 3D video VAEs) declares that kind not at all rather than
# something close, Chroma declares no VAE because Radiance needs none, and Wan
# is left out until every release in its family is known to load UMT5-XXL.
COMPANION_LAYOUTS: dict[str, dict[str, frozenset[str]]] = {
    "sd15": {"vae": frozenset({"vae_4ch"}), "text_encoder": frozenset({"clip_l"})},
    "sd21": {"vae": frozenset({"vae_4ch"}), "text_encoder": frozenset({"clip_h"})},
    "sdxl": {
        "vae": frozenset({"vae_4ch"}),
        "text_encoder": frozenset({"clip_l", "clip_g"}),
    },
    "sd35": {
        "vae": frozenset({"vae_16ch"}),
        "text_encoder": frozenset({"clip_l", "clip_g", "t5_xxl"}),
    },
    "flux1": {
        "vae": frozenset({"vae_16ch"}),
        "text_encoder": frozenset({"clip_l", "t5_xxl"}),
    },
    "chroma": {"text_encoder": frozenset({"t5_xxl"})},
    "zimage": {"vae": frozenset({"vae_16ch"})},
    "hidream": {
        "vae": frozenset({"vae_16ch"}),
        "text_encoder": frozenset({"clip_l", "clip_g", "t5_xxl"}),
    },
    "pixart": {"vae": frozenset({"vae_4ch"}), "text_encoder": frozenset({"t5_xxl"})},
    "auraflow": {"vae": frozenset({"vae_4ch"})},
    "kolors": {"vae": frozenset({"vae_4ch"})},
}

# Family -> what a person calls it. What a list narrowed by family shows, so
# "Krea 2" stands for Krea 2, Krea 2 Raw and Krea 2 Turbo alike.
FAMILY_LABELS: dict[str, str] = {
    "sd15": "SD 1.5",
    "sd21": "SD 2.1",
    "sdxl": "SDXL",
    "sd35": "SD 3.5",
    "flux1": "FLUX.1",
    "flux2": "FLUX.2",
    "chroma": "Chroma",
    "zimage": "Z-Image",
    "qwen": "Qwen-Image",
    "wan": "Wan",
    "krea2": "Krea 2",
    "hunyuan_image": "HunyuanImage",
    "hunyuan_video": "HunyuanVideo",
    "ltx2": "LTX-2",
    "ltxv": "LTXV",
    "auraflow": "AuraFlow",
    "sana": "Sana",
    "hidream": "HiDream",
    "lumina": "Lumina",
    "kolors": "Kolors",
    "pixart": "PixArt",
    "ideogram": "Ideogram 4",
    "seedvr2": "SeedVR2",
    "minimax_h3": "MiniMax H3",
    "minimax_h3_image": "MiniMax H3 Image",
    "moss_image": "MOSS-Image",
    "closed": "Closed models",
}


def _norm(value: str) -> str:
    """Fold case, spacing and punctuation away. The whole spacing axis dies here."""
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _build_index() -> dict[str, str]:
    """normalised alias -> canonical label.

    A collision is the one way this module can silently corrupt the shelf - two
    entries claiming one alias would make folding depend on dict order - so it
    raises at import rather than picking a winner.
    """
    index: dict[str, str] = {}
    for canonical, info in KNOWN_BASE_MODELS.items():
        for candidate in (canonical, *info["aliases"]):
            key = _norm(candidate)
            existing = index.get(key)
            if existing is not None and existing != canonical:
                raise ValueError(
                    f"alias collision: {candidate!r} claimed by both "
                    f"{existing!r} and {canonical!r}"
                )
            index[key] = canonical
    return index


_ALIAS_INDEX = _build_index()


def fold(raw: Optional[str]) -> Optional[str]:
    """Return the canonical label for *raw*, or ``None`` if we do not know it.

    Exact-normalised only, and therefore safe to apply without asking. Anything
    less certain belongs in :func:`suggest`.
    """
    if not raw:
        return None
    return _ALIAS_INDEX.get(_norm(raw))


def family_of(raw: Optional[str]) -> Optional[str]:
    """Return the architecture family *raw* folds to, or ``None``.

    Exact-normalised through :func:`fold`, so it is as safe to apply as a fold.
    """
    label = fold(raw)
    return KNOWN_BASE_MODELS[label]["family"] if label else None


def modality_of(raw: Optional[str]) -> Optional[str]:
    """Return ``"image"`` or ``"video"`` for what *raw* folds to, or ``None``."""
    label = fold(raw)
    return KNOWN_BASE_MODELS[label]["modality"] if label else None


def family_label(family: Optional[str]) -> Optional[str]:
    """What a person calls *family* (``krea2`` -> ``Krea 2``), or ``None``."""
    return FAMILY_LABELS.get(family) if family else None


_FAMILY_BY_LABEL = {_norm(label): family for family, label in FAMILY_LABELS.items()}


def family_named(value: Optional[str]) -> Optional[str]:
    """The family *value* names: a family, its label, or any base model in it.

    So a filter given ``Krea 2``, ``krea2`` or ``Krea 2 Turbo`` narrows to the
    same family. ``None`` when it names none.
    """
    if not value:
        return None
    if value in FAMILY_LABELS:
        return value
    return _FAMILY_BY_LABEL.get(_norm(value)) or family_of(value)


# Where a stored canonical label came from, highest first. The scanner writes a
# new answer only when its source outranks the stored one, within one scan and
# across scans alike, so a rescan can upgrade a filename guess to a declared
# match and nothing it finds can replace what a person typed. `civitai` is
# Civitai's answer for these exact bytes, looked up by hash when the owner asks:
# better than any filename, but a third party's word, so the file's own header
# still outranks it. Only the order matters; ranks are compared, never stored.
SOURCE_USER = "user"
SOURCE_DECLARED = "declared"
SOURCE_CIVITAI = "civitai"
SOURCE_FILENAME = "filename"
SOURCE_DECLARED_FUZZY = "declared_fuzzy"
SOURCE_FILENAME_FUZZY = "filename_fuzzy"

SOURCE_RANK = {
    SOURCE_USER: 6,
    SOURCE_DECLARED: 5,
    SOURCE_CIVITAI: 4,
    SOURCE_FILENAME: 3,
    SOURCE_DECLARED_FUZZY: 2,
    SOURCE_FILENAME_FUZZY: 1,
}

# An alias shorter than this never matches by containment: `mj` and `sd3` are
# incidental substrings of too many filenames to mean anything inside one.
_MIN_CONTAINED_ALIAS = 4

# Aliases long enough for that floor that are still ordinary words or word
# pieces (`ponytail`, `sanae`, `illumination`), so they never match INSIDE a
# filename word. They still match as a whole filename token, and as declared
# metadata. Normalised keys. Distinctive names such as `qwen` and `hunyuan`
# are deliberately not here.
_NOT_CONTAINED = frozenset({"pony", "sana", "lumina", "krea", "chroma"})

# How close a declared value has to be to an alias to be read as a typo of it.
# Applied, not offered, so it is stricter than :func:`suggest`'s cutoff.
_DECLARED_FUZZY_CUTOFF = 0.88
_SUGGEST_CUTOFF = 0.8

# The version numbers in a normalised key, each with an `i` or `o` in front of
# it: that letter is all that tells `hidreamo1` from `hidreami1`. Any other
# letter belongs to the name, where it may be the typo.
_VERSION_MARK_RE = re.compile(r"([io])?([0-9]+)")
# The number format a checkpoint is stored in (`flux2devfp8`) is no version.
_PRECISION_RE = re.compile(r"(?:fp|bf|int|nf)[0-9]+")

# A declared value can carry the file's own type after a slash
# (`stable-diffusion-xl-v1-base/lora`); only the part before it names a model.
_ARCHITECTURE_SUFFIX_RE = re.compile(
    r"/(?:lora|lycoris|lokr|loha|dora|adapter|textual-inversion|ti|"
    r"controlnet|control)\s*$",
    re.IGNORECASE,
)

# What a filename is split on before its tokens are folded one by one.
_FILENAME_SEPARATORS_RE = re.compile(r"[\s_.\-]+")

# Alias keys, longest first, so containment tries `flux2` before anything it
# contains. Built once: the table is fixed for the life of the process.
_ALIASES_LONGEST_FIRST = sorted(_ALIAS_INDEX, key=len, reverse=True)


def rank(source: Optional[str]) -> int:
    """How much a stored source is worth; ``0`` for none or an unknown one."""
    return SOURCE_RANK.get(source or "", 0)


def _contained(
    key: str, min_alias: int, skip: frozenset[str] = frozenset()
) -> list[str]:
    """Canonical labels whose alias occurs inside *key*, longest alias first.

    Aliases in *skip* are not tried.
    """
    hits: list[str] = []
    for alias in _ALIASES_LONGEST_FIRST:
        if len(alias) < min_alias:
            # Sorted longest first, so every alias after this one is shorter.
            break
        if alias in key and alias not in skip:
            canonical = _ALIAS_INDEX[alias]
            if canonical not in hits:
                hits.append(canonical)
    return hits


def _scored(
    key: str, cutoff: float, aliases: Mapping[str, str] = _ALIAS_INDEX
) -> list[tuple[float, str]]:
    """``(similarity, canonical label)`` at or above *cutoff*, closest first.

    One entry per label, at its closest alias. Ties keep table order, so the
    caller can see a tie rather than have ``difflib`` break it silently.
    """
    best: dict[str, float] = {}
    for alias, canonical in aliases.items():
        ratio = difflib.SequenceMatcher(None, key, alias).ratio()
        if ratio >= cutoff and ratio > best.get(canonical, 0.0):
            best[canonical] = ratio
    return sorted(((r, c) for c, r in best.items()), key=lambda hit: -hit[0])


def _same_version(key: str, alias: str) -> bool:
    """Whether every version number in *key* is one of *alias*'s.

    A shorter number is the same version written short: ``sd3`` for ``sd35``,
    and ``1.0`` is ``1``.
    """
    versions = _VERSION_MARK_RE.findall(alias)
    return all(
        any(
            number.startswith(declared.rstrip("0") or declared)
            and (letter == declared_letter or not letter or not declared_letter)
            for letter, number in versions
        )
        for declared_letter, declared in _VERSION_MARK_RE.findall(
            _PRECISION_RE.sub("", key)
        )
    )


def _near_misses(key: str) -> tuple[list[tuple[float, str]], bool]:
    """The bases a declared *key* may be a typo of, and if it is another version.

    The list is :func:`_scored`'s, over the aliases with *key*'s version
    numbers only: ``qwenimage2`` is the release after ``qwenimage``, not a
    typo of it. The flag is true when such other versions are all *key* is
    near to.
    """
    aliases = {a: label for a, label in _ALIAS_INDEX.items() if _local(label)}
    same = {a: label for a, label in aliases.items() if _same_version(key, a)}
    hits = _scored(key, _DECLARED_FUZZY_CUTOFF, same)
    return hits, not hits and bool(_scored(key, _DECLARED_FUZZY_CUTOFF, aliases))


def names_other_version(declared: str) -> bool:
    """Whether *declared* is another version of a known base, not a base itself.

    Such a value ends :func:`identify`'s search, whatever the filename says.
    """
    return _near_misses(_norm(declared))[1]


def _stem(filename: str) -> str:
    """A filename without its directory and extension."""
    base = re.split(r"[\\/]", filename)[-1]
    return base.rsplit(".", 1)[0] if "." in base else base


def suggest(raw: Optional[str], limit: int = 5) -> list[str]:
    """Canonical labels *raw* might mean, for a person to choose between.

    Containment first (``sdxl`` inside ``mymodel_sdxl_v3``), longest alias
    winning so ``flux2`` beats ``flux``, then a ``difflib`` pass for typos. The
    same two operators :func:`identify` applies, looser: any alias length and a
    lower cutoff, because a person reads these before anything is kept.
    Returns ``[]`` when :func:`fold` already had an exact answer - there is
    nothing to ask about.
    """
    if not raw:
        return []
    key = _norm(raw)
    if key in _ALIAS_INDEX:
        return []
    hits = _contained(key, 1)[:limit]
    # Then labels an alias of which is within edit distance of *key*.
    for _ratio, canonical in _scored(key, _SUGGEST_CUTOFF)[:limit]:
        if canonical not in hits:
            hits.append(canonical)
    return hits[:limit]


def identify(
    declared: Iterable[Optional[str]], filenames: Iterable[Optional[str]]
) -> tuple[Optional[str], Optional[str]]:
    """The base model a file's evidence names, and which evidence named it.

    *declared* is what the file's metadata says it was trained against
    (``ss_base_model_version``, ``modelspec.architecture``), best first.
    *filenames* is the file's own name and any filename its metadata records
    (``ss_sd_model_name``). Tried in :data:`SOURCE_RANK` order, so an exact
    match on a filename token beats a fuzzy match on a declared value, except
    that a declared *other version* of a known base ends the search:

    1. a declared value folds exactly - ``declared``;
    2. the whole stem, or a run of whole tokens in it, folds exactly, the
       longest run winning - ``filename``;
    3. a declared value is within edit distance of an alias with the same
       version numbers - ``declared_fuzzy``;
    4. an alias of at least :data:`_MIN_CONTAINED_ALIAS` characters occurs in a
       filename, longest alias first - ``filename_fuzzy``.

    A file that declares ``hunyuan-image-2.1`` is not a HunyuanImage 3.0 file,
    and its filename, which says ``hunyuan_image`` too, must not make it one.
    So when a declared value is near a base only with other version numbers,
    steps 2 to 4 are skipped and there is no answer.

    A ``closed`` base (Midjourney, Imagen) is never an answer: nothing is
    trained against one locally, so a filename token ``mj`` is somebody's
    abbreviation rather than a base model.

    Returns:
        ``(canonical label, source)``, or ``(None, None)`` when nothing
        matched. No answer is written as nothing, so the next release's table
        reaches the file by itself.
    """
    values = [_ARCHITECTURE_SUFFIX_RE.sub("", str(v)).strip() for v in declared if v]
    values = [v for v in values if v]
    stems = [_stem(str(f)) for f in filenames if f]
    stems = [s for s in stems if s]

    for value in values:
        label = fold(value)
        if _local(label):
            return label, SOURCE_DECLARED
    near = [_near_misses(_norm(value)) for value in values]
    if any(other for _, other in near) and not any(hits for hits, _ in near):
        return None, None
    for stem in stems:
        # The longest run of whole tokens that names a base model, not the
        # first token: in `sdxl_illustrious_char` the specific base is the one
        # that says more, and `qwen_image_edit` is Qwen-Image-Edit, not the
        # `qwen` it starts with. The whole stem is the longest run.
        tokens = [t for t in _FILENAME_SEPARATORS_RE.split(stem) if t]
        runs = [
            "".join(tokens[start:end])
            for start in range(len(tokens))
            for end in range(start + 1, len(tokens) + 1)
        ]
        runs = [r for r in runs if _local(fold(r))]
        if runs:
            return fold(max(runs, key=lambda r: len(_norm(r)))), SOURCE_FILENAME
    for hits, _ in near:
        # Two different bases equally close is not a typo of either: a
        # declared `flux` is as near `flux1` as `flux2`, and picking one would
        # be a coin toss the shelf then presents as an answer.
        if hits and (len(hits) == 1 or hits[1][0] < hits[0][0]):
            return hits[0][1], SOURCE_DECLARED_FUZZY
    for stem in stems:
        hits = [
            h
            for h in _contained(_norm(stem), _MIN_CONTAINED_ALIAS, _NOT_CONTAINED)
            if _local(h)
        ]
        if hits:
            return hits[0], SOURCE_FILENAME_FUZZY
    return None, None


def _local(label: Optional[str]) -> bool:
    """Whether *label* is a base a local file can have been made against."""
    return bool(label) and KNOWN_BASE_MODELS[label]["family"] != "closed"


def completions(prefix: str = "", extra: Iterable[str] = ()) -> list[str]:
    """Tab-completion targets for the base-model field.

    *extra* is the user's own vocabulary - pass ``SELECT DISTINCT base_model
    FROM model``. Values that fold to something we already know are dropped
    rather than shown twice, so a user who typed ``sdxl`` sees ``SDXL 1.0``
    once; anything that folds to nothing is theirs and is offered verbatim from
    the moment it was saved.

    Prefix matches sort ahead of substring matches, each group alphabetically,
    so typing narrows predictably instead of reshuffling.
    """
    targets = list(KNOWN_BASE_MODELS)
    seen = {_norm(t) for t in targets}
    for value in extra:
        if not value or not value.strip():
            continue
        if fold(value) is not None:
            continue
        key = _norm(value)
        if key and key not in seen:
            seen.add(key)
            targets.append(value.strip())

    key = _norm(prefix)
    if not key:
        return sorted(targets, key=str.casefold)

    starts = sorted((t for t in targets if _norm(t).startswith(key)), key=str.casefold)
    contains = sorted(
        (t for t in targets if key in _norm(t) and not _norm(t).startswith(key)),
        key=str.casefold,
    )
    return starts + contains


# --- Tiles -------------------------------------------------------------------

# Maker -> the tile's colour stops: each brand colour from @lobehub/icons
# 6.0.0, kept at its hue and saturation and darkened only until white text on
# it clears 4:1 (a gradient's stops one by one). Makers whose marks are black
# and white share one graphite; the name tells them apart. A family with no
# maker here keeps the hashed hue every other mark takes.
_GRAPHITE = "#484c53"
MAKERS: dict[str, list[str]] = {
    "Stability AI": ["#9d39ff", "#e80000"],
    "Black Forest Labs": [_GRAPHITE],
    "Qwen": ["#615ced"],
    "Alibaba": ["#dc5100"],
    "Tencent Hunyuan": ["#0053e0"],
    "Lightricks": [_GRAPHITE],
    "Krea": ["#d55551", "#ac53a1", "#6b49e4"],
    "Kuaishou Kolors": ["#6c8700", "#418e07"],
    "NVIDIA": ["#598d15"],
    "fal": ["#ec0648"],
    "Ideogram": [_GRAPHITE],
    "MiniMax": ["#e2167e", "#da5132"],
    "ByteDance": ["#325ab4"],
}

# Maker -> its glyph on a release's tile: the mono icon of that name from
# @lobehub/icons-static-svg 1.95.1 (MIT), in ``frontend/src/assets/lobehub/``.
# Alibaba has none here: its company logo is not Wan's or Z-Image's, and the
# set has no icon for either, so they wear their letters.
MAKER_GLYPHS: dict[str, str] = {
    "Stability AI": "stability",
    "Black Forest Labs": "flux",
    "Qwen": "qwen",
    "Tencent Hunyuan": "hunyuan",
    "Lightricks": "lightricks",
    "Krea": "krea",
    "Kuaishou Kolors": "kolors",
    "NVIDIA": "nvidia",
    "fal": "fal",
    "Ideogram": "ideogram",
    "MiniMax": "minimax",
    "ByteDance": "bytedance",
}

# The owner's family icons (``frontend/src/assets/model-families/``), in
# place of a maker's glyph -> the field they are drawn on, which its
# fine-tunes and LoRAs wear too. Illustrious's is a step lighter than its
# picture's near-black field, so the tile keeps its edge on the dark theme.
FAMILY_ICONS: dict[str, str] = {
    "chroma": "#7a3b12",
    "pony": "#4b2373",
    "illustrious": "#0c183e",
}

# Fine-tunes with a mark of their own, by how their name starts (normalised)
# -> the tile. Juggernaut XL's logo is a J on this purple.
KNOWN_FINE_TUNES: dict[str, dict] = {
    "juggernaut": {"mark": ["J"], "colors": ["#6b46c1"]},
}

# Filename words that say which of several same-named releases a checkpoint
# is. REFI, not REF, which reads as "reference". A role word nobody listed
# shows no tab.
ROLE_WORDS = {"base": "BASE", "refiner": "REFI"}

# What the tab of a few-step model or speed LoRA shows, followed by the step
# count a speed LoRA is named for (``⚡4``).
FEW_STEP_TAB = "⚡"
# The tab a LoRA wears on its base's tile.
LORA_TAB = "LORA"
_SPEED_WORDS = frozenset({"lightning", "hyper", "lcm", "dmd2", "turbo"})
_STEPS_RE = re.compile(r"(?<![a-z0-9])(\d+)[\s_-]?steps?(?![a-z])", re.IGNORECASE)

# Words a release's filename carries besides its name, role and version.
_PACKAGING_WORDS = frozenset(
    {
        *("pruned", "emaonly", "ema", "noema", "nonema", "vae", "bakedvae"),
        *("fixed", "full", "dev", "t2v", "i2v", "ti2v", "high", "low", "noise"),
        *("convrot", "mixed", "scaled", "fast", "awq", "gptq"),
        *("intx", "quant", "quants", "quantized"),
    }
)
# A revision in a release's name (`Chroma1-HD-fp8_scaled_rev2`): a version.
_REVISION_RE = re.compile(r"rev\d+", re.IGNORECASE)
# Digits a version's number runs to: Qwen's `2511`, not `sdxl123456789`.
_VERSION_DIGITS = 4
# A version opening a token (`1.0`, `2511`). What follows must be packaging
# (`0.9vae`), so `2xMoreDetailed` is a fine-tune.
_VERSION_RE = re.compile(
    rf"\d{{1,{_VERSION_DIGITS}}}(?!\d)(?:\.\d{{1,{_VERSION_DIGITS}}}(?!\d))*"
)
# A size, resolution or step count (`22b`, `1600M`, `1024px`, `4steps`):
# packaging.
_SIZE_RE = re.compile(
    rf"\d{{1,{_VERSION_DIGITS}}}(?:\.\d+)?(?:[bm]|px|steps?)", re.IGNORECASE
)
# A precision anywhere in a name (`seedvr2_7b_int8_convrot`), where the shelf's
# own quant parser only strips one at the end.
_QUANT_WORD_RE = re.compile(
    r"(?:bf|fp|int|nvfp|mxfp|nf|e\dm|i?q)\d\w*|[fi](?:4|8|16|32)", re.IGNORECASE
)

# Words that say what kind of file it is rather than which, so never a
# LoRA's own initials (`my_style_lora` is MS, not ML).
_KIND_WORDS = frozenset({"lora", "lycoris", "locon", "loha", "lokr", "dora"})

# Words that join two others in a name, so "World of Wordcraft" is WW. The
# shelf's own list (``MARK_FILLER_WORDS`` in ``frontend/src/utils/modelShelf.js``).
_FILLER_WORDS = frozenset(
    {"of", "in", "on", "at", "by", "for", "from", "to", "with", "the", "and"}
)


@functools.cache
def _vocabulary(canonical: str) -> frozenset[str]:
    """Every name of the base model's family, and each word and number in one.

    The family's and not the model's alone, so ``zimage`` is a base word in a
    Z-Image Turbo LoRA's name although only Z-Image Base claims it.
    """
    family = KNOWN_BASE_MODELS[canonical]["family"]
    names = [
        name
        for label, info in KNOWN_BASE_MODELS.items()
        if info["family"] == family
        for name in (label, *info["aliases"])
    ]
    return frozenset(
        word for name in names for word in re.findall(r"[a-z]+|\d+", name.casefold())
    ) | {_norm(name) for name in names}


@functools.cache
def _release_words(vocabulary: frozenset[str]) -> frozenset[str]:
    """*vocabulary* and every word a release's name may carry beside it."""
    return vocabulary | _PACKAGING_WORDS | _SPEED_WORDS | frozenset(ROLE_WORDS)


def _leftover_is(text: str, vocabulary: frozenset[str]) -> bool:
    """Whether *text* (normalised) is nothing but *vocabulary* words and versions.

    A version is a whole run of digits, :data:`_VERSION_DIGITS` at most, and
    nothing is read from inside a run, so neither ``sdxl123456789`` nor
    ``sdxl11111111`` (``1`` is an SDXL word) is the release. A word break over
    the positions *text* can be split at, not a regex: a ``*`` over
    overlapping words and digit runs backtracks exponentially on a filename's
    long run of digits.
    """
    reached = [True] + [False] * len(text)
    for start in range(len(text)):
        inside_run = start and text[start - 1].isdigit() and text[start].isdigit()
        if not reached[start] or inside_run:
            continue
        if text[start].isdigit():
            end = start
            while end < len(text) and text[end].isdigit():
                end += 1
            if end - start <= _VERSION_DIGITS:
                reached[end] = True
        for word in vocabulary:
            if word and text.startswith(word, start):
                reached[start + len(word)] = True
    return reached[-1]


def _is_release(canonical: str, tokens: list[str], vocabulary: frozenset[str]) -> bool:
    """Whether a checkpoint's name *tokens* are the base model's own release.

    The name must open with one of the base model's aliases, and everything
    after it be a role, a speed word, a version or packaging:
    ``sd xl refiner 1.0`` and ``flux1 dev`` are releases, ``sdxlUnstable
    Diffusers v11``, ``juggernautXL v9`` and ``sdxl 2xMoreDetailed`` are
    fine-tunes. A token opening with ``v`` and a digit or a capital is a
    version and its label (``v6StartWithThisOne``); one opening with a digit
    is a version (:data:`_VERSION_RE`) and packaging (``0.9vae``).
    """
    # ponytail: a fine-tune named exactly "<base alias> <version>" reads as the
    # release; a per-file list of real releases if that ever bites.
    normed = [_norm(token) for token in tokens]
    keys = {
        _norm(name) for name in (canonical, *KNOWN_BASE_MODELS[canonical]["aliases"])
    }
    for alias in sorted(keys, key=len, reverse=True):
        joined = ""
        for i, token in enumerate(normed):
            joined += token
            if len(joined) < len(alias):
                continue
            if not joined.startswith(alias):
                break
            # Joined to the alias in one token, the same words a separate one
            # may be: `krea2TurboINTXQuants` is Krea 2 Turbo, requantised.
            if not _leftover_is(joined[len(alias) :], _release_words(vocabulary)):
                break
            rest = tokens[i + 1 :]
            if all(
                re.match(r"v(?:\d|[A-Z])", token)
                or (
                    (version := _VERSION_RE.match(token))
                    and _leftover_is(
                        _norm(token[version.end() :]), _release_words(vocabulary)
                    )
                )
                or _REVISION_RE.fullmatch(token)
                or _SIZE_RE.fullmatch(token)
                or _norm(token) in vocabulary
                or _norm(token) in ROLE_WORDS
                or _norm(token) in _SPEED_WORDS
                or _norm(token) in _PACKAGING_WORDS
                or _QUANT_WORD_RE.fullmatch(token)
                for token in rest
            ):
                return True
            break
    return False


def _initials(words: list[str]) -> str:
    """Two letters for a name, as the shelf's ``initialsOf`` takes them.

    The first letters of the first two words that open with a letter, or the
    first two letters of the only one; a ``v1.0`` is a version, not a word.
    With no word opening with a letter, the first two characters of the
    first that opens with a number and then a letter (2X for
    ``2xMoreDetailed``), else ``""``.
    """
    significant = [
        word
        for index, word in enumerate(words)
        if index == 0 or word.casefold() not in _FILLER_WORDS
    ]
    words = significant if len(significant) > 1 else words
    lettered = [
        word
        for word in words
        if word[:1].isalpha() and not re.match(r"v\d", word, re.I)
    ]
    if len(lettered) > 1:
        return (lettered[0][0] + lettered[1][0]).upper()
    if lettered:
        return "".join(ch for ch in lettered[0] if ch.isalpha())[:2].upper()
    digit_led = [word for word in words if re.match(r"\d+[^\W\d_]", word)]
    return digit_led[0][:2].upper() if digit_led else ""


def _own_line(name: str, vocabulary: frozenset[str]) -> Optional[str]:
    """A fine-tune's or LoRA's second line: its own initials and version.

    Words of the base model's own names are not its own (``Juggernaut XL v9``
    is JU9, ``Qwen-Image-Edit-2511-Lightning-4steps`` is LI), nor is a role,
    packaging or file-kind word (``lora``), nor a long number (a base's
    ``2511``). The version is a ``v<n>``'s
    major, left off at 1 because a first release says nothing.
    """
    words = re.split(r"[\s_-]+", name)
    # A name run together with its base's (`sdxlUnstableDiffusers`) is its own
    # from where the base's ends.
    if words and words[0]:
        base = max(
            (key for key in vocabulary if words[0].casefold().startswith(key)),
            key=len,
            default="",
        )
        if len(base) > 2 and words[0][len(base) :].isalpha():
            words[0] = words[0][len(base) :]
    words = [
        word
        for word in words
        if word
        and _norm(word) not in vocabulary
        and _norm(word) not in ROLE_WORDS
        and _norm(word) not in _PACKAGING_WORDS
        and not _QUANT_WORD_RE.fullmatch(word)
        and _norm(word) not in _KIND_WORDS
        and not re.fullmatch(r"\d{3,}", word)
    ]
    letters = _initials(words)
    if not letters:
        return None
    version = next(
        (
            m.group(1)
            for w in words
            if (m := re.fullmatch(r"v(\d+)(?:\.\d+)?", w, re.I))
        ),
        None,
    )
    return letters + (version[:2] if version and version != "1" else "")


def glyph_letters(entry: dict) -> str:
    """What a release with no glyph wears in its place: Z, HI, PA, No, Lu.

    ``letters``, else its band name's first two capitals (HI for HIDR, PA for
    PixArt), else that name's first two letters (No for Noob, Lu for Lumina).
    """
    if entry.get("letters"):
        return entry["letters"]
    name = entry.get("band") or entry["mark"][0]
    capitals = re.findall(r"[A-Z]", name)
    return (
        "".join(capitals[:2])
        if len(capitals) > 1
        else re.sub(r"[^A-Za-z]", "", name)[:2]
    )


def release_lines(entry: dict, file_version: Optional[str] = None) -> list[str]:
    """A release's name and version: SDXL and 1.0, Klein and 2, Chroma alone.

    The name is ``band``, else the mark's first line; the version is
    *file_version* (``file_version`` entries: Qwen 2511), else ``version``,
    else the mark's second line.
    """
    name = entry.get("band") or entry["mark"][0]
    version = (
        file_version or entry.get("version") or next(iter(entry["mark"][1:]), None)
    )
    return [name, version] if version else [name]


def tile_canonical(
    canonical: Optional[str], base_model: Optional[str], filename: Optional[str]
) -> Optional[str]:
    """The known base model a shelf row's tile is drawn for.

    The row's identified label, else its stored base model folded. A row that
    records no base model at all is named from its filename, as a file the
    shelf does not hold is: the scanner identifies a file once, so one read
    before the table knew its model (SeedVR2) would otherwise never get a
    tile. A stored base model is never second-guessed.
    """
    if canonical:
        return canonical
    if base_model:
        return fold(base_model)
    return identify((), (filename,))[0]


def model_tile(
    canonical: Optional[str],
    filename: Optional[str],
    name: Optional[str] = None,
    checkpoint: bool = False,
    adapter: bool = False,
) -> Optional[dict]:
    """The tile a workflow card draws a model with, or ``None`` for the generated one.

    *canonical* is the known base model the row was identified as, *name* the
    shelf's own name for it (else its filename's), *checkpoint* whether it is
    a checkpoint and *adapter* whether a LoRA.

    Returns ``{"mark", "mark_tab", "mark_colors", "mark_icon",
    "mark_letters", "mark_band"}``: the name and version (or a re-branded
    fine-tune's own mark); the tab, or ``None``; the colour stops, or ``None``
    for the client's hashed hue; the maker's glyph or the owner's icon, else
    the letters worn in its place (:func:`glyph_letters`); and whether the
    tile is drawn as a band, which every model of a known base model is.

    Every model of a known base model wears its base's band: the name and
    version of :func:`release_lines` (Klein and 2), its maker's glyph, its
    colour. The tab tells them apart:

    * **the release**: the role word in its filename, else its entry's
      ``role``, else a bolt for a few-step base;
    * **a fine-tune checkpoint**: its own initials and version (MO80 for
      moodyKrea2Mix v80);
    * **a LoRA**: :data:`LORA_TAB`, or a speed LoRA's bolt and step count.

    A fine-tune :data:`KNOWN_FINE_TUNES` names (Juggernaut) is re-branded, and
    wears its own mark instead.
    """
    tokens = derive_model_name(filename or "").split()
    own_name = name or " ".join(tokens)
    words = [_norm(word) for word in re.split(r"[\s_-]+", own_name) if word]
    # Whatever base model it was identified as, or none: a fine-tune with a
    # mark of its own is known by its name.
    rebranded = next(
        (
            tile
            for start, tile in KNOWN_FINE_TUNES.items()
            if checkpoint and words and words[0].startswith(start)
        ),
        None,
    )
    if rebranded:
        return {
            "mark": list(rebranded["mark"]),
            "mark_tab": None,
            "mark_colors": list(rebranded["colors"]),
            "mark_icon": None,
            "mark_letters": None,
            "mark_band": False,
        }
    entry = KNOWN_BASE_MODELS.get(canonical or "", {})
    if "mark" not in entry:
        return None
    vocabulary = _vocabulary(canonical)
    release = checkpoint and _is_release(canonical, tokens, vocabulary)
    icon = entry.get("icon")
    colors = [FAMILY_ICONS[icon]] if icon else MAKERS.get(entry.get("maker", ""))
    version = entry.get("file_version") and next(
        (t for t in tokens if re.fullmatch(r"\d{4}|\d+\.\d+", t)), None
    )
    glyph = icon or MAKER_GLYPHS.get(entry.get("maker", ""))

    own_words = {_norm(t) for t in tokens} | set(words)
    steps = _STEPS_RE.search(own_name)
    bolt = FEW_STEP_TAB + (steps.group(1) if steps else "")
    speed_word = any(word in _SPEED_WORDS for word in own_words - vocabulary)
    if adapter:
        tab = bolt if speed_word else LORA_TAB
    else:
        label_words = set(re.findall(r"[a-z]+", (canonical or "").casefold()))
        role_word = next(
            (
                ROLE_WORDS[word]
                for word in own_words
                if word in ROLE_WORDS and word not in label_words
            ),
            None,
        )
        # The entry's role tells the base's own releases apart, so only a
        # release wears it; a fine-tune wears its own initials instead.
        own = None if release or not checkpoint else _own_line(own_name, vocabulary)
        tab = (
            own
            or role_word
            or (entry.get("role") if release else None)
            or (bolt if (checkpoint and entry.get("few_step")) or speed_word else None)
        )
    return {
        "mark": release_lines(entry, version),
        "mark_tab": tab,
        "mark_colors": list(colors) if colors else None,
        "mark_icon": glyph,
        "mark_letters": None if glyph else glyph_letters(entry),
        "mark_band": True,
    }


def training_base_tile(raw: Optional[str]) -> Optional[dict]:
    """The tile a training run's base model wears, or ``None`` for a base we do not know.

    *raw* is what the trainer was pointed at: a Hugging Face repo id
    (``Tongyi-MAI/Z-Image-Turbo``), a checkpoint path or a label. It is read
    as a checkpoint of that base, so the tile is the release's own (its
    maker's glyph on its maker's colour), the one a workflow card draws that
    checkpoint with.

    Returns :func:`model_tile`'s fields plus ``label``, the canonical name
    (``None`` for a re-branded fine-tune, which wears its own mark and is not
    its base: ``juggernaut_sdxl`` is Juggernaut, not SDXL 1.0), with no
    tab: *raw* is free text, so a role or a few-step bolt read from it would
    claim more than it says (a Klein *base* id reads as few-step).
    """
    if not raw or not raw.strip():
        return None
    tail = re.split(r"[\\/]", raw.strip().rstrip("\\/"))[-1]
    canonical, _ = identify((raw, tail), (tail,))
    tile = model_tile(canonical, tail, checkpoint=True)
    if not tile:
        return None
    label = canonical if tile["mark_band"] else None
    return {**tile, "label": label, "mark_tab": None}
