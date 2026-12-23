"""Summarise bench.py output into tables and plots.

Usage:
    python analyse.py <round>/evidence
"""

from __future__ import annotations

import csv
import sys
from math import comb
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

BASELINE = "all-MiniLM-L6-v2 (current)"


def read(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def mcnemar_p(b: int, c: int) -> float:
    """Exact two-sided McNemar p-value for b wins against c losses."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    p = 2 * sum(comb(n, i) for i in range(k + 1)) / 2**n
    return min(1.0, p)


def main() -> int:
    ev = Path(sys.argv[1])
    rows = read(ev / "per_query.csv")
    models = {r["model"]: r for r in read(ev / "models.csv") if not r.get("error")}

    sets = {
        "regression (6)": lambda r: r["style"] == "regression",
        "fixture short (30)": lambda r: r["style"] == "short",
        "fixture paraphrase (28)": lambda r: r["style"] == "paraphrase",
        "fixture all (58)": lambda r: r["style"] in ("short", "paraphrase"),
    }
    base = {
        (r["style"], r["query"]): int(r["rank"])
        for r in rows
        if r["model"] == BASELINE and r["mode"] == "prompted"
    }

    summary = []
    for (model, mode) in dict.fromkeys((r["model"], r["mode"]) for r in rows):
        mine = [r for r in rows if r["model"] == model and r["mode"] == mode]
        out = {"model": model, "mode": mode}
        for label, pick in sets.items():
            sub = [r for r in mine if pick(r)]
            ranks = [int(r["rank"]) for r in sub]
            out[f"{label} top1"] = sum(k == 1 for k in ranks)
            out[f"{label} top5"] = sum(k <= 5 for k in ranks)
            out[f"{label} MRR"] = round(sum(1 / k for k in ranks) / len(ranks), 3)
        fixture = [r for r in mine if r["style"] in ("short", "paraphrase")]
        wins = sum(
            int(r["rank"]) == 1 and base[(r["style"], r["query"])] != 1
            for r in fixture
        )
        losses = sum(
            int(r["rank"]) != 1 and base[(r["style"], r["query"])] == 1
            for r in fixture
        )
        out["top1 wins vs MiniLM"] = wins
        out["top1 losses vs MiniLM"] = losses
        out["McNemar p"] = round(mcnemar_p(wins, losses), 3)
        m = models.get(model, {})
        for key in ("params_m", "weights_mb", "dim", "query_ms_cpu",
                    "doc_ms_cpu", "doc_ms_mps", "licence", "year"):
            out[key] = m.get(key, "")
        summary.append(out)

    with open(ev / "summary.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summary[0]))
        w.writeheader()
        w.writerows(summary)

    # Plot 1: top-1 and top-5 on the 58 fixture queries, best mode per model.
    best = {}
    for s in summary:
        cur = best.get(s["model"])
        if cur is None or s["fixture all (58) MRR"] > cur["fixture all (58) MRR"]:
            best[s["model"]] = s
    order = sorted(best.values(), key=lambda s: s["fixture all (58) top1"])
    fig, ax = plt.subplots(figsize=(9, 5.5))
    y = range(len(order))
    ax.barh([i + 0.2 for i in y], [s["fixture all (58) top5"] for s in order],
            height=0.4, color="#9db8d9", label="expected description in top 5")
    ax.barh([i - 0.2 for i in y], [s["fixture all (58) top1"] for s in order],
            height=0.4, color="#2f5d8a", label="expected description ranked first")
    ax.set_yticks(list(y))
    ax.set_yticklabels(
        [f"{s['model']}  [{s['params_m']}M]" for s in order], fontsize=8
    )
    for i, s in enumerate(order):
        if s["model"] == BASELINE:
            ax.get_yticklabels()[i].set_fontweight("bold")
    ax.axvline(58, color="grey", lw=0.8, ls=":")
    ax.set_xlabel("queries out of 58 (demo-library descriptions, 111 candidates)")
    ax.set_title("Description search: how often the right picture comes back")
    ax.legend(loc="lower right", fontsize=8)
    fig.tight_layout()
    fig.savefig(ev / "top1_top5.png", dpi=130)
    plt.close(fig)

    # Plot 2: quality against query time on CPU.
    fig, ax = plt.subplots(figsize=(8, 5))
    for s in best.values():
        if not s["query_ms_cpu"]:
            continue
        x, yv = float(s["query_ms_cpu"]), s["fixture all (58) MRR"]
        size = 20 + float(s["params_m"]) / 1.5
        color = "#c0392b" if s["model"] == BASELINE else (
            "#999999" if "ref" in s["model"] else "#2f5d8a")
        ax.scatter([x], [yv], s=size, color=color, alpha=0.8)
        ax.annotate(s["model"].split(" (")[0], (x, yv), fontsize=7,
                    xytext=(4, 3), textcoords="offset points")
    ax.set_xscale("log")
    ax.set_xlabel("ms to encode one search query on CPU (median, Apple M1)")
    ax.set_ylabel("mean reciprocal rank, 58 fixture queries")
    ax.set_title("Quality against query time (dot area = parameters; red = current)")
    fig.tight_layout()
    fig.savefig(ev / "quality_vs_speed.png", dpi=130)
    plt.close(fig)

    for s in summary:
        print(s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
