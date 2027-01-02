"""How good a ranked answer is, and how sure a difference between two is."""

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence

import numpy as np

# The evidence that can let a picture in, and the letter that stands for it.
EVIDENCE = {"t": "tags", "s": "sbert", "c": "clip", "x": "texts"}
# Grades: 0 irrelevant, 1 weak, 2 relevant, 3 exact.
RELEVANT = 2
AT = 10
# Better when lower; every other measure is better when higher.
LOWER_IS_BETTER = {"false_hits", "irrelevant@10"}


def measure(ids: Sequence[int], size: int, grades: Mapping[int, int]) -> dict:
    """Return the measures of one answer.

    Recall counts the graded pictures only. Whether those are all there are
    depends on how the grades were made, so the report has to say it.

    Args:
        ids: The first pictures of the answer, best first; 50 are enough.
        size: How many pictures the answer has.
        grades: The grade of each picture that somebody or something judged.
            A picture that is not in it counts as irrelevant.
    """
    first = [grades.get(picture) for picture in ids[:AT]]
    unjudged = {"unjudged@10": first.count(None) / len(first)} if first else {}
    relevant = {picture for picture, grade in grades.items() if grade >= RELEVANT}
    if not relevant:
        return {"size": size, "false_hits": size, "clean": float(not size), **unjudged}
    gains = [2 ** (grade or 0) - 1 for grade in first]
    best = sorted((2**grade - 1 for grade in grades.values()), reverse=True)[:AT]
    found = [picture in relevant for picture in ids]
    return {
        "size": size,
        "ndcg@10": _discounted(gains) / _discounted(best),
        "success@1": float(any(found[:1])),
        "success@10": float(any(found[:AT])),
        "precision@10": sum(found[:AT]) / AT,
        "irrelevant@10": first.count(0) + first.count(None),
        **{f"recall@{n}": sum(found[:n]) / len(relevant) for n in (10, 30, 50)},
        **unjudged,
    }


def _discounted(gains: Iterable[float]) -> float:
    return sum(gain / math.log2(place + 2) for place, gain in enumerate(gains))


def interval(
    differences: Iterable[tuple[str, float]], *, seed: int = 1, draws: int = 10_000
) -> tuple[float, float, float]:
    """Return the mean difference, and the least and most of its 95 % interval.

    Whole families of queries are drawn again and again, not single queries:
    "red car" and "a red car" do not count as two independent findings.

    Args:
        differences: The family of each query and what one search scores more
            than the other on it.
        seed: Makes the draws the same every time.
        draws: How often to draw.
    """
    families = defaultdict(list)
    for family, difference in differences:
        families[family].append(difference)
    sums = np.array([sum(values) for values in families.values()])
    counts = np.array([len(values) for values in families.values()])
    drawn = np.random.default_rng(seed).integers(len(sums), size=(draws, len(sums)))
    means = sums[drawn].sum(axis=1) / counts[drawn].sum(axis=1)
    low, high = np.percentile(means, (2.5, 97.5))
    return float(sums.sum() / counts.sum()), float(low), float(high)


def tail(
    times: Iterable[tuple[str, float, float]], *, seed: int = 1, draws: int = 2_000
) -> tuple[float, float, float]:
    """Return how much longer the 95th percentile takes, with a 95 % interval.

    Args:
        times: The family of each request, and how long one search and the
            other took for it.
        seed: Makes the draws the same every time.
        draws: How often to draw.
    """
    families = defaultdict(list)
    for family, one, other in times:
        families[family].append((one, other))
    groups = [np.array(pairs) for pairs in families.values()]
    rng = np.random.default_rng(seed)

    def gap(pairs: np.ndarray) -> float:
        one, other = np.percentile(pairs, 95, axis=0)
        return one - other

    gaps = [
        gap(
            np.concatenate(
                [groups[n] for n in rng.integers(len(groups), size=len(groups))]
            )
        )
        for _ in range(draws)
    ]
    low, high = np.percentile(gaps, (2.5, 97.5))
    return float(gap(np.concatenate(groups))), float(low), float(high)
