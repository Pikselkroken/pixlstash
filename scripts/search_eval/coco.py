"""Make searches with known answers from COCO's captions and object lists.

    python scripts/search_eval/coco.py HOME CAPTIONS INSTANCES OUT

CAPTIONS and INSTANCES are COCO's own files (https://cocodataset.org), and
HOME holds the photos, uploaded with ``library.py add``. The object lists name
80 kinds of things and are complete for them, so "dog umbrella" has every right
answer, and a pair that no photo shows has none. Captions leave things out: a
photo that they do not call "red car" may still show one.
"""

import argparse
import json
import random
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path

import safety

COLOURS = "red blue green black white yellow brown orange pink".split()
WORN = "shirt jacket hat dress helmet".split()
NUMBERS = {2: "two", 3: "three", 4: "four"}
PLURALS = {"person": "people", "sheep": "sheep", "bus": "buses", "knife": "knives"}
# Smaller than this part of the photo, a thing is a weak answer.
SMALL = 0.01
# A search needs this many right answers, or things this common, to say much.
ENOUGH = 3


@dataclass
class Photo:
    """What COCO says about one photo.

    Attributes:
        captions: The descriptions people wrote, in lower case.
        counts: How many of each thing it shows.
        sizes: The part of the photo that the largest of each thing fills.
        crowds: Things it shows in a group that nobody counted.
    """

    captions: list[str] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    sizes: defaultdict = field(default_factory=lambda: defaultdict(float))
    crowds: set[str] = field(default_factory=set)

    def says(self, pattern: str) -> bool:
        """Return whether a caption holds the words of ``pattern``."""
        return any(re.search(rf"\b{pattern}\b", text) for text in self.captions)

    def grade(self, thing: str) -> int:
        """Return how good an answer the photo is to a search for ``thing``."""
        if thing not in self.sizes:
            return 0
        large = self.sizes[thing] >= SMALL or self.says(f"{thing}(s|es)?")
        return 2 if large else 1


def read(captions: Path, instances: Path, ids: dict[str, int]) -> dict[int, Photo]:
    """Return what COCO says about each uploaded photo, by picture id."""
    lists = json.loads(instances.read_text())
    images = {image["id"]: image for image in lists["images"]}
    photos = {
        number: ids[image["file_name"]]
        for number, image in images.items()
        if ids.get(image["file_name"])
    }
    known = {picture: Photo() for picture in photos.values()}
    for line in json.loads(captions.read_text())["annotations"]:
        if line["image_id"] in photos:
            text = " ".join(re.findall(r"[a-z0-9'-]+", line["caption"].lower()))
            known[photos[line["image_id"]]].captions.append(text)
    names = {kind["id"]: kind["name"] for kind in lists["categories"]}
    for line in lists["annotations"]:
        if line["image_id"] not in photos:
            continue
        photo, image = known[photos[line["image_id"]]], images[line["image_id"]]
        thing, part = names[line["category_id"]], image["width"] * image["height"]
        photo.sizes[thing] = max(photo.sizes[thing], line["area"] / part)
        if line["iscrowd"]:
            photo.crowds.add(thing)
        else:
            photo.counts[thing] += 1
    return known


def queries(photos: dict[int, Photo], most: int, seed: int) -> list[dict]:
    """Return the searches, at most ``most`` of each category."""
    made = defaultdict(list)

    def add(category: str, family: str, query: str, grades: dict, complete=True):
        grades = {picture: grade for picture, grade in grades.items() if grade}
        made[category].append(
            {"category": category, "family": family, "query": query}
            | {"complete": complete, "grades": grades}
        )

    shown = Counter(thing for photo in photos.values() for thing in photo.sizes)
    things = sorted(thing for thing, n in shown.items() if n >= ENOUGH)
    for thing in things:
        add("thing", thing, thing, {i: p.grade(thing) for i, p in photos.items()})
        for number, word in NUMBERS.items():
            exactly = {
                i: 2 * (p.counts[thing] == number and thing not in p.crowds)
                for i, p in photos.items()
            }
            if sum(map(bool, exactly.values())) >= ENOUGH:
                query = f"{word} {PLURALS.get(thing, thing + 's')}"
                add("count", thing, query, exactly)
    for one, other in combinations(things, 2):
        both = {i: min(p.grade(one), p.grade(other)) for i, p in photos.items()}
        together = Counter(both.values())
        if together[2] >= ENOUGH:
            add("two things", f"{one} {other}", f"{one} {other}", both)
        elif len(together) == 1 and min(shown[one], shown[other]) >= 5 * ENOUGH:
            add("no answer", f"{one} {other}", f"{one} {other}", {})
    for thing in (*things, *WORN):
        for colour in COLOURS:
            named = rf"{colour} (\w+ )?{thing}(s|es)?"
            said = {i: 2 * p.says(named) for i, p in photos.items()}
            if sum(map(bool, said.values())) >= ENOUGH:
                add("colour", thing, f"{colour} {thing}", said, False)
    for picture, photo in photos.items():
        text = max(photo.captions, key=len)
        if len(text.split()) >= 9:
            add("scene", str(picture), text, {picture: 3}, False)
    draw = random.Random(seed)
    chosen = [q for some in made.values() for q in draw.sample(some, len(some))[:most]]
    return [{"id": f"coco-{n}", **query} for n, query in enumerate(chosen)]


def main() -> None:
    """Write the searches, one JSON object per line, as collect.py reads them."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for name in ("home", "captions", "instances", "out"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--most", type=int, default=100, help="of each category")
    parser.add_argument("--seed", type=int, default=1)
    options = parser.parse_args()
    ids = json.loads((options.home / "photos.json").read_text())
    photos = read(options.captions, options.instances, ids)
    made = queries(photos, options.most, options.seed)
    safety.outside_git(options.out).write_text(
        "".join(json.dumps(query) + "\n" for query in made)
    )
    print(f"{len(photos)} photos:", dict(Counter(q["category"] for q in made)))


if __name__ == "__main__":
    main()
