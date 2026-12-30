"""The 3D-figure render's words, built by fixed code (the research's idea 151).

Four parts only: the scene in plain words, as a Studio user sets it up; one
clause per person, "<name> wears <outfit set text>."; one line per prop,
"<prop set text>, <state>, held by <name>."; and the light sentence from
measurements of the photo (``light``). Each person's own region also starts
with what they are doing, as a full sentence. An outfit or prop whose picture the
render carries cites it, "(<Picture n>)". The fixed glue is the same for
every scene: "<name> is the person in <Picture n>.", which ties each name to
its head picture, and one background sentence that keeps people out of the
room's own region. No language model writes any of it.

- The main prompt (the last 10 of the 25 steps): the scene, each person's
  glue, each person's clause, each prop's line, the light. Its pictures are
  the canvas, the heads, then the outfits and the props that have one.
- Each person's region (the first 15 steps): what they are doing as a full
  sentence (ideas 288, 316), their glue, with their head as <Picture 2>, their
  clause, the lines of the props they hold, and the light; its pictures are
  the canvas, their head, their outfit and those props.
- Each prop not held by anyone: its line, with its picture as <Picture 2>,
  and the light, for its own region when it has a box.
- The background region: the background sentence and the light.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import count

from pixlstash.services.character_sheet import _phrase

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
# First words that end like a verb ("leaning", "hails") and are none.
NOT_A_VERB = frozenset(
    "during nothing something anything everything morning evening ceiling lots "
    "always as his its this perhaps sometimes towards upstairs downstairs "
    "indoors outdoors "
    "ankles arms elbows eyes fingers fists glasses hands headphones knees legs "
    "lips palms shoulders sleeves sunglasses wrists".split()
)
# What follows "they" when a name stands in for it.
THEY_TO_NAME = {
    "are": "is", "have": "has", "were": "was",
    "'re": "'s", "'ve": "'s", "’re": "’s", "’ve": "’s",
}  # fmt: skip
# "leaning", with a vowel before the "ing", so not "sing" or "bring".
_ING = r"\w*[aeiouy]\w*ing"


@dataclass
class Person:
    """One cast member as the words see them."""

    name: str
    outfit: str = ""  # the outfit set's own text
    looks: str = ""  # the person's own description
    outfit_pictured: bool = False  # the render carries the outfit's picture
    doing: str = ""  # what they are doing in the scene, as the user wrote it


@dataclass
class Thing:
    """One of the scene's props as the words see it."""

    what: str  # the prop set's own text
    state: str = ""
    holder: int | None = None  # who holds it, by cast order
    pictured: bool = False  # the render carries its picture


def glue(name: str, n: int) -> str:
    return f"{name} is the person in <Picture {n}>."


def _upper_first(text: str) -> str:
    return text[0].upper() + text[1:] if text else text


def _cite(n: int | None) -> str:
    return f" (<Picture {n}>)" if n else ""


def clause(name: str, outfit: str, n: int | None = None) -> str:
    """'<name> wears <outfit>.', the outfit's first letter lower case unless
    its first word is an acronym, and its picture cited when it is
    <Picture *n*>; empty for a person with no outfit text."""
    text = _phrase(outfit)
    if not text:
        return ""
    return f"{name} wears {text}{_cite(n)}."


def doing_sentence(name: str, doing: str) -> str:
    """What the person is doing as a full sentence with their name; empty when
    nothing is said.

    Users write it their own way: "leaning on the bar" and "she's leaning on
    the bar" get the name (and "is"), "leans on the bar" and "she leans on the
    bar" the name, and words that start with the person's name keep it.
    Anything else is said as the main prompt says it, "<name>, <doing>."."""
    text = " ".join((doing or "").split()).rstrip(" .,")
    if not text:
        return ""
    end = "" if text[-1] in "!?" else "."
    own = "|".join(re.escape(n) for n in (name, *name.split()[:1]) if n)
    subject = re.match(
        rf"(?:(?P<own>{own})|(?P<they>they)|he|she)(?=[\s,:'’]|$)", text, re.I
    )
    who, rest = name, text
    if subject:
        rest = text[subject.end() :].lstrip(" ,:")
        if not rest:
            return ""
        if subject["own"] and subject["own"].lower() != name.lower():
            who = _upper_first(subject["own"])  # their first name alone
    if subject and not subject["own"]:  # "she's leaning", not "Ann's painting"
        rest = re.sub(rf"^['’](?:s|re)\s+(?={_ING}\b)", "is ", rest, flags=re.I)
    first = re.match(r"['’]?\w*", rest)[0]
    word = first.lower()
    if subject and subject["they"] and word != "is":
        if word in THEY_TO_NAME:
            rest = THEY_TO_NAME[word] + rest[len(first) :]
        elif not re.fullmatch(_ING, word):
            return f"{name}, they {rest}{end}"  # "they lean" does not fit a name
    if rest[0] in "'’":  # "she's got a glass", "Ann's hand is on the bar"
        return f"{who}{rest}{end}"
    whole = word not in NOT_A_VERB and rest[len(first) :][:1] not in ("'", "’", "-")
    if whole and re.fullmatch(_ING, word):
        return f"{who} is {word}{rest[len(first) :]}{end}"
    if subject:
        return f"{who} {rest}{end}"
    if whole and re.fullmatch(r"\w*[^\W\dsu]s", word):
        return f"{who} {word}{rest[len(first) :]}{end}"
    return f"{name}, {text}{end}"


def thing_line(thing: Thing, n: int | None, holder: str = "") -> str:
    """'<what> (<Picture n>), <state>, held by <holder>.', as the Studio's
    own shots say a prop."""
    text = f"{_upper_first(thing.what.strip().rstrip('.'))}{_cite(n)}"
    state = thing.state.strip().rstrip(".")
    if state:
        text += f", {state}"
    if holder:
        text += f", held by {holder}"
    return f"{text}."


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
    phrased = (_phrase(setting.get(key) or "") for key in ("weather", "time"))
    conditions = [part for part in phrased if part]
    if conditions:
        lines.append(f"{_upper_first(', '.join(conditions))}.")
    happening = (setting.get("happening") or "").strip().rstrip(".")
    if happening:
        lines.append(f"Around them: {happening}.")
    return " ".join(lines)


def texts(
    scene: str, people: list[Person], light: str, things: Sequence[Thing] = ()
) -> dict[str, str]:
    """``{"main", "background", "person0", …, "prop0", …}``: the main prompt,
    the background region's, each person's region's in cast order, and each
    prop's not held by anyone, by its place in *things*.

    The pictures are numbered in the order ``graphs.render_graph`` feeds them:
    the canvas, the heads, the pictured outfits in cast order, the pictured
    props in *things*' order."""

    def join(*parts: str) -> str:
        return " ".join(p for p in parts if p)

    def holder(thing: Thing) -> str:
        return people[thing.holder].name if thing.holder is not None else ""

    numbers = count(len(people) + 2)
    outfit_n = [next(numbers) if p.outfit_pictured else None for p in people]
    thing_n = [next(numbers) if t.pictured else None for t in things]
    out = {
        "main": join(
            scene,
            *(glue(p.name, i + 2) for i, p in enumerate(people)),
            *(clause(p.name, p.outfit, n) for p, n in zip(people, outfit_n)),
            *(thing_line(t, n, holder(t)) for t, n in zip(things, thing_n)),
            light,
        ),
        "background": join(BACKGROUND, light),
    }
    for i, p in enumerate(people):
        numbers = count(3)
        out[f"person{i}"] = join(
            doing_sentence(p.name, p.doing),
            glue(p.name, 2),
            clause(p.name, p.outfit, next(numbers) if p.outfit_pictured else None),
            *(
                thing_line(t, next(numbers) if t.pictured else None, p.name)
                for t in things
                if t.holder == i
            ),
            light,
        )
    for j, t in enumerate(things):
        if t.holder is None:
            out[f"prop{j}"] = join(thing_line(t, 2 if t.pictured else None), light)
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
