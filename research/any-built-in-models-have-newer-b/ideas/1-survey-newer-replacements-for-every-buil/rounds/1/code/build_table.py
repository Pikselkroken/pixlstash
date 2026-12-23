"""Stage 3: build the survey tables and the plot from the fetched cache.

Every published score in claims.py names its source. When the source is a
Hugging Face model card we fetched, the script checks that the quoted text
(`needle`) really appears in it, and records `verified`. Scores from papers
we did not fetch are marked `paper (not fetched)`.

Run: python build_table.py <cache_dir>  ->  ../evidence/*.csv, *.png
"""

import csv
import datetime as dt
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from claims import BUILTIN_FIXED, CLAIMS, LICENCE_FROM_CARD, RATINGS, SCORE_VS_SIZE  # noqa: E402
from models import BUILTINS, CANDIDATES  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
EVID = HERE.parent / "evidence"
TODAY = dt.date(2026, 12, 23)
WEIGHT_EXT = (".safetensors", ".onnx", ".bin", ".pth", ".pt", ".gguf", ".msgpack", ".ckpt")
FREE = ("apache-2.0", "mit", "bsd", "bsd-2-clause", "bsd-3-clause", "cc-by-4.0", "cc0-1.0")
COPYLEFT = ("gpl-3.0", "agpl-3.0", "lgpl-3.0", "gpl")


def safe(name: str) -> str:
    return name.replace("/", "__")


def licence_class(lic: str) -> str:
    lic = (lic or "").lower()
    if not lic:
        return "unstated"
    lic = lic.replace(" (card text)", "")
    if lic in FREE:
        return "free"
    if lic in COPYLEFT or "gpl" in lic:
        return "copyleft"
    return "restricted/other"


def hf_meta(cache: pathlib.Path, repo: str) -> dict:
    p = cache / f"{safe(repo)}.api.json"
    if not p.exists():
        return {"found": False}
    d = json.loads(p.read_text())
    lic = (d.get("cardData") or {}).get("license") or next(
        (t.split(":", 1)[1] for t in d.get("tags", []) if t.startswith("license:")), "")
    if isinstance(lic, list):
        lic = lic[0]
    if not lic and repo in LICENCE_FROM_CARD:
        stated, needle = LICENCE_FROM_CARD[repo]
        if norm(needle) in norm(readme(cache, repo)):
            lic = f"{stated} (card text)"
    # Largest single weight format among top-level files (repos often ship the
    # same weights as .onnx and .safetensors; summing them would double count).
    groups: dict[str, int] = {}
    files = d.get("siblings", [])
    top = [s for s in files if "/" not in s["rfilename"]] or files
    for s in top:
        for ext in WEIGHT_EXT:
            if s["rfilename"].endswith(ext):
                groups[ext] = groups.get(ext, 0) + (s.get("size") or 0)
    params = (d.get("safetensors") or {}).get("total")
    return {
        "found": True,
        "created": (d.get("createdAt") or "")[:10],
        "modified": (d.get("lastModified") or "")[:10],
        "licence": lic,
        "gated": bool(d.get("gated")),
        "params_m": round(params / 1e6, 1) if params else None,
        "weights_mb": round(max(groups.values()) / 1e6) if groups else None,
        "downloads_30d": d.get("downloads"),
    }


def readme(cache: pathlib.Path, repo: str) -> str:
    p = cache / f"{safe(repo)}.README.md"
    return p.read_text(errors="replace") if p.exists() else ""


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).lower()


def main(cache: pathlib.Path) -> None:
    EVID.mkdir(parents=True, exist_ok=True)
    bmeta = {}
    for b in BUILTINS:
        m = hf_meta(cache, b["repo"]) if b["repo"] else {"found": False}
        fixed = BUILTIN_FIXED.get(b["key"], {})
        for k, v in fixed.items():
            if k not in m or m.get(k) in (None, "", False):
                m[k] = v
        bmeta[b["key"]] = m

    # Claims: verify each quoted needle against the fetched card.
    claim_rows = []
    for c in CLAIMS:
        src = c["source"]
        status = "paper (not fetched)" if "arxiv" in src else "hub search"
        m = re.match(r"https://huggingface.co/([^/]+/[^/#?]+)", src)
        if m and c.get("needle"):
            text = readme(cache, m.group(1))
            if not text:
                status = "card not fetched"
            elif norm(c["needle"]) in norm(text):
                status = "verified in card"
            else:
                status = "NOT FOUND in card"
        claim_rows.append({**c, "check": status})
    with (EVID / "claims.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["b", "model", "benchmark", "value", "source", "needle", "check"])
        w.writeheader()
        for r in claim_rows:
            w.writerow({k: r.get(k, "") for k in w.fieldnames})

    # One row per candidate, with gates against the built-in.
    cand_rows = []
    for c in CANDIDATES:
        m = hf_meta(cache, c["repo"])
        b = bmeta[c["b"]]
        bp, cp = b.get("params_m"), m.get("params_m")
        ratio = round(cp / bp, 2) if (bp and cp) else None
        newer = None
        if m.get("created") and b.get("created"):
            newer = m["created"] > b["created"]
        cand_rows.append({
            "builtin": c["b"], "candidate": c["repo"], "what": c["why"],
            "found_on_hub": m["found"], "created": m.get("created", ""),
            "licence": m.get("licence", ""), "licence_class": licence_class(m.get("licence", "")),
            "gated": m.get("gated", ""), "params_m": cp or "", "weights_mb": m.get("weights_mb") or "",
            "param_ratio_vs_builtin": ratio if ratio is not None else "",
            "newer_than_builtin": newer if newer is not None else "",
            "downloads_30d": m.get("downloads_30d", ""),
            "claims": "; ".join(f'{r["benchmark"]} {r["value"]} [{r["check"]}]'
                                for r in claim_rows if r["model"] == c["repo"]),
        })
    with (EVID / "candidates.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(cand_rows[0]))
        w.writeheader()
        w.writerows(cand_rows)

    # One row per built-in with the rating.
    brows = []
    for b in BUILTINS:
        m = bmeta[b["key"]]
        r = RATINGS[b["key"]]
        age = ""
        if m.get("created"):
            age = round((TODAY - dt.date.fromisoformat(m["created"])).days / 365.25, 1)
        brows.append({
            "builtin": b["key"], "model": b["name"], "job": b["job"], "where": b["where"],
            "released": m.get("created", ""), "age_years": age,
            "licence": m.get("licence", ""),
            "licence_class": m.get("licence_class") or licence_class(m.get("licence", "")),
            "params_m": m.get("params_m") or "", "weights_mb": m.get("weights_mb") or "",
            "rating": r["rating"], "best_candidate": r["best"], "reason": r["reason"],
        })
    with (EVID / "builtins.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(brows[0]))
        w.writeheader()
        w.writerows(brows)

    plot(brows, cand_rows)
    plot_score_vs_size()
    n = {k: sum(r["check"] == k for r in claim_rows) for k in
         ("verified in card", "NOT FOUND in card", "card not fetched", "paper (not fetched)")}
    print("claims:", n)
    print("ratings:", {k: sum(r["rating"] == k for r in brows)
                       for k in ("likely obsolete", "maybe", "still current")})


def plot(brows: list[dict], cand_rows: list[dict]) -> None:
    colour = {"likely obsolete": "#c0392b", "maybe": "#e69f00", "still current": "#2e7d32"}
    lic_marker = {"free": "o", "copyleft": "s", "restricted/other": "x", "unstated": "x"}
    fig, ax = plt.subplots(figsize=(10, 7))
    for y, b in enumerate(brows):
        if b["released"]:
            d = dt.date.fromisoformat(b["released"])
            ax.plot(d, y, marker="D", color=colour[b["rating"]], markersize=10, zorder=3)
        for c in cand_rows:
            if c["builtin"] == b["builtin"] and c["created"]:
                d = dt.date.fromisoformat(c["created"])
                ratio = c["param_ratio_vs_builtin"]
                size = 5 + 4 * min(float(ratio), 8) if ratio != "" else 6
                ax.plot(d, y, marker=lic_marker[c["licence_class"]], color="#555",
                        markersize=size, alpha=0.6, linestyle="none",
                        markerfacecolor="none" if c["licence_class"] == "free" else "#555")
    ax.set_yticks(range(len(brows)))
    ax.set_yticklabels([f'{b["model"][:38]}  [{b["rating"]}]' for b in brows], fontsize=8)
    ax.invert_yaxis()
    ax.set_xlabel("release date on the hub")
    ax.set_title("Built-ins (diamond, coloured by rating) and their candidates\n"
                 "o free licence, x restricted or unstated, square copyleft;\n"
                 "candidate marker grows with its params relative to the built-in", fontsize=10)
    ax.grid(axis="x", alpha=0.3)
    fig.tight_layout()
    fig.savefig(EVID / "timeline.png", dpi=110)


def plot_score_vs_size() -> None:
    jobs = list(dict.fromkeys(r[0] for r in SCORE_VS_SIZE))
    fig, axes = plt.subplots(2, 2, figsize=(11, 8))
    for ax, job in zip(axes.flat, jobs):
        for _, label, params, score, free, builtin in (r for r in SCORE_VS_SIZE if r[0] == job):
            ax.scatter(params, score, s=90, marker="D" if builtin else "o",
                       color="#c0392b" if builtin else ("#2e7d32" if free else "#999"))
            ax.annotate(label, (params, score), textcoords="offset points", xytext=(6, 4), fontsize=8)
        ax.set_xscale("log")
        ax.set_title(job, fontsize=10)
        ax.set_xlabel("parameters (millions, log)")
        ax.grid(alpha=0.3)
        ax.margins(x=0.35, y=0.15)
    fig.suptitle("Published scores against size: built-in (red diamond), free candidate (green), "
                 "restricted licence (grey)", fontsize=10)
    fig.tight_layout()
    fig.savefig(EVID / "score_vs_size.png", dpi=110)


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]))
