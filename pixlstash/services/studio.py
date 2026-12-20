"""The Studio's scene shots (#2819): what one shoot of a scene sends.

A shot is a prompt and the reference pictures it names, written from the
scene: the location's view the camera takes, each cast member in their outfit
doing what the scene says, the props in their state, and what the location is
doing. The run itself is ``POST /workflows/run`` with the workflow the owner
picks; the shot fills its prompt and its picture inputs, in the order given.

Angles follow the sheets (#2817): a location's panels are Wide, Reverse, Left,
Right and an outfit's or prop's Front, ¾, Side, Back, cut and imported in that
order, so a set's members by ascending id are its angles.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from sqlmodel import Session, select

from pixlstash.db_models import (
    Character,
    Face,
    Picture,
    PictureSet,
    PictureSetMember,
)
from pixlstash.db_models.adapter_attachment import (
    ENTITY_CHARACTER,
    AdapterAttachment,
)
from pixlstash.db_models.studio import Scene
from pixlstash.pixl_logging import get_logger
from pixlstash.scoring.character_likeness import select_reference_faces_for_character
from pixlstash.services.character_sheet import PANEL_COUNT, _phrase
from pixlstash.training.dataset_picker import face_room, framing_label

logger = get_logger(__name__)

# How far the camera may move from the location picture it is seen from
# (``camera.hold``), said after the place and its picture.
HOLDS = {
    "exact": "seen from the same camera viewpoint: everything stays exactly as in that picture",
    "near": "seen from about where that picture was taken; the camera may step and turn a little",
    "loose": "the camera may stand anywhere in it",
}
SHOTS = {
    "wide": "A wide shot",
    "medium": "A medium shot",
    "close": "A close-up",
}
NEGATIVE = "blurry, distorted faces, extra people, extra limbs, text, watermark"


@dataclass
class Item:
    """A set the Studio uses: its name, its description and its angles."""

    name: str
    description: str = ""
    picture_ids: list[int] = field(default_factory=list)


@dataclass
class Person:
    """A cast member as a shot sees them."""

    name: str
    description: str = ""
    reference_ids: list[int] = field(default_factory=list)
    loras: list[str] = field(default_factory=list)


def angles(session: Session, set_id: int | None) -> list[int]:
    """The set's still pictures in angle order (ascending id), or none.

    A video in the set (More angles files its shots video with the views) is
    no angle: a model takes pictures as references, and ComfyUI's picture
    loader reads a video as one frame of it. The overview lists the same
    stills first and the videos after, so a view number names the same
    picture on the stage and in the shot.
    """
    if set_id is None:
        return []
    return list(
        session.exec(
            select(PictureSetMember.picture_id)
            .join(Picture, Picture.id == PictureSetMember.picture_id)
            .where(
                PictureSetMember.set_id == set_id,
                Picture.deleted.is_(False),
                Picture.is_video.is_(False),
            )
            .order_by(PictureSetMember.picture_id)
        ).all()
    )


def _stills(session: Session, picture_ids: list[int]) -> list[int]:
    """*picture_ids* in their order, less the deleted pictures and the videos."""
    if not picture_ids:
        return []
    kept = set(
        session.exec(
            select(Picture.id).where(
                Picture.id.in_(picture_ids),
                Picture.deleted.is_(False),
                Picture.is_video.is_(False),
            )
        ).all()
    )
    return [pid for pid in picture_ids if pid in kept]


def item(session: Session, set_id: int | None) -> Item | None:
    """The set *set_id* as an item, or None when it is gone."""
    if set_id is None:
        return None
    found = session.get(PictureSet, set_id)
    if found is None:
        return None
    return Item(
        name=found.name,
        description=(found.description or "").strip(),
        picture_ids=angles(session, set_id),
    )


def person(session: Session, character_id: int) -> Person | None:
    """Who the cast member is: words, reference pictures and LoRAs.

    The reference pictures are the ones every other part of the app uses
    (``select_reference_faces_for_character``): the picked reference cluster
    when there is one, else the person's best-rated faces. Reading the
    cluster alone left a person who never had one picked with no reference.
    Only stills: a face found in a video is no reference picture.
    """
    found = session.get(Character, character_id)
    if found is None:
        return None
    refs = _stills(
        session,
        list(
            dict.fromkeys(
                face.picture_id
                for face in select_reference_faces_for_character(session, character_id)
                if face.picture_id is not None
            )
        ),
    )
    if not refs and found.thumbnail_picture_id:
        refs = _stills(session, [found.thumbnail_picture_id])
    loras = list(
        session.exec(
            select(AdapterAttachment.adapter_sha256).where(
                AdapterAttachment.entity_type == ENTITY_CHARACTER,
                AdapterAttachment.entity_id == character_id,
            )
        ).all()
    )
    return Person(
        name=found.name,
        description=(found.description or "").strip(),
        reference_ids=refs,
        loras=loras,
    )


def place_words(box) -> str:
    """Where a box stands, in words: left, centre or right, near or far."""
    try:
        x, _y, w, h = (float(v) for v in box)
    except (TypeError, ValueError):
        return ""
    centre = x + w / 2
    side = (
        "on the left"
        if centre < 0.36
        else "on the right"
        if centre > 0.64
        else "in the centre"
    )
    depth = " in the foreground" if h > 0.6 else " in the background" if h < 0.3 else ""
    return side + depth


# Where an edge of a box falls, as the nearest of these shares of the frame,
# in words: MiniMax H3 Image draws numbers it is given as axis labels.
_SHARES = (
    (0.1, "one tenth"),
    (0.2, "a fifth"),
    (0.25, "a quarter"),
    (0.3, "three tenths"),
    (1 / 3, "a third"),
    (0.4, "two fifths"),
    (0.5, "half"),
    (0.6, "three fifths"),
    (2 / 3, "two thirds"),
    (0.7, "seven tenths"),
    (0.75, "three quarters"),
    (0.8, "four fifths"),
    (0.9, "nine tenths"),
)


def _share(v: float) -> str | None:
    """The share of the frame *v* is nearest, or None at an edge (0 or 1)."""
    if v < 0.05 or v > 0.95:
        return None
    return min(_SHARES, key=lambda share: abs(share[0] - v))[1]


def _span(start: float, end: float, axis: str, low: str, high: str) -> str:
    """From where to where along one axis, in shares of the frame."""
    a, b = _share(start), _share(end)
    if a is not None and a == b:
        return f"at about {a} of the way {axis}"
    if a is None and b is None:
        return f"from the {low} to the {high} of the frame"
    if a is None:
        return f"from the {low} of the frame to {b} of the way {axis}"
    if b is None:
        return f"from {a} of the way {axis} to the {high} of the frame"
    return f"from {a} to {b} of the way {axis}"


def layout_words(box) -> str:
    """Where a box stands as placement words: how big it is, where its left
    and right edges fall across the frame and its top and bottom down it, as
    shares of the frame ("from a fifth to two fifths of the way across").

    No numbers: MiniMax H3 Image draws numbers it is given as axis labels on
    the picture (found by ComfyUI-H3Image-LayoutKit). Edges in shares put a box
    about a tenth of the frame closer than thirds did, on the same scene.
    """
    try:
        x, y, w, h = (float(v) for v in box)
    except (TypeError, ValueError):
        return ""
    if w <= 0 or h <= 0:
        return ""
    # Clamped to the frame, as grid_box clamps: an edge past it reads as the
    # frame's edge, and a box wholly off it has no place to say.
    x0, y0, x1, y1 = (max(0.0, min(1.0, v)) for v in (x, y, x + w, y + h))
    if x1 <= x0 or y1 <= y0:
        return ""
    w, h = x1 - x0, y1 - y0
    area = w * h
    size = (
        "small"
        if area < 0.015
        else "fairly small"
        if area < 0.05
        else "medium-sized"
        if area < 0.15
        else "large"
    )
    across = _span(x0, x1, "across", "left edge", "right edge")
    down = _span(y0, y1, "down", "top", "bottom")
    return f"{size}, {across}, {down}"


# A laid-out shot says how many people in words, as it says everything else:
# MiniMax H3 Image draws a number it is given, so none may reach the prompt.
_ONES = (
    "no",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
)
_TENS = (
    "",
    "",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
)


def _count_words(n: int) -> str:
    """*n* (0 to 99) in words: ``twelve``, ``thirty-two``."""
    tens, ones = divmod(n, 10)
    if n < 20:
        return _ONES[n]
    return _TENS[tens] + (f"-{_ONES[ones]}" if ones else "")


def _box_left(box) -> float | None:
    try:
        return float(box[0]) if layout_words(box) else None
    except (TypeError, IndexError, ValueError):
        return None


def grid_box(box) -> str:
    """A box as Krea 2 BBOX's grounding grid reads it: ``[x0,y0,x1,y1]`` on
    0 to 1000, x first, origin top left; "" when it is not a box."""
    try:
        x, y, w, h = (float(v) for v in box)
    except (TypeError, ValueError):
        return ""
    if w <= 0 or h <= 0:
        return ""
    edges = [max(0.0, min(1.0, v)) for v in (x, y, x + w, y + h)]
    x0, y0, x1, y1 = (round(v * 1000) for v in edges)
    if x1 <= x0 or y1 <= y0:
        return ""
    return f"[{x0},{y0},{x1},{y1}]"


def frame_box(box) -> list[float] | None:
    """*box* (``[x, y, w, h]``, shares of the frame) cut to the frame, or
    ``None`` when nothing of it is inside. A scene box saved through the API
    can hang past the edge, and the run refuses a collage box that does."""
    try:
        x, y, w, h = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    x0, y0 = max(0.0, x), max(0.0, y)
    x1, y1 = min(1.0, x + w), min(1.0, y + h)
    if x1 <= x0 or y1 <= y0:
        return None
    return [round(v, 6) for v in (x0, y0, x1 - x0, y1 - y0)]


def _angle(pose: str, view: int) -> int:
    """Which of an outfit's or prop's angles the camera sees."""
    if view == 1:
        return 3  # the Reverse view sees the Back
    # "_" parts words as a space does, as in tags like "from_side".
    words = (pose or "").lower().replace("_", " ")
    # A space, a hyphen (the non-breaking U+2011 too), or an en or em dash
    # between two words.
    gap = r"[\s\-\u2011\u2013\u2014]"
    # ¾ is a turn, not an amount or a length: "three quarters full", "¾
    # eaten", "three quarters of the way", "3/4 sleeves". "Full body" and
    # "full length" are framing: "three-quarter full-body pose" is a turn.
    amount = (
        rf"(?:full|empty)\b(?!{gap}*(?:body|length))"
        r"|filled|eaten|drunk|of|length|sleeves?"
    )
    if re.search(
        rf"(?:¾|(?<!\d)3\s*/\s*4(?!\d)|three{gap}*quarters?\b)"
        rf"(?!{gap}*(?:{amount})\b)",
        words,
    ):
        return 1
    # Whole words: "inside" or "beside" is no side view, and neither is
    # people standing side by side.
    words = re.sub(rf"\bside{gap}+by{gap}+side\b", "", words)
    if re.search(r"\b(side|sideways|profile)\b", words):
        return 2
    return 0


# How a prompt names its n-th reference picture: plainly, or as MiniMax H3
# Image's conditioning reads it.
PICTURE_TAGS = ("picture {n}", "<Picture {n}>")
# A collage entry that is a person: a grey figure of their size, not a picture.
FIGURE = "figure"


def _pick(ids: list[int], index: int) -> int | None:
    if not ids:
        return None
    return ids[index] if index < len(ids) else ids[0]


def _view(scene: Scene, location: Item | None) -> int:
    """The location's view the camera takes: the scene's, when the location
    has a picture for it, else the first. Outfits and props turn with it."""
    view = max(0, int((scene.camera or {}).get("view") or 0))
    if location is None or view >= len(location.picture_ids):
        return 0
    return view


def _grounded_boxes(
    scene: Scene, people: dict[int, Person], props: dict[int, Item]
) -> bool:
    """Whether *scene* has a line a grounded shot boxes: a cast member it can
    show (in *people*) with a box, or a prop it can show that is not held by a
    cast member it can show, with a box. The same lines _grounded_shot writes."""
    cast = [m for m in (scene.cast or []) if m.get("character_id") in people]
    names = {m["character_id"] for m in cast}
    if any(grid_box(m.get("box")) for m in cast):
        return True
    return any(
        grid_box(e.get("box"))
        for e in (scene.props or [])
        if props.get(e.get("set_id")) is not None and e.get("held_by") not in names
    )


def compose_shot(
    scene: Scene,
    *,
    location: Item | None,
    people: dict[int, Person],
    outfits: dict[int, Item],
    props: dict[int, Item],
    kind: str = "still",
    from_picture_id: int | None = None,
    max_references: int = 8,
    picture_tag: str = PICTURE_TAGS[0],
    composition: bool = False,
    grounded: bool = False,
) -> dict:
    """The prompt, references, LoRAs and collage of one shot of *scene*.

    A clip through MiniMax H3's video model (``<Picture {n}>`` tags) is written
    in that model's own reference format instead (``_reference_clip``).

    With *grounded*, for a model trained on box lines (Krea 2 BBOX), a still
    with anything boxed is written in that model's grounding form instead
    (``_grounded_shot``), and gets no collage.

    With *composition*, a laid-out still (see ``_compose_shot``) also gets its
    collage: the run draws it over the place's picture, which it then stands in
    for as picture 1, the prompt gains the collage sentence, and
    ``composition`` lists the boxed items left to right: a person's grey figure
    or a prop's picture. When no person is boxed and no boxed prop is cited, the
    shot is what it would be without *composition*, and ``composition`` is empty.
    """
    arguments = dict(
        location=location,
        people=people,
        outfits=outfits,
        props=props,
        kind=kind,
        from_picture_id=from_picture_id,
        picture_tag=picture_tag,
    )
    if (
        grounded
        and kind == "still"
        and from_picture_id is None
        and _grounded_boxes(scene, people, props)
    ):
        return _grounded_shot(
            scene,
            location=location,
            people=people,
            outfits=outfits,
            props=props,
            max_references=max_references,
            picture_tag=picture_tag,
        )
    if kind == "clip" and picture_tag == PICTURE_TAGS[1]:
        return _reference_clip(
            scene,
            location=location,
            people=people,
            outfits=outfits,
            props=props,
            from_picture_id=from_picture_id,
            max_references=max_references,
        )
    if composition and kind == "still" and from_picture_id is None:
        collaged = _compose_shot(
            scene, max_references=max_references, collage=True, **arguments
        )
        if collaged["composition"]:
            return collaged
    return _compose_shot(scene, max_references=max_references, **arguments)


# How a MiniMax clip's one shot is framed, in its guide's camera words.
_CLIP_SHOTS = {
    "wide": "A static wide shot at eye level",
    "medium": "A static medium shot at eye level",
    "close": "A static close-up at eye level",
}
_QUOTED = re.compile(r"[\"\u201c]([^\"\u201d]+)[\"\u201d]")


def _spoken(text: str) -> tuple[str, bool]:
    """*text* with each quoted line as MiniMax H3 dialogue
    (``<d>[English] ...</d>``), and whether it had any."""
    found = False

    def line(match: re.Match) -> str:
        nonlocal found
        said = match.group(1).strip()
        if not said:
            # Quotes of nothing but spaces are no line; a bare full stop would
            # be read aloud as dialogue.
            return ""
        found = True
        if said[-1:] not in ".?!":
            said += "."
        return f"<d>[English] {said}</d>"

    return _QUOTED.sub(line, text), found


def _reference_clip(
    scene: Scene,
    *,
    location: Item | None,
    people: dict[int, Person],
    outfits: dict[int, Item],
    props: dict[int, Item],
    from_picture_id: int | None,
    max_references: int,
) -> dict:
    """A clip in MiniMax H3's full-reference format (its
    VIDEO_PROMPT_WRITING_GUIDE_ref): ``subject_definitions`` (each person, the
    place and each thing as a ``<Subject N>`` defined by its ``<Picture N>``),
    ``summary`` with its task type, ``retention_analysis`` (everything
    ``fully_preserved``), ``detailed_description`` (one shot, people where the
    boxes put them, quoted lines as ``<d>`` dialogue with speaker ids), and the
    two sound sections. The model was trained on prompts in this shape; prose
    left its references unattached.

    From a still, the still is ``<Picture 1>`` and the shot begins from it
    (``keyframe completion``); the people's and things' pictures follow it, so
    they keep their faces and clothes as they move.
    """
    tag = PICTURE_TAGS[1]
    camera = scene.camera or {}
    view = max(0, int(camera.get("view") or 0))
    setting = scene.setting or {}
    references: list[int] = []
    loras: list[str] = []

    def cite(picture_id: int | None) -> str:
        if picture_id is None:
            return ""
        if picture_id in references:
            return tag.format(n=references.index(picture_id) + 1)
        if len(references) >= max_references:
            return ""
        references.append(picture_id)
        return tag.format(n=len(references))

    still = cite(from_picture_id) if from_picture_id is not None else ""
    definitions: list[str] = []
    retention: list[str] = []
    subjects = 0

    def subject(definition: str, kept: str) -> str:
        nonlocal subjects
        subjects += 1
        label = f"<Subject {subjects}>"
        definitions.append(f"{label} {definition}")
        retention.append(f"{label} (appears in [Shot 1]): fully_preserved - {kept}")
        return label

    place = ""
    if location is not None:
        where = (location.description or location.name).rstrip(".")
        if still:
            seen = f"the place seen in {still}"
        else:
            picture = cite(_pick(location.picture_ids, view))
            seen = f"the place in {picture}" if picture else "the place"
        place = subject(
            f"is {location.name}, {seen}: {where}.",
            "its layout, furniture, materials and light are retained.",
        )

    cast = [m for m in (scene.cast or []) if m.get("character_id") in people]
    labels: dict[int, str] = {}
    names: dict[int, str] = {}
    beats: list[str] = []
    speakers = 0
    for member in cast:
        who = people[member["character_id"]]
        names[member["character_id"]] = who.name
        brings = member.get("brings") or "refs"
        definition = f"is {who.name}"
        if who.description:
            definition += f", {who.description.rstrip('.')}"
        if brings == "refs":
            face = cite(who.reference_ids[0]) if who.reference_ids else ""
            if face:
                definition += f", the person in {face}"
        elif brings == "lora":
            loras.extend(sha for sha in who.loras if sha not in loras)
        outfit = outfits.get(member.get("outfit_set_id"))
        kept = f"{who.name}'s face and hair"
        clothed = False
        if outfit is not None:
            wear = (outfit.description or outfit.name).rstrip(".")
            worn = cite(_pick(outfit.picture_ids, _angle(member.get("pose"), view)))
            definition += f", wearing {wear}" + (f" from {worn}" if worn else "")
            clothed = True
        if clothed:
            kept = f"{who.name}'s face, hair and clothes"
        label = subject(f"{definition}.", f"{kept} are retained.")
        labels[member["character_id"]] = label
        doing = (member.get("doing") or "").strip().rstrip(".")
        spoken, talks = _spoken(doing)
        who_says = label
        if talks:
            speakers += 1
            who_says = f"{label} (S{speakers})"
        where_words = place_words(member.get("box"))
        beat = f"{where_words[:1].upper()}{where_words[1:]}, " if where_words else ""
        beat += f"{who_says}, {spoken}" if spoken else f"{who_says} is there"
        pose = _phrase(member.get("pose") or "")
        if pose:
            beat += f"; {pose}"
        beats.append(f"{beat}.")

    for entry in scene.props or []:
        prop = props.get(entry.get("set_id"))
        if prop is None:
            continue
        what = (prop.description or prop.name).rstrip(".")
        picture = cite(_pick(prop.picture_ids, _angle(entry.get("state"), view)))
        label = subject(
            f"is {what}" + (f" in {picture}" if picture else "") + ".",
            "its shape, colours and details are retained.",
        )
        holder = entry.get("held_by")
        state = (entry.get("state") or "").strip().rstrip(".")
        if holder in labels:
            beats.append(
                f"{labels[holder]} holds {label}{f', {state}' if state else ''}."
            )
        else:
            where_words = place_words(entry.get("box"))
            beat = f"{label} is {where_words}" if where_words else f"{label} is there"
            beats.append(f"{beat}{f', {state}' if state else ''}.")

    phrased = (_phrase(setting.get(key) or "") for key in ("weather", "time"))
    conditions = ", ".join(part for part in phrased if part)
    task = (
        "keyframe completion + reference generation"
        if still
        else "reference generation"
    )
    seen = [labels[m["character_id"]] for m in cast]
    shows = (
        ", ".join(seen[:-1]) + f" and {seen[-1]}"
        if len(seen) > 1
        else (seen[0] if seen else "the scene")
    )
    summary = f"[{task}] The target video shows {shows}" + (
        f" in {place}" if place else ""
    )
    summary += f", {conditions}." if conditions else "."
    if still:
        retention.append(
            f"{still} ([Shot 1] first frame): fully_preserved - the shot begins "
            "exactly from this frame."
        )

    light = _phrase(setting.get("light") or "")
    opening = "The target video is a realistic, naturally lit live-action video"
    opening += f": {light}." if light else "."
    shot = _CLIP_SHOTS.get(camera.get("shot") or "medium", _CLIP_SHOTS["medium"])
    body = f"[Shot 1] {f'The shot begins from {still}. ' if still else ''}{shot}"
    body += f" inside {place}." if place else "."
    happening = (setting.get("happening") or "").strip().rstrip(".")
    if happening:
        beats.append(f"Around them: {happening}.")
    beats.append("Everyone keeps their face, hair and clothes from start to end.")
    sound = (
        f"The natural ambience of {location.name}"
        + (f", {conditions}" if conditions else "")
        + "."
        if location is not None
        else "Quiet natural ambience."
    )
    sections = [
        "subject_definitions:\n" + "\n".join(definitions),
        f"summary:\n{summary}",
        "retention_analysis:\n" + "\n".join(retention),
        "detailed_description:\n" + opening + "\n" + body + " " + " ".join(beats),
        f"overall_soundscape:\n{sound}",
        "non_diegetic_music:\nN/A",
    ]
    return {
        "prompt": "\n\n".join(sections),
        "negative": NEGATIVE,
        "references": references,
        "loras": loras,
        "composition": [],
    }


# The first sentence of a grounded still names the shot as PROMPTING.md
# advises: "A photograph of…", "A wide shot of…", "A close-up photograph of…".
_GROUNDED_SHOTS = {
    "wide": "A wide shot photograph",
    "medium": "A photograph",
    "close": "A close-up photograph",
}


def _grounded_shot(
    scene: Scene,
    *,
    location: Item | None,
    people: dict[int, Person],
    outfits: dict[int, Item],
    props: dict[int, Item],
    max_references: int,
    picture_tag: str,
) -> dict:
    """A still in Krea 2 BBOX's grounding form (its PROMPTING.md): one
    sentence for the whole picture, ``@`` the photo treatment, ``~`` the place,
    then one line per boxed person (``pe:<n>[x0,y0,x1,y1] ...``) and per boxed
    thing (``o[...] ...``), people first. What has no box joins the first
    sentence; a held prop is said in its holder's line. Pictures are cited as
    in the laid-out form, the place's first.

    Short on purpose: the model reads 512 tokens and cuts the end, where the
    box lines are.
    """
    tag = picture_tag if picture_tag in PICTURE_TAGS else PICTURE_TAGS[0]
    camera = scene.camera or {}
    view = max(0, int(camera.get("view") or 0))
    setting = scene.setting or {}
    references: list[int] = []
    loras: list[str] = []

    def cite(picture_id: int | None) -> str:
        if picture_id is None:
            return ""
        if picture_id in references:
            return f" ({tag.format(n=references.index(picture_id) + 1)})"
        if len(references) >= max_references:
            return ""
        references.append(picture_id)
        return f" ({tag.format(n=len(references))})"

    summary = [_GROUNDED_SHOTS.get(camera.get("shot"), _GROUNDED_SHOTS["medium"])]
    place = ""
    if location is not None:
        where = location.description or location.name
        cited = cite(_pick(location.picture_ids, view))
        summary[0] += f" in {location.name}"
        kept = {
            "near": "from about where it was taken",
            "loose": "from anywhere in it",
        }.get(camera.get("hold"), "kept as it is")
        place = f"The place in {tag.format(n=1)}, {kept}: {where}" if cited else where
    summary[0] += "."
    phrased = (_phrase(setting.get(key) or "") for key in ("weather", "time"))
    conditions = [part for part in phrased if part]
    if conditions:
        said = ", ".join(conditions)
        place = f"{place}{'. ' if place else ''}{said[:1].upper()}{said[1:]}"
    happening = (setting.get("happening") or "").strip().rstrip(".")
    if happening:
        summary.append(f"{happening[:1].upper()}{happening[1:]}.")
    light = (setting.get("light") or "").strip() or "natural light"

    cast = [m for m in (scene.cast or []) if m.get("character_id") in people]
    names = {m["character_id"]: people[m["character_id"]].name for m in cast}
    held: dict[int, list[str]] = {}
    # People are numbered (and their pictures cited) in cast order, then props.
    person_lines: list[tuple[int, dict, list[str]]] = []
    for n, member in enumerate(cast, 1):
        who = people[member["character_id"]]
        brings = member.get("brings") or "refs"
        parts = [who.name]
        if brings == "refs":
            for ref in who.reference_ids[:1]:
                parts[0] += cite(ref)
        elif brings == "lora":
            loras.extend(sha for sha in who.loras if sha not in loras)
        if who.description:
            parts.append(who.description)
        outfit = outfits.get(member.get("outfit_set_id"))
        if outfit is not None:
            wear = outfit.description or outfit.name
            pick = _pick(outfit.picture_ids, _angle(member.get("pose"), view))
            parts.append(f"wearing {wear}{cite(pick)}")
        if (member.get("doing") or "").strip():
            parts.append(member["doing"].strip())
        if (member.get("pose") or "").strip():
            parts.append(member["pose"].strip())
        person_lines.append((n, member, parts))
    for entry in scene.props or []:
        prop = props.get(entry.get("set_id"))
        holder = entry.get("held_by")
        if prop is None or holder not in names:
            continue
        what = prop.description or prop.name
        pick = _pick(prop.picture_ids, _angle(entry.get("state"), view))
        state = (entry.get("state") or "").strip()
        held.setdefault(holder, []).append(
            f"holding {what}{cite(pick)}" + (f", {state}" if state else "")
        )

    lines_people: list[str] = []
    for n, member, parts in person_lines:
        parts += held.get(member["character_id"], [])
        text = ", ".join(p.rstrip(".") for p in parts)
        box = grid_box(member.get("box"))
        if box:
            lines_people.append(f"pe:{n}{box} {text}.")
        else:
            summary.append(f"{text[:1].upper()}{text[1:]}.")
    lines_things: list[str] = []
    for entry in scene.props or []:
        prop = props.get(entry.get("set_id"))
        if prop is None or entry.get("held_by") in names:
            continue
        what = prop.description or prop.name
        pick = _pick(prop.picture_ids, _angle(entry.get("state"), view))
        text = f"{what.rstrip('.')}{cite(pick)}"
        if (entry.get("state") or "").strip():
            text += f", {entry['state'].strip()}"
        box = grid_box(entry.get("box"))
        if box:
            lines_things.append(f"o{box} {text[:1].upper()}{text[1:]}.")
        else:
            summary.append(f"{text[:1].upper()}{text[1:]}.")

    lines = [" ".join(summary), f"@eye-level, {light}; Photograph"]
    if place:
        lines.append(f"~{place.rstrip('.')}.")
    lines += lines_people + lines_things
    return {
        "prompt": "\n".join(lines),
        "negative": NEGATIVE,
        "references": references,
        "loras": loras,
        "composition": [],
    }


def _compose_shot(
    scene: Scene,
    *,
    location: Item | None,
    people: dict[int, Person],
    outfits: dict[int, Item],
    props: dict[int, Item],
    kind: str = "still",
    from_picture_id: int | None = None,
    max_references: int = 8,
    picture_tag: str = PICTURE_TAGS[0],
    collage: bool = False,
) -> dict:
    """The prompt and the reference pictures for one shot of *scene*.

    Each reference is named in the prompt by its number, written as the
    workflow's model reads it (*picture_tag*, "picture {n}" or MiniMax's
    "<Picture {n}>"), so only as many as the workflow takes (*max_references*)
    are named; past that the words alone carry the item. A clip from a still
    has the still as its one reference: it already holds everyone where they
    stand.

    A still whose place is pictured and with anything in a box is laid out:
    the place is pinned to its picture (picture 1, kept as it is, from the
    same viewpoint), each box becomes placement words (``layout_words``),
    one line per item from left to right, with no numbers anywhere, and the
    prompt closes with one light for everyone. The boxes are drawn over that
    picture's frame, so the camera's shot size is not said. Otherwise a box
    is a few words of where (``place_words``).

    *collage* (a laid-out still only) has picture 1 be the place with the
    collage drawn over it, adds the collage's sentence after the opening
    paragraph, and returns in ``composition`` each boxed item with its box, in
    the order the prompt lists them: a person as a grey figure, a prop as its
    cited angle. Left out: held props, and props whose angle is not cited.
    """
    tag = picture_tag if picture_tag in PICTURE_TAGS else PICTURE_TAGS[0]
    camera = scene.camera or {}
    view = max(0, int(camera.get("view") or 0))
    setting = scene.setting or {}
    references: list[int] = []
    loras: list[str] = []

    def cite(picture_id: int | None) -> str:
        if picture_id is None or from_picture_id is not None:
            return ""
        if picture_id in references:
            return f" ({tag.format(n=references.index(picture_id) + 1)})"
        if len(references) >= max_references:
            return ""
        references.append(picture_id)
        return f" ({tag.format(n=len(references))})"

    if from_picture_id is not None:
        references.append(from_picture_id)
    cast = [m for m in (scene.cast or []) if m.get("character_id") in people]
    placed = [
        e
        for e in (*cast, *(scene.props or []))
        if not e.get("held_by") and _box_left(e.get("box")) is not None
    ]
    lines: list[str] = []
    opening = SHOTS.get(camera.get("shot") or "medium", SHOTS["medium"])
    if kind == "clip":
        opening = (
            f"Bring {tag.format(n=1)} to life as a short video clip"
            if from_picture_id is not None
            else f"A short video clip, {opening[0].lower()}{opening[1:]}"
        )
    # A still with its place pictured and things placed in boxes is laid out:
    # the place pinned to its picture, each box as placement words, the boxes
    # being drawn over that picture's frame.
    layout = False
    if location is not None:
        where = location.description or location.name
        cited = cite(_pick(location.picture_ids, view))
        layout = bool(kind == "still" and cited and placed)
        hold = camera.get("hold") if camera.get("hold") in HOLDS else "exact"
        if layout:
            held = {
                # With the collage drawn on it, the place is kept, not the figures.
                "exact": f", the place shown in {tag.format(n=1)}"
                + (
                    ""
                    if collage
                    else ": everything there stays exactly as in that picture"
                )
                + ", seen from the same camera viewpoint",
                "near": f", the place shown in {tag.format(n=1)}, {HOLDS['near']}",
                "loose": f"; {tag.format(n=1)} shows the place, and {HOLDS['loose']}",
            }[hold]
            lines.append(
                "A raw, untouched photograph with no graphics, text, labels, "
                "lines, axes or numbers. The finished frame is one single "
                f"continuous photograph of {where}{held}. Everyone and "
                "everything below is inside that one place and that one frame, "
                "never in separate panels."
            )
        elif not cited:
            lines.append(f"{opening} in {where}.")
        elif hold == "loose":
            lines.append(
                f"{opening} in {where}{cited[:-1]} shows the place); {HOLDS['loose']}."
            )
        else:
            lines.append(f"{opening} in {where}{cited}, {HOLDS[hold]}.")
    else:
        lines.append(f"{opening}.")
    phrased = (_phrase(setting.get(key) or "") for key in ("weather", "time"))
    conditions = [part for part in phrased if part]
    if conditions:
        said = ", ".join(conditions)
        lines.append(f"{said[:1].upper()}{said[1:]}.")
    if (setting.get("happening") or "").strip():
        lines.append(f"Around them: {setting['happening'].strip()}.")
    if (setting.get("light") or "").strip():
        lines.append(f"Light on the people: {setting['light'].strip()}.")

    if cast and layout:
        n = len(cast)
        count = _count_words(n)
        lines.append(
            "There is exactly one person in the picture, the one described "
            "below, and no one else."
            if n == 1
            else f"There are exactly {count} people in the picture, the {count} "
            "described below, and no one else."
        )
    elif cast:
        count = "One person" if len(cast) == 1 else f"{len(cast)} people"
        lines.append(
            f"{count}, each a different person, everyone fully in the picture."
        )

    # (box or None, line, picture drawn from or None) in cast then prop order,
    # which is the order the pictures are numbered in.
    # The third part is what the collage pastes in the entry's box: a thing's
    # picture, or FIGURE for a person (a grey figure of their size).
    entries: list[tuple[object, str, int | str | None]] = []
    names: dict[int, str] = {}
    for member in cast:
        who = people[member["character_id"]]
        names[member["character_id"]] = who.name
        brings = member.get("brings") or "refs"
        parts = [who.name]
        if who.description:
            parts.append(who.description)
        if brings == "refs":
            for ref in who.reference_ids[:1]:
                cited = cite(ref)
                if cited:
                    parts[-1] += cited.replace(" (", " (the person in ", 1)
        elif brings == "lora":
            loras.extend(sha for sha in who.loras if sha not in loras)
        outfit = outfits.get(member.get("outfit_set_id"))
        if outfit is not None:
            wear = outfit.description or outfit.name
            pick = _pick(outfit.picture_ids, _angle(member.get("pose"), view))
            wear_cited = cite(pick)
            parts.append(f"wearing {wear}{wear_cited}")
        if (member.get("doing") or "").strip():
            parts.append(member["doing"].strip())
        text = ", ".join(parts)
        pose = (
            f" Pose: {member['pose'].strip()}."
            if (member.get("pose") or "").strip()
            else ""
        )
        if layout:
            where_words = layout_words(member.get("box"))
            line = (
                f"{where_words[:1].upper()}{where_words[1:]}: " if where_words else ""
            )
            entries.append((member.get("box"), f"{line}{text}.{pose}", FIGURE))
        else:
            place = place_words(member.get("box"))
            if place:
                text = f"{place.capitalize()}, {text}"
            entries.append((None, f"{text}.{pose}", None))

    for entry in scene.props or []:
        prop = props.get(entry.get("set_id"))
        if prop is None:
            continue
        what = prop.description or prop.name
        pick = _pick(prop.picture_ids, _angle(entry.get("state"), view))
        prop_cited = cite(pick)
        text = f"{what}{prop_cited}"
        if (entry.get("state") or "").strip():
            text += f", {entry['state'].strip()}"
        holder = names.get(entry.get("held_by"))
        where_words = "" if holder else layout_words(entry.get("box"))
        if holder:
            line = f"{text[:1].upper()}{text[1:]}, held by {holder}."
        elif layout and where_words:
            line = f"{where_words[:1].upper()}{where_words[1:]}: {text}."
        else:
            place = place_words(entry.get("box"))
            line = f"{text[:1].upper()}{text[1:]}{f', {place}' if place else ''}."
        entries.append(
            (
                None if holder else entry.get("box"),
                line,
                pick if prop_cited and not holder else None,
            )
        )

    if layout:
        # Left to right, as the frame reads; what has no box comes after.
        entries.sort(key=lambda e: (_box_left(e[0]) is None, _box_left(e[0]) or 0.0))
    lines.extend(line for _box, line, _drawn in entries)

    composition_out: list[dict] = []
    if layout and collage:
        composition_out = [
            (
                {"figure": "person", "box": framed}
                if drawn == FIGURE
                else {"picture_id": drawn, "box": framed}
            )
            for box, _line, drawn in entries
            if drawn is not None and (framed := frame_box(box)) is not None
        ]
    figures = any("figure" in c for c in composition_out)
    if composition_out:
        # The collage is drawn over the place's picture, picture 1: drawn there
        # the model keeps to its boxes' sizes, as a picture of its own it did
        # not. The sentence goes straight after the opening that pins the place.
        place = tag.format(n=1)
        lines.insert(
            1,
            f"{place[:1].upper()}{place[1:]} is the place with the scene blocked in."
            + (
                " Each flat grey figure in it stands exactly where one of the "
                "people is, at exactly their size. In the photograph each person "
                "replaces their grey figure: the top of their head at the top of "
                "the figure, their feet at its bottom, no taller and no wider; no "
                "grey figure is left. The figure gives only their place and size, "
                "not their outline: within it they pose naturally in their own "
                "way, turning, leaning and gesturing as real people do."
                # Without it they stood front-on with their arms down, like
                # cardboard cut-outs; "about as tall" freed the pose but let
                # them grow 1.3-1.75x again, so the size stays exact.
                if figures
                else ""
            )
            + (
                f" A pasted rectangle in {place} marks where a thing is; the "
                "thing is there, without the rectangle."
                if any("picture_id" in c for c in composition_out)
                else ""
            )
            + (
                f" Everything else stays exactly as in {place}."
                if hold == "exact"
                else ""
            )
            + f" {'Everyone' if figures else 'Everything'} stands in the place's "
            "own light, lit as the place is, with soft shadows where they touch "
            "the ground, and with the same focus, grain and colour as the place: "
            "nothing looks cut out or pasted in.",
        )

    if layout:
        lines.append(
            (
                (
                    # Not their reference's size: a portrait's head would be
                    # drawn as big as it is there.
                    "Each person keeps the exact face, hair and skin tone of "
                    "their reference picture; how big they are comes from their "
                    f"grey figure in {tag.format(n=1)}, not from the reference "
                    "picture. "
                    "Everyone shares the one light of the place, with matching "
                    "shadows. "
                    if figures
                    else "Each person keeps the exact face, hair, skin tone and "
                    "proportions of their reference picture. Everyone shares the "
                    "one light of the place, with matching shadows, at a natural "
                    "scale against what is around them. "
                )
                if cast
                else ""
            )
            + "The frame shows only "
            + ("these people, " if cast else "")
            + "these things and the place."
        )
    if kind == "clip":
        lines.append(
            "Everyone keeps their face, hair and clothes from start to end; "
            "the place stays the same place."
        )
    return {
        "prompt": ("\n" if layout else " ").join(lines),
        "negative": NEGATIVE,
        "references": references,
        "loras": loras,
        "composition": composition_out,
    }


def shot_for(
    session: Session,
    scene: Scene,
    *,
    kind: str = "still",
    from_picture_id: int | None = None,
    max_references: int = 8,
    picture_tag: str = PICTURE_TAGS[0],
    composition: bool = False,
    grounded: bool = False,
) -> dict:
    """``compose_shot`` with the scene's location, cast, outfits and props read."""
    people: dict[int, Person] = {}
    outfits: dict[int, Item] = {}
    for member in scene.cast or []:
        cid = member.get("character_id")
        if cid is not None and cid not in people:
            found = person(session, cid)
            if found is not None:
                people[cid] = found
        oid = member.get("outfit_set_id")
        if oid is not None and oid not in outfits:
            found_outfit = item(session, oid)
            if found_outfit is not None:
                outfits[oid] = found_outfit
    props = {
        entry["set_id"]: found
        for entry in scene.props or []
        if entry.get("set_id") is not None
        and (found := item(session, entry["set_id"])) is not None
    }
    return compose_shot(
        scene,
        location=item(session, scene.location_set_id),
        people=people,
        outfits=outfits,
        props=props,
        kind=kind,
        from_picture_id=from_picture_id,
        max_references=max_references,
        picture_tag=picture_tag,
        composition=composition,
        grounded=grounded,
    )


# ── a person's sheet tile ───────────────────────────────────────────────────

HEADSHOT_SLOTS = 4
BODY_SLOTS = 2
_HEADSHOT_FRAMINGS = ("close-up", "portrait")
_BODY_FRAMINGS = ("upper body", "full body")


@dataclass
class TilePicture:
    """One of a person's pictures, as their sheet tile weighs it."""

    picture_id: int
    framing: str | None = None
    source_picture_id: int | None = None
    stack_id: int | None = None
    rating: int | None = None
    smart_score: float | None = None


def tile_framing(
    box: tuple[float, float, float, float] | None,
    width: int | None,
    height: int | None,
    orientation: int | None,
    image_format: str | None,
) -> str | None:
    """The framing the training-set picker reads off the person's face box."""
    if box is None:
        return None
    return framing_label(
        set(), face_room(box, width, height, orientation, image_format)
    )


def sheet_tile(
    pictures: list[TilePicture], thumbnail_id: int | None = None
) -> tuple[list[int], list[int]]:
    """A person's Studio card: up to four headshots and two body shots.

    The chosen thumbnail is the first headshot. A drawn character sheet's six
    panels (pictures cut from one source, passport photos first) fill the
    slots next, the newest sheet's. Then close-ups and portraits fill the
    headshots and upper and full body the body shots, best rated first, one
    picture per stack. A picture whose framing is unknown, or that its own
    kind has no room for, fills whatever slot is still empty, so the card has
    no hole while the person has pictures left.
    """

    def rank(p: TilePicture):
        smart = p.smart_score if p.smart_score is not None else float("-inf")
        return (p.picture_id != thumbnail_id, -(p.rating or 0), -smart, -p.picture_id)

    # Panels are found before stacks thin the list: a stacked panel is still
    # one of its sheet's six.
    cuts: dict[int, list[int]] = {}
    for p in pictures:
        if p.source_picture_id is not None:
            cuts.setdefault(p.source_picture_id, []).append(p.picture_id)
    sheets = [sorted(ids) for ids in cuts.values() if len(ids) == PANEL_COUNT]
    # The newest sheet: panels are imported as it is cut, so its ids are highest.
    panels = max(sheets, default=[], key=lambda ids: ids[0])

    ranked, stacks = [], set()
    for p in sorted(pictures, key=rank):
        if p.stack_id is not None:
            if p.stack_id in stacks:
                continue
            stacks.add(p.stack_id)
        ranked.append(p)

    heads = [p.picture_id for p in ranked[:1] if p.picture_id == thumbnail_id]
    heads += panels[:HEADSHOT_SLOTS]
    heads += [p.picture_id for p in ranked if p.framing in _HEADSHOT_FRAMINGS]
    bodies = panels[HEADSHOT_SLOTS:]
    bodies += [p.picture_id for p in ranked if p.framing in _BODY_FRAMINGS]
    heads = list(dict.fromkeys(heads))[:HEADSHOT_SLOTS]
    bodies = [pid for pid in dict.fromkeys(bodies) if pid not in heads][:BODY_SLOTS]
    taken = set(heads) | set(bodies)
    for p in ranked:
        if p.picture_id in taken:
            continue
        if len(heads) < HEADSHOT_SLOTS:
            heads.append(p.picture_id)
        elif len(bodies) < BODY_SLOTS:
            bodies.append(p.picture_id)
        else:
            break
    return heads, bodies


def sheet_tiles(
    session: Session, people: list[Character], *, stills_only: bool = False
) -> dict[int, tuple[list[int], list[int], int]]:
    """Each person's :func:`sheet_tile` and how many pictures they are in.

    One read of every face the people have: a picture's framing is measured
    on the person's largest face in it.
    """
    if not people:
        return {}
    rows = session.exec(
        select(
            Face.character_id,
            Face.bbox_,
            Picture.id,
            Picture.width,
            Picture.height,
            Picture.orientation,
            Picture.format,
            Picture.source_picture_id,
            Picture.stack_id,
            Picture.score,
            Picture.smart_score,
        )
        .join(Picture, Face.picture_id == Picture.id)
        .where(
            Face.character_id.in_([c.id for c in people]),
            Picture.deleted.is_(False),
            Picture.is_video.is_(False) if stills_only else True,
        )
    ).all()
    found: dict[int, dict[int, tuple[float, TilePicture]]] = {}
    for cid, bbox, pid, w, h, orientation, fmt, source, stack, score, smart in rows:
        box, area = None, -1.0
        try:
            x1, y1, x2, y2 = (
                (float(v) for v in json.loads(bbox)[:4]) if bbox else (0, 0, 0, 0)
            )
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Unreadable face box %r on picture %s (person %s); its framing "
                "is unknown on their Studio card: %s",
                bbox,
                pid,
                cid,
                exc,
            )
            x1 = y1 = x2 = y2 = 0
        if x2 > x1 and y2 > y1:
            box, area = (x1, y1, x2, y2), (x2 - x1) * (y2 - y1)
        mine = found.setdefault(cid, {})
        if pid in mine and mine[pid][0] >= area:
            continue
        mine[pid] = (
            area,
            TilePicture(
                picture_id=pid,
                framing=tile_framing(box, w, h, orientation, fmt),
                source_picture_id=source,
                stack_id=stack,
                rating=score,
                smart_score=smart,
            ),
        )
    tiles = {}
    for person in people:
        pictures = [p for _area, p in found.get(person.id, {}).values()]
        heads, bodies = sheet_tile(pictures, person.thumbnail_picture_id)
        tiles[person.id] = (heads, bodies, len(pictures))
    return tiles
