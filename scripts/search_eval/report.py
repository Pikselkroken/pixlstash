"""Say how good and how fast the answers were, compared with one arm.

    report.py QUERIES ANSWERS... [--grades GRADES] [--base head] [--why ARM]
        [--texts]

QUERIES may hold the right answers themselves (``coco.py``); GRADES are those
of ``pilot.py judge``. The report is Markdown. It names the searches by their
ids: with ``--texts`` it also says what was searched for, which is private.
``--why`` tells which evidence let in the first ten results of an arm.
"""

import argparse
import json
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path

import numpy as np
from metrics import EVIDENCE, RELEVANT, interval, measure, tail
from pilot import read_grades, search_of

QUALITY = (
    "ndcg@10 success@1 success@10 precision@10 recall@10 recall@30 recall@50"
    " irrelevant@10 size"
).split()
NOTHING = ["clean", "false_hits"]
# Only a person leaves pictures ungraded or says that one shows the opposite.
JUDGED = ("unjudged@10", "contradicts")
STAGES = (
    "encode,wait,other reads,rank,tags,texts,vectors,load,serialize,model,copy"
).split(",")
# What has to be the same for two times to be compared.
SETTING = "phase clients writes limit actor".split()
# Fewer requests than this say nothing about the slowest 5 %.
ENOUGH = 40


def table(columns: Iterable[str], rows: Iterable[Iterable]) -> str:
    """Return a Markdown table."""

    def cell(value) -> str:
        if value is None:
            return "–"
        return (
            f"{value:.3g}"
            if isinstance(value, float) and abs(value) < 100
            else (f"{value:.0f}" if isinstance(value, float) else str(value))
        )

    lines = [list(columns)]
    lines += [["---"] * len(lines[0])]
    lines += [[cell(value) for value in row] for row in rows]
    return "\n".join("| " + " | ".join(line) + " |" for line in lines)


def quality(answers: list[dict], queries: dict, given: dict, visible: dict) -> dict:
    """Return the measures by category and actor, then arm, then search.

    Args:
        answers: Lines of ``collect.py``, one per arm, search and actor.
        queries: The searches by id, with their own ``grades`` if known.
        given: What :func:`pilot.read_grades` returned.
        visible: What each actor may see; the owner is not in it.
    """
    found = defaultdict(lambda: defaultdict(dict))
    for line in answers:
        query, actor = queries[line["query"]], line["actor"]
        judged = given.get(search_of({**query, "actor": actor}), {})
        grades = _grades(query, judged, visible.get(actor))
        if grades is None:
            continue
        measures = measure(line["ids"], line["size"], grades)
        if judged:
            opposite = {p for p, grade in judged.items() if grade["contradicts"]}
            measures["contradicts"] = len(opposite.intersection(line["ids"]))
        group = query["category"], actor, "clean" not in measures
        found[group][line["arm"]][line["query"]] = measures
    return found


def _grades(query: dict, judged: dict, visible: set | None) -> dict[int, int] | None:
    """Return the grades of what an actor may see, or None if nobody gave any."""
    if "grades" in query:
        grades = {int(picture): grade for picture, grade in query["grades"].items()}
    elif judged:
        grades = {picture: grade["grade"] for picture, grade in judged.items()}
    else:
        return None
    return {p: g for p, g in grades.items() if visible is None or p in visible}


def write_quality(found: dict, queries: dict, base: str, texts: bool) -> None:
    """Print one block per category: the means, the differences, the losses."""
    for (category, actor, answerable), arms in sorted(found.items()):
        names = QUALITY if answerable else NOTHING
        asked = {query for of_arm in arms.values() for query in of_arm}
        whole = all(queries[query].get("complete") for query in asked)
        known = (
            "all right answers are known"
            if whole
            else "only some right answers are known, so recall is of those"
        )
        what = "" if answerable else ", nothing fits"
        print(f"\n### {category}{what} ({actor}): {len(asked)} searches, {known}\n")
        judged = any("contradicts" in m for one in arms.values() for m in one.values())
        shown = [*names, *(JUDGED if judged else ())]
        against, rows, worst = arms.get(base, {}), [], []
        for named, of_arm in _alike(arms, base):
            row = [
                named,
                *(_mean(m.get(name) for m in of_arm.values()) for name in shown),
            ]
            differences = {
                query: round(m[names[0]] - against[query][names[0]], 9)
                for query, m in of_arm.items()
                if query in against
            }
            if of_arm is against or not differences:
                rows.append([*row, None, None])
                continue
            middle, low, high = interval(
                [(queries[query]["family"], d) for query, d in differences.items()]
            )
            row.append(f"{middle:+.4f} [{low:+.4f}, {high:+.4f}]")
            won = sum(d > 0 for d in differences.values())
            lost = sorted((d, query) for query, d in differences.items() if d < 0)
            rows.append([*row, f"{won} / {len(lost)}"])
            losses = [
                f"{query} “{queries[query]['query']}” {d:+.2f}"
                if texts
                else f"{query} {d:+.2f}"
                for d, query in lost[:5]
            ]
            worst += [f"\nMost lost by {named}: {', '.join(losses)}"] if losses else []
        print(table(["arm", *shown, f"{names[0]} − {base}", "won / lost"], rows))
        print(*worst, sep="\n")


def _alike(arms: dict[str, dict], base: str) -> list[tuple[str, dict]]:
    """Put arms with the same measures for every search together, the base first."""
    groups = []
    for arm, measures in sorted(
        arms.items(), key=lambda item: (item[0] != base, item[0])
    ):
        for names, same in groups:
            if measures == same and base not in names:
                names.append(arm)
                break
        else:
            groups.append(([arm], measures))
    return [(", ".join(names), measures) for names, measures in groups]


def _mean(values: Iterable[float | None]) -> float | None:
    values = [value for value in values if value is not None]
    return float(statistics.fmean(values)) if values else None


def write_why(
    answers: list[dict], queries: dict, given: dict, visible: dict, arm: str
) -> None:
    """Print which evidence let in the first ten results of ``arm``."""
    counts = defaultdict(Counter)
    for line in answers:
        query, actor = queries[line["query"]], line["actor"]
        judged = given.get(search_of({**query, "actor": actor}), {})
        grades = _grades(query, judged, visible.get(actor))
        why = (line["server"] or {}).get("why")
        if line["arm"] != arm or grades is None or why is None:
            continue
        for picture, letters in zip(line["ids"][:10], why, strict=False):
            right = grades.get(picture, 0) >= RELEVANT
            for letter in letters:
                counts[query["category"], actor][letter, right, False] += 1
            counts[query["category"], actor][letters, right, True] += 1
    print(f"\n## What let in the first ten results of {arm}\n")
    kinds = [(right, alone) for alone in (False, True) for right in (True, False)]
    rows = [
        [*group, name, *(count[letter, *kind] for kind in kinds)]
        for group, count in sorted(counts.items())
        for letter, name in EVIDENCE.items()
    ]
    columns = ["right", "others", "right, only by this", "others, only by this"]
    print(table(["searches", "actor", "let in by", *columns], rows))


def write_speed(
    lines: list[dict], beside: list[dict], queries: dict, base: str
) -> None:
    """Print one block per setting: times, differences, and where time went."""
    settings = defaultdict(lambda: defaultdict(dict))
    for line in lines:
        request = line["query"], line["trial"]
        settings[tuple(line[n] for n in SETTING)][line["arm"]][request] = line
    writers = defaultdict(list)
    for line in beside:
        of = tuple(line[name] for name in SETTING[:-1])
        writers[of, line["beside"]] += line["ms"]
    for setting, arms in sorted(settings.items(), key=str):
        named = ", ".join(f"{n} {v}" for n, v in zip(SETTING, setting, strict=True))
        print(f"\n### {named}\n")
        rows, against = [], arms.get(base, {})
        for arm, of_arm in sorted(arms.items(), key=lambda item: item[0] != base):
            times = [line["ms"] for line in of_arm.values()]
            enough = len(times) >= ENOUGH
            row = [arm, len(times), float(np.median(times))]
            row.append(float(np.percentile(times, 95)) if enough else None)
            pairs = [
                (queries[request[0]]["family"], line["ms"], against[request]["ms"])
                for request, line in of_arm.items()
                if request in against
            ]
            if arm != base and pairs:
                logs = [(family, np.log(one / other)) for family, one, other in pairs]
                middle, low, high = np.exp(interval(logs))
                row.append(f"{middle:.2f} [{low:.2f}, {high:.2f}]")
                gap = tail(pairs) if enough else None
                row.append("{:+.0f} [{:+.0f}, {:+.0f}]".format(*gap) if gap else None)
            else:
                row += [None, None]
            spent = [
                (line["server"] or {}).get("stages", {}) for line in of_arm.values()
            ]
            row += [
                float(np.median([s.get(name, 0) for s in spent])) for name in STAGES
            ]
            row.append(
                float(np.median([line["bytes"] / 1000 for line in of_arm.values()]))
            )
            writes = writers.get((setting[:-1], arm))
            row.append(float(np.percentile(writes, 95)) if writes else None)
            rows.append(row)
        columns = ["arm", "requests", "p50 ms", "p95 ms", f"times {base}", "p95 − base"]
        print(table([*columns, *STAGES, "kB", "write p95 ms"], rows))


def write_setting(runs: list[dict]) -> None:
    """Print how the answers were collected, and once by which server."""
    seen = []
    for line in runs:
        server = {k: v for k, v in (line["server"] or {}).items() if k != "arms"}
        for name, facts in ("run", line["run"]), ("server", server):
            if facts not in seen:
                seen.append(facts)
                values = ", ".join(f"{k} {json.dumps(v)}" for k, v in facts.items())
                print(f"- {name}: {values}")


def main() -> None:
    """Print the report."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("queries", type=Path)
    parser.add_argument("answers", type=Path, nargs="+")
    parser.add_argument("--grades", type=Path)
    parser.add_argument("--base", default="head")
    parser.add_argument("--why", metavar="ARM")
    parser.add_argument("--texts", action="store_true")
    options = parser.parse_args()
    queries = {q["id"]: q for q in map(json.loads, options.queries.open())}
    given = read_grades(options.grades) if options.grades else {}
    lines = [json.loads(line) for file in options.answers for line in file.open()]
    write_setting([line for line in lines if "run" in line])
    visible = {li["actor"]: set(li["visible"]) for li in lines if "visible" in li}
    asked = [line for line in lines if "arm" in line]
    states = Counter((line["arm"], line["status"]) for line in asked)
    print(
        "\n" + table(["arm", "status", "answers"], [[*k, n] for k, n in states.items()])
    )
    good = [line for line in asked if line["status"] == 200]
    hidden = sum(
        len(set(line["ids"]) - visible[line["actor"]])
        for line in good
        if line["actor"] in visible
    )
    twice = sum(len(line["ids"]) - len(set(line["ids"])) for line in good)
    print(f"\nPictures shown without permission: {hidden}. Shown twice: {twice}.")
    print("\n## Quality")
    once = [line for line in good if not line["limit"]] or good
    found = quality(once, queries, given, visible)
    write_quality(found, queries, options.base, options.texts)
    if options.why:
        write_why(once, queries, given, visible, options.why)
    print("\n## Speed")
    beside = [line for line in lines if "beside" in line]
    write_speed(good, beside, queries, options.base)


if __name__ == "__main__":
    main()
