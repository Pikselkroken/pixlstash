"""The 3D-figure render's words, built by fixed code (the research's idea 151).

Three parts only: the scene in plain words, as a Studio user sets it up; one
clause per person, "<name> wears <outfit set text>."; and the light sentence
from measurements of the photo (``light``). The fixed glue is the same for
every scene: "<name> is the person in <Picture n>.", which ties each name to
its head picture, and one background sentence that keeps people out of the
room's own region. No language model writes any of it.

- The main prompt (23 of the 25 steps): the scene, each person's glue, each
  person's clause, the light.
- Each person's region (the first 2 steps): their glue, with their head as
  <Picture 2>, their clause and the light.
- The background region: the background sentence and the light.
"""

from __future__ import annotations

from dataclasses import dataclass

# The research's background-region sentence (idea 109), word for word.
BACKGROUND = (
    "This part of the picture shows only the place itself, empty: no people "
    "here. No person, no face, no body, nobody standing, sitting, leaning or "
    "passing by; only the place's own floor, walls, furniture and things, "
    "exactly as they are in <Picture 1>."
)
# The head swap's words (#546), and the sentence added for a person who does
# not wear glasses, so the swap does not keep a pair the render drew.
HEAD_SWAP = (
    "head_swap: start with <image1> as the base image, keeping its lighting, "
    "environment, and background. remove the head from <image1> completely "
    "and replace it with the head from <image2>, strictly preserving the hair, "
    "eye color, nose structure from <image2>. copy the direction of the eye, "
    "head rotation, micro expressions from <image1>, high quality, sharp "
    "details, 4k"
)
NO_GLASSES = (
    " The person in <image2> does not wear glasses, so the new head has no glasses."
)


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
    acronym ("LED strip top" stays as it is)."""
    first = text.split(" ", 1)[0]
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


def head_swap_words(person: Person) -> str:
    return HEAD_SWAP if wears_glasses(person) else HEAD_SWAP + NO_GLASSES
