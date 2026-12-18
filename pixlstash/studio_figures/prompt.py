"""The 3D-figure render's words, built by fixed code (the research's idea 151).

Three parts only: the scene in plain words, as a Studio user sets it up; one
clause per person, "<name> wears <outfit set text>."; and the light sentence
from measurements of the photo (``light``). The fixed glue is the same for
every scene: "<name> is the person in <Picture n>.", which ties each name to
its head picture, and one background sentence that keeps people out of the
room's own region. No language model writes any of it.

- The main prompt (the last 10 of the 25 steps): the scene, each person's
  glue, each person's clause, the light.
- Each person's region (the first 15 steps): their glue, with their head as
  <Picture 2>, their clause and the light.
- The background region: the background sentence and the light.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# The research's background-region sentence (idea 109), word for word.
BACKGROUND = (
    "This part of the picture shows only the place itself, empty: no people "
    "here. No person, no face, no body, nobody standing, sitting, leaning or "
    "passing by; only the place's own floor, walls, furniture and things, "
    "exactly as they are in <Picture 1>."
)
# The face edit's words: <Picture 1> is the close crop of the render, <Picture
# 2> the person's own head picture. Then the sentence added for a person who
# does not wear glasses, so the edit does not keep a pair the render drew.
FACE_EDIT = (
    "Give the person in <Picture 1> the face of the person in <Picture 2>. "
    "Keep the turn of the head, where the eyes look, the light and the "
    "background of <Picture 1>."
)
NO_GLASSES = (
    " The person in <Picture 2> does not wear glasses, so the face has no glasses."
)
# Words in a person's outfit text that put something on their head (idea 230).
HEADWEAR = (
    "hat", "cap", "beanie", "beret", "helmet", "hood", "headscarf", "turban",
    "bandana", "hijab", "headband", "visor", "fedora", "tiara",
)  # fmt: skip


@dataclass
class Person:
    """One cast member as the words see them."""

    name: str
    outfit: str = ""  # the outfit set's own text
    looks: str = ""  # the person's own description


def glue(name: str, n: int) -> str:
    return f"{name} is the person in <Picture {n}>."


def _lower_first(text: str) -> str:
    """*text* with its first letter lower case, unless its first word is an
    acronym ("LED strip top" and "LED-lit vest" stay as they are)."""
    first = re.split(r"[\s-]", text, maxsplit=1)[0]
    if len(first) > 1 and first.isupper():
        return text
    return text[0].lower() + text[1:]


def _upper_first(text: str) -> str:
    return text[0].upper() + text[1:] if text else text


def clause(name: str, outfit: str) -> str:
    """'<name> wears <outfit>.', the outfit's first letter lower case; empty
    for a person with no outfit text."""
    text = (outfit or "").strip().rstrip(".")
    if not text:
        return ""
    return f"{name} wears {_lower_first(text)}."


def _and(names: list[str]) -> str:
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def scene_words(names: list[str], where: str, doings: list[str], setting: dict) -> str:
    """The scene in plain words: who is where, what each is doing, and the
    weather, time and what goes on around them. No positions: the figures
    place the people. *doings* is in cast order, one per name: two people
    may share a name."""
    lines = [f"{_and(names)} in {where}." if where else f"{_and(names)}."]
    for name, doing in zip(names, doings):
        what = (doing or "").strip().rstrip(".")
        if what:
            lines.append(f"{name}, {what}.")
    conditions = [
        (setting.get(key) or "").strip()
        for key in ("weather", "time")
        if (setting.get(key) or "").strip()
    ]
    if conditions:
        lines.append(f"{_upper_first(', '.join(conditions))}.")
    happening = (setting.get("happening") or "").strip().rstrip(".")
    if happening:
        lines.append(f"Around them: {happening}.")
    return " ".join(lines)


def texts(scene: str, people: list[Person], light: str) -> dict[str, str]:
    """``{"main", "background", "person0", "person1", …}``: the main prompt,
    the background region's and each person's region's, in cast order."""

    def join(*parts: str) -> str:
        return " ".join(p for p in parts if p)

    out = {
        "main": join(
            scene,
            *(glue(p.name, i + 2) for i, p in enumerate(people)),
            *(clause(p.name, p.outfit) for p in people),
            light,
        ),
        "background": join(BACKGROUND, light),
    }
    for i, p in enumerate(people):
        out[f"person{i}"] = join(glue(p.name, 2), clause(p.name, p.outfit), light)
    return out


def wears_glasses(person: Person) -> bool:
    """Whether the person's own words or outfit say glasses or spectacles."""
    words = f"{person.looks} {person.outfit}".lower()
    return "glasses" in words or "spectacles" in words


def face_edit_words(person: Person) -> str:
    return FACE_EDIT if wears_glasses(person) else FACE_EDIT + NO_GLASSES


def wears_headwear(person: Person) -> bool:
    """Whether the person's outfit text names something worn on the head, as a
    whole word ("cap", not "cape"). Sleeves and a hood worn down are not."""
    words = f" {re.sub(r'[^a-z]+', ' ', (person.outfit or '').lower())} "
    words = re.sub(r" cap sleeves? | hood down ", " ", words)
    return any(f" {w} " in words or f" {w}s " in words for w in HEADWEAR)
