"""The licence map: each restricted part of a built-in model, today and with its best free option.

Also writes app_call_sites.csv: where PixlStash loads the face pack, read from
the source at the commit this round was cut from, so the "AuraFace still loads
buffalo_l" claim can be checked line by line.

Run: python plot.py <repo_root> <evidence_dir>
"""

import csv
import pathlib
import re
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Patch

FREE, CAND, NONE, RESTR = "free", "free candidate, untested", "no free option found", "not for commercial use"
COLOURS = {FREE: "#3a9a5b", CAND: "#9fd3ad", NONE: "#e0a030", RESTR: "#c8453b"}

# (part, its job, today, best free option, the option's name)
ROWS = [
    ("buffalo_l identity (w600k_r50)", "face grouping", RESTR, FREE, "AuraFace glintr100"),
    ("buffalo_l detector (det_10g)", "finding faces", RESTR, CAND, "BlazeFace / YuNet"),
    ("buffalo_l landmarks (2d106, 1k3d68)", "skin detail, crops", RESTR, CAND, "MediaPipe Face Landmarker"),
    ("buffalo_l gender/age", "Studio figures", RESTR, NONE, "none found"),
    ("SegFormer-B5 ADE20k", "Studio floor", RESTR, CAND, "EoMT-L ADE (3.7x params)"),
    ("SegFormer-B3 clothes", "Studio, saturation match", RESTR, NONE, "none (MediaPipe has one clothes class)"),
    ("facexlib BiSeNet", "skin detail hairline", RESTR, CAND, "MediaPipe hair segmenter"),
    ("Depth Pro", "Studio depth + focal", RESTR, CAND, "DA3METRIC-L + DA3-BASE focal"),
    ("JoyCaption Beta One", "long captions", FREE, FREE, "already free (Llama 3.1 licence)"),
]

# The licence each part is under today.
TODAY = {r[0]: "InsightFace: non-commercial research" for r in ROWS if r[0].startswith("buffalo_l")}
TODAY.update({"SegFormer-B5 ADE20k": "NVIDIA SegFormer: non-commercial",
              "SegFormer-B3 clothes": "NVIDIA SegFormer (tag says MIT)",
              "facexlib BiSeNet": "CelebAMask-HQ data: non-commercial",
              "Depth Pro": "Apple ML Research Model: research only",
              "JoyCaption Beta One": "Llama 3.1 Community Licence"})


def call_sites(repo: pathlib.Path) -> list[dict]:
    rows = []
    for path in sorted((repo / "pixlstash").rglob("*.py")):
        text = path.read_text(errors="replace").splitlines()
        for i, line in enumerate(text, 1):
            if "FaceAnalysis(" in line and "import" not in line and "``" not in line:
                block = "\n".join(text[i - 1:i + 6])
                name = re.search(r"name=([A-Za-z_\.]+)", block)
                rows.append(dict(file=str(path.relative_to(repo)), line=i,
                                 pack=name.group(1) if name else "?",
                                 follows_user_choice="no, always buffalo_l"
                                 if name and name.group(1) == "DEFAULT_MODEL_PACK" else "yes"))
    for path in [repo / "pixlstash/services/skin_detail_service.py"]:
        for i, line in enumerate(path.read_text().splitlines(), 1):
            if "build_landmark_app()" in line:
                rows.append(dict(file=str(path.relative_to(repo)), line=i, pack="DEFAULT_MODEL_PACK (default arg)",
                                 follows_user_choice="no, always buffalo_l"))
    return rows


def main(repo: pathlib.Path, evidence: pathlib.Path) -> None:
    sites = call_sites(repo)
    with (evidence / "app_call_sites.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(sites[0]))
        w.writeheader()
        w.writerows(sites)

    fig, ax = plt.subplots(figsize=(10, 4.8))
    n = len(ROWS)
    for r, (part, job, today, best, name) in enumerate(ROWS):
        y = n - 1 - r
        ax.add_patch(plt.Rectangle((0, y + 0.08), 1, 0.84, color=COLOURS[today]))
        ax.add_patch(plt.Rectangle((1.08, y + 0.08), 1, 0.84, color=COLOURS[best]))
        ax.text(0.04, y + 0.5, TODAY[part], va="center", fontsize=7.5, color="white")
        ax.text(1.12, y + 0.5, name, va="center", fontsize=7.5)
        ax.text(-0.04, y + 0.5, f"{part}\n({job})", va="center", ha="right", fontsize=8)
    ax.text(0.5, n + 0.15, "today", ha="center", fontsize=9, weight="bold")
    ax.text(1.58, n + 0.15, "best free option", ha="center", fontsize=9, weight="bold")
    ax.set_xlim(-1.6, 2.2)
    ax.set_ylim(-0.1, n + 0.5)
    ax.axis("off")
    ax.legend(handles=[Patch(color=c, label=k) for k, c in COLOURS.items()], loc="lower center",
              bbox_to_anchor=(0.6, -0.14), ncol=4, fontsize=7.5, frameon=False)
    ax.set_title("Restricted parts of PixlStash's built-in models, and the best free option for each", fontsize=10)
    fig.tight_layout()
    fig.savefig(evidence / "licence_map.png", dpi=130)
    print(f"{len(sites)} face-pack call sites; wrote licence_map.png")


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]))
