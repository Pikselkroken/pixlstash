"""The Studio (#2819): scene shots, the scene routes, takes and items."""

import gc
import io
import json
import math
import os
import re
import tempfile
import uuid
import zlib
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import select

from pixlstash.database import DBPriority
from pixlstash.db_models import Face, Picture, PictureSetMember
from pixlstash.db_models.studio import Scene
from pixlstash.routes import workflows as workflow_routes
from pixlstash.server import Server
from pixlstash.services import comfyui_service, location_angles, studio_takes
from pixlstash.services import studio as studio_service
from pixlstash.services.studio import (
    Item,
    Person,
    TilePicture,
    compose_shot,
    grid_box,
    layout_words,
    place_words,
    sheet_tile,
    sheet_tiles,
)
from pixlstash.studio_figures import extra as figure_extra
from pixlstash.studio_figures import shoot as figure_shoot
from pixlstash.studio_figures import swap as figure_swap
from tests.utils import (
    API_PREFIX,
    bearer_client,
    mint_read_token,
    upload_pictures_and_wait,
)

STREET = Item("Neon rain street", "a neon-lit street, wet asphalt", [10, 11, 12, 13])


def _scene(**fields) -> Scene:
    base = dict(
        id=1,
        name="Rain at the taxi rank",
        camera={"shot": "medium", "view": 0},
        setting={
            "weather": "heavy rain",
            "time": "night",
            "happening": "a taxi pulling up",
        },
        cast=[],
        props=[],
    )
    base.update(fields)
    return Scene(**base)


def _three_people():
    people = {
        1: Person("Mira", "a woman with short red hair", [100], ["lora-mira"]),
        2: Person("Juno", "a tall man with a beard", [200]),
        3: Person("Theo", "a young man with glasses", [300]),
    }
    outfits = {
        21: Item("Mustard raincoat", "a mustard-yellow raincoat", [41, 42, 43, 44]),
        22: Item("Cobalt raincoat", "a cobalt-blue raincoat", [51, 52, 53, 54]),
        23: Item("Teal suit", "a teal wool suit", [61, 62, 63, 64]),
    }
    cast = [
        {
            "character_id": 1,
            "outfit_set_id": 21,
            "doing": "hailing the taxi",
            "pose": "turned ¾ to the left",
            "brings": "refs",
            "box": [0.05, 0.2, 0.2, 0.7],
        },
        {
            "character_id": 2,
            "outfit_set_id": 22,
            "doing": "laughing",
            "pose": "",
            "brings": "lora",
            "box": [0.4, 0.2, 0.2, 0.7],
        },
        {
            "character_id": 3,
            "outfit_set_id": 23,
            "doing": "waiting",
            "pose": "",
            "brings": "text",
            "box": [0.75, 0.5, 0.1, 0.2],
        },
    ]
    return people, outfits, cast


def test_a_three_person_shot_names_everyone_in_their_outfit_with_the_prop_held():
    people, outfits, cast = _three_people()
    umbrella = {31: Item("Red umbrella", "a red stick umbrella", [71, 72, 73, 74])}
    scene = _scene(
        cast=cast,
        props=[{"set_id": 31, "state": "open", "held_by": 2, "box": None}],
    )
    shot = compose_shot(
        scene, location=STREET, people=people, outfits=outfits, props=umbrella
    )
    prompt = shot["prompt"]
    # The location's Wide view is picture 1; Mira's reference and her ¾ angle
    # follow; Juno brings his LoRA (none attached), Theo his words.
    assert shot["references"][:3] == [10, 100, 42]
    assert shot["references"] == [10, 100, 42, 51, 61, 71]
    assert "a neon-lit street, wet asphalt, the place shown in picture 1" in prompt
    assert "exactly three people" in prompt
    assert (
        "Medium-sized, from one tenth to a quarter of the way across, from a fifth "
        "to nine tenths of the way down: Mira, a woman "
        "with short red hair (the person in picture 2), wearing a mustard-yellow "
        "raincoat (picture 3), hailing the taxi. Pose: turned ¾ to the left." in prompt
    )
    assert (
        "Medium-sized, from two fifths to three fifths of the way across, from a "
        "fifth to nine tenths of the way down: Juno"
        in prompt
        and "wearing a cobalt-blue raincoat (picture 4)" in prompt
    )
    assert (
        "Fairly small, from three quarters to four fifths of the way across, from "
        "half to seven tenths of the way down: Theo" in prompt
    )
    assert "A red stick umbrella (picture 6), open, held by Juno." in prompt
    assert "Heavy rain, night." in prompt
    assert shot["loras"] == []


def test_a_word_that_holds_side_is_not_the_side_angle():
    people, outfits, cast = _three_people()
    basket = {32: Item("Basket", "a wicker basket", [81, 82, 83, 84])}
    mira = {**cast[0], "pose": "from_side"}
    juno = {**cast[1], "pose": "standing beside the taxi"}
    theo = {**cast[2], "pose": "turned sideways"}
    scene = _scene(
        cast=[mira, juno, theo],
        props=[{"set_id": 32, "state": "with bread and fruit inside", "box": None}],
    )
    shot = compose_shot(
        scene, location=STREET, people=people, outfits=outfits, props=basket
    )
    # Juno's and the basket's Front angles; Mira's and Theo's Side.
    assert shot["references"] == [10, 100, 43, 51, 63, 81]


def test_people_standing_side_by_side_are_seen_from_the_front():
    people, outfits, cast = _three_people()
    mira = {**cast[0], "pose": "standing side  by\nside with them"}
    juno = {**cast[1], "pose": "standing side by side with Theo"}
    theo = {**cast[2], "pose": "side-by-side with Juno"}
    scene = _scene(cast=[mira, juno, theo])
    shot = compose_shot(
        scene, location=STREET, people=people, outfits=outfits, props={}
    )
    # All three outfits' Front angles.
    assert shot["references"] == [10, 100, 41, 51, 61]


def test_three_quarter_written_with_a_space_is_the_three_quarter_angle():
    people, outfits, cast = _three_people()
    juno = {**cast[1], "pose": "three quarter view"}
    shot = compose_shot(
        _scene(cast=[juno]), location=STREET, people=people, outfits=outfits, props={}
    )
    # Juno's ¾ angle.
    assert shot["references"] == [10, 52]


def test_a_fill_level_or_a_sleeve_length_is_not_the_three_quarter_angle():
    people, outfits, cast = _three_people()
    props = {
        32: Item("Basket", "a wicker basket", [81, 82, 83, 84]),
        33: Item("Jug", "a glass jug", [91, 92, 93, 94]),
        34: Item("Glass", "a wine glass", [111, 112, 113, 114]),
        35: Item("Cup", "a tea cup", [121, 122, 123, 124]),
    }
    mira = {**cast[0], "pose": "in three quarter length sleeves"}
    juno = {**cast[1], "pose": "in a three-quarter-length coat"}
    theo = {**cast[2], "pose": "turned three quarters to the left"}
    states = ["three quarters full", "three quarter full of water"]
    states += ["three-quarters empty", "¾ full"]
    scene = _scene(
        cast=[mira, juno, theo],
        props=[
            {"set_id": set_id, "state": state, "box": None}
            for set_id, state in zip(props, states)
        ],
    )
    shot = compose_shot(
        scene,
        location=STREET,
        people=people,
        outfits=outfits,
        props=props,
        max_references=9,
    )
    # Theo's ¾ angle; every other outfit's and prop's Front.
    assert shot["references"] == [10, 100, 41, 51, 62, 81, 91, 111, 121]


def test_a_three_quarter_turn_in_a_full_body_shot_is_the_three_quarter_angle():
    people, outfits, cast = _three_people()
    mira = {**cast[0], "pose": "three-quarter full-body pose"}
    juno = {**cast[1], "pose": "3/4 full body view"}
    theo = {**cast[2], "pose": "three quarter full-length portrait"}
    scene = _scene(cast=[mira, juno, theo])
    shot = compose_shot(
        scene, location=STREET, people=people, outfits=outfits, props={}
    )
    # All three outfits' ¾ angles.
    assert shot["references"] == [10, 100, 42, 52, 62]


def test_a_sleeve_an_amount_or_a_longer_number_is_not_the_three_quarter_angle():
    people, outfits, cast = _three_people()
    props = {
        32: Item("Basket", "a wicker basket", [81, 82, 83, 84]),
        33: Item("Jug", "a glass jug", [91, 92, 93, 94]),
        34: Item("Glass", "a wine glass", [111, 112, 113, 114]),
        35: Item("Cup", "a tea cup", [121, 122, 123, 124]),
        36: Item("Book", "a paperback", [131, 132, 133, 134]),
    }
    mira = {**cast[0], "pose": "in three-quarter sleeves"}
    juno = {**cast[1], "pose": "in a 3/4 sleeve top"}
    theo = {**cast[2], "pose": "wearing number 13/4"}
    states = ["three quarters eaten", "three-quarters filled"]
    states += ["three quarters drunk", "three quarters of the way full"]
    states += ["open at page 3/45"]
    scene = _scene(
        cast=[mira, juno, theo],
        props=[
            {"set_id": set_id, "state": state, "box": None}
            for set_id, state in zip(props, states)
        ],
    )
    shot = compose_shot(
        scene,
        location=STREET,
        people=people,
        outfits=outfits,
        props=props,
        max_references=10,
    )
    # Every outfit's and prop's Front angle.
    assert shot["references"] == [10, 100, 41, 51, 61, 81, 91, 111, 121, 131]


def test_a_dash_or_a_spaced_slash_is_read_as_a_hyphen_or_a_slash():
    people, outfits, cast = _three_people()
    basket = {32: Item("Basket", "a wicker basket", [81, 82, 83, 84])}
    mira = {**cast[0], "pose": "standing side\u2014by\u2014side with Juno"}
    juno = {**cast[1], "pose": "three\u2013quarter view"}
    theo = {**cast[2], "pose": "3 / 4 view"}
    scene = _scene(
        cast=[mira, juno, theo],
        props=[{"set_id": 32, "state": "turned threequarter", "box": None}],
    )
    shot = compose_shot(
        scene, location=STREET, people=people, outfits=outfits, props=basket
    )
    # Mira's Front angle; Juno's, Theo's and the basket's ¾.
    assert shot["references"] == [10, 100, 41, 52, 62, 82]


def test_a_non_breaking_hyphen_parts_words_as_a_hyphen_does():
    people, outfits, cast = _three_people()
    juno = {**cast[1], "pose": "three\u2011quarter view"}
    shot = compose_shot(
        _scene(cast=[juno]), location=STREET, people=people, outfits=outfits, props={}
    )
    # Juno's ¾ angle.
    assert shot["references"] == [10, 52]


def test_a_minimax_shot_names_each_picture_as_its_conditioning_reads_it():
    people, outfits, cast = _three_people()
    shot = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        picture_tag="<Picture {n}>",
    )
    prompt = shot["prompt"]
    assert "the place shown in <Picture 1>" in prompt
    assert "short red hair (the person in <Picture 2>)" in prompt
    assert "wearing a mustard-yellow raincoat (<Picture 3>)" in prompt
    assert "(picture " not in prompt
    clip = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        kind="clip",
        from_picture_id=900,
        picture_tag="<Picture {n}>",
    )
    # A MiniMax clip is in the video model's reference format (see
    # test_a_minimax_clip_from_a_still_begins_from_it_and_keeps_the_faces).
    assert clip["prompt"].startswith("subject_definitions:")
    assert "[Shot 1] The shot begins from <Picture 1>." in clip["prompt"]


def test_a_lora_cast_member_brings_their_lora_and_not_their_reference():
    people, outfits, cast = _three_people()
    cast[0]["brings"] = "lora"
    shot = compose_shot(
        _scene(cast=cast[:1]), location=STREET, people=people, outfits=outfits, props={}
    )
    assert shot["loras"] == ["lora-mira"]
    assert 100 not in shot["references"]


def test_the_reverse_view_takes_the_location_s_reverse_and_the_outfits_backs():
    people, outfits, cast = _three_people()
    scene = _scene(cast=cast, camera={"shot": "wide", "view": 1})
    shot = compose_shot(
        scene, location=STREET, people=people, outfits=outfits, props={}
    )
    assert shot["references"][0] == 11
    assert {44, 54, 64} <= set(shot["references"])
    # The boxes are drawn over the Reverse picture's frame: it is the shot.
    assert "the place shown in picture 1" in shot["prompt"]
    unboxed = [{k: v for k, v in m.items() if k != "box"} for m in cast]
    plain = compose_shot(
        _scene(cast=unboxed, camera={"shot": "wide", "view": 1}),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
    )
    assert "(picture 1), seen from the same camera viewpoint" in plain["prompt"]
    assert plain["prompt"].startswith("A wide shot")


def test_a_reverse_view_the_location_has_no_picture_for_takes_the_fronts():
    people, outfits, cast = _three_people()
    umbrella = {31: Item("Red umbrella", "a red stick umbrella", [71, 72, 73, 74])}
    # Juno: no pose, a LoRA rather than a reference, boxed; the umbrella unheld.
    scene = _scene(
        cast=cast[1:2],
        props=[{"set_id": 31, "state": "open", "box": [0.6, 0.2, 0.2, 0.5]}],
        camera={"shot": "wide", "view": 1},
    )
    one_view = Item(STREET.name, STREET.description, [10])
    forms = ({}, {"grounded": True}, {"kind": "clip", "picture_tag": "<Picture {n}>"})
    for location, place in ((one_view, [10]), (None, [])):
        for form in forms:
            shot = compose_shot(
                scene,
                location=location,
                people=people,
                outfits=outfits,
                props=umbrella,
                **form,
            )
            assert shot["references"] == [*place, 51, 71], (location, form)


@pytest.mark.parametrize(
    ("hold", "plain_words", "laid_out_words", "grounded_words"),
    [
        (
            "exact",
            "(picture 1), seen from the same camera viewpoint: everything stays",
            "picture 1: everything there stays exactly as in that picture",
            "~The place in picture 1, kept as it is:",
        ),
        (
            "near",
            "(picture 1), seen from about where that picture was taken; the camera may step",
            "picture 1, seen from about where that picture was taken",
            "~The place in picture 1, from about where it was taken:",
        ),
        (
            "loose",
            "(picture 1 shows the place); the camera may stand anywhere in it.",
            "; picture 1 shows the place, and the camera may stand anywhere in it",
            "~The place in picture 1, from anywhere in it:",
        ),
    ],
)
def test_the_camera_s_hold_says_how_far_it_may_move_from_the_picture(
    hold, plain_words, laid_out_words, grounded_words
):
    people, outfits, cast = _three_people()
    camera = {"shot": "medium", "view": 4, "hold": hold}
    unboxed = [{k: v for k, v in m.items() if k != "box"} for m in cast]
    many_views = Item(STREET.name, STREET.description, [10, 11, 12, 13, 14, 15])

    def prompt(scene_cast, **kw):
        return compose_shot(
            _scene(cast=scene_cast, camera=camera),
            location=many_views,
            people=people,
            outfits=outfits,
            props={},
            **kw,
        )

    plain = prompt(unboxed)
    assert plain_words in plain["prompt"]
    # Any of the location's pictures can be the view, not only the first four.
    assert plain["references"][0] == 14
    marks = {
        "exact": "same camera viewpoint",
        "near": "step and turn",
        "loose": "anywhere",
    }
    assert [h for h, w in marks.items() if w in plain["prompt"]] == [hold]
    assert laid_out_words in prompt(cast)["prompt"]
    grounded = prompt(cast, grounded=True)["prompt"].split("\n")
    assert grounded[2].startswith(grounded_words)


def test_only_as_many_references_as_the_workflow_takes_are_named():
    people, outfits, cast = _three_people()
    shot = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        max_references=2,
    )
    assert shot["references"] == [10, 100]
    assert "(picture 3)" not in shot["prompt"]
    # The words still carry what has no picture.
    assert "a teal wool suit" in shot["prompt"]


def test_a_clip_from_a_still_has_the_still_as_its_one_reference():
    people, outfits, cast = _three_people()
    shot = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        kind="clip",
        from_picture_id=999,
    )
    assert shot["references"] == [999]
    assert shot["prompt"].startswith("Bring picture 1 to life as a short video clip")
    assert "(picture 2)" not in shot["prompt"]
    assert "from start to end" in shot["prompt"]


def test_a_clip_from_the_scene_is_a_clip_with_every_reference():
    people, outfits, cast = _three_people()
    shot = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        kind="clip",
    )
    assert shot["prompt"].startswith("A short video clip, a medium shot")
    assert shot["references"][0] == 10


def test_a_minimax_clip_is_written_in_its_reference_format():
    """MiniMax H3's video model was trained on its full-reference format: each
    person, the place and each thing a <Subject N> defined by its <Picture N>,
    a task-typed summary, everything fully preserved, one shot with quoted
    lines as speaker-tagged dialogue, and the two sound sections."""
    people, outfits, cast = _three_people()
    cast[0]["doing"] = 'hailing the taxi, shouting "Over here"'
    things = {31: Item("Umbrella", "a red umbrella", [81])}
    shot = compose_shot(
        _scene(cast=cast, props=[{"set_id": 31, "state": "", "held_by": 1}]),
        location=STREET,
        people=people,
        outfits=outfits,
        props=things,
        kind="clip",
        picture_tag="<Picture {n}>",
    )
    prompt = shot["prompt"]
    sections = [part.split(":\n", 1)[0] for part in prompt.split("\n\n")]
    assert sections == [
        "subject_definitions",
        "summary",
        "retention_analysis",
        "detailed_description",
        "overall_soundscape",
        "non_diegetic_music",
    ]
    assert "<Subject 1> is Neon rain street, the place in <Picture 1>:" in prompt
    assert (
        "<Subject 2> is Mira, a woman with short red hair, the person in "
        "<Picture 2>, wearing a mustard-yellow raincoat from <Picture 3>." in prompt
    )
    assert "[reference generation] The target video shows <Subject 2>," in prompt
    assert "<Subject 2> (appears in [Shot 1]): fully_preserved" in prompt
    assert (
        "<Subject 2> (S1), hailing the taxi, shouting <d>[English] Over here.</d>"
        in prompt
    )
    assert "<Subject 2> holds <Subject 5>." in prompt
    assert "picture 2" not in prompt and "(<Picture" not in prompt
    assert shot["references"] == [10, 100, 42, 51, 61, 81]
    # Mira brings her pictures, not her LoRA.
    assert shot["loras"] == []


def test_a_minimax_clip_from_a_still_begins_from_it_and_keeps_the_faces():
    """From a still: the still is <Picture 1> and the shot's first frame, and the
    people's pictures still follow it so their faces hold as they move."""
    people, outfits, cast = _three_people()
    shot = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        kind="clip",
        from_picture_id=999,
        picture_tag="<Picture {n}>",
    )
    prompt = shot["prompt"]
    assert shot["references"][:2] == [999, 100]
    assert "the place seen in <Picture 1>" in prompt
    assert "[keyframe completion + reference generation]" in prompt
    assert "<Picture 1> ([Shot 1] first frame): fully_preserved" in prompt
    assert "[Shot 1] The shot begins from <Picture 1>." in prompt


def test_a_clip_through_another_video_model_keeps_the_short_form():
    people, outfits, cast = _three_people()
    shot = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        kind="clip",
    )
    assert "subject_definitions" not in shot["prompt"]


def test_a_laid_out_shot_reads_left_to_right_and_numbers_in_cast_order():
    """The lines follow the frame; the pictures keep the cast's order."""
    people, outfits, cast = _three_people()
    cast = [cast[2], cast[0], cast[1]]  # Theo (right), Mira (left), Juno (centre)
    shot = compose_shot(
        _scene(cast=cast), location=STREET, people=people, outfits=outfits, props={}
    )
    prompt = shot["prompt"]
    assert prompt.index("Mira") < prompt.index("Juno") < prompt.index("Theo")
    # Theo is first in the cast: his suit is picture 2, then Mira's face.
    assert shot["references"][:3] == [10, 61, 100]
    assert "teal wool suit (picture 2)" in prompt


def test_a_laid_out_shot_says_no_number_but_its_picture_tags():
    """MiniMax draws numbers it is given; only the picture tags carry any."""
    people, outfits, cast = _three_people()
    duck = {31: Item("Duck", "a yellow rubber duck", [71])}
    shot = compose_shot(
        _scene(
            cast=cast, props=[{"set_id": 31, "state": "", "box": [0.8, 0.3, 0.1, 0.1]}]
        ),
        location=STREET,
        people=people,
        outfits=outfits,
        props=duck,
        picture_tag="<Picture {n}>",
    )
    words = re.sub(r"<Picture \d+>", "", shot["prompt"])
    assert not re.search(r"\d", words), words
    assert "Small, from four fifths to nine tenths of the way across" in shot["prompt"]


def _laid_out(**fields):
    people, outfits, cast = _three_people()
    return compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        **fields,
    )


def _figure(box):
    return {"figure": "person", "box": box}


def test_a_collage_is_picture_1_and_lists_the_boxes():
    """Each boxed person is a grey figure of their box in the collage, never their
    reference photo: a portrait cut to the box put a head where the whole person
    should be, and the model drew them that much larger. The collage is drawn
    over the place, so it is picture 1: as a picture of its own, the people came
    out 1.4-1.8x their figures. Its sentence follows the opening that pins the
    place, and says each person replaces their figure at its size."""
    shot = _laid_out(composition=True)
    # Mira's pose ("turned ¾") picks the outfit's second angle, 42.
    assert shot["references"] == [10, 100, 42, 51, 61]
    assert shot["composition"] == [
        _figure([0.05, 0.2, 0.2, 0.7]),
        _figure([0.4, 0.2, 0.2, 0.7]),
        _figure([0.75, 0.5, 0.1, 0.2]),
    ]
    opening, collage = shot["prompt"].split("\n")[:2]
    # The grey figures are not kept: the place is kept around them.
    assert "everything there stays exactly" not in opening
    assert collage.startswith("Picture 1 is the place with the scene blocked in.")
    assert "each person replaces their grey figure" in collage
    # Free to pose inside it, so they are not stiff cut-outs.
    assert "not their outline: within it they pose naturally" in collage
    assert "pasted rectangle" not in collage
    assert "Everything else stays exactly as in picture 1." in collage
    assert collage.endswith("nothing looks cut out or pasted in.")
    # Their size is not their reference picture's.
    assert (
        "how big they are comes from their grey figure in picture 1" in shot["prompt"]
    )
    assert "proportions of their reference picture" not in shot["prompt"]


def test_a_collage_box_past_the_frame_is_cut_to_it():
    """A box saved hanging past the edge goes to the collage cut to the frame,
    which the run takes; one wholly outside goes to none."""
    people, outfits, cast = _three_people()
    cast[0]["box"] = [0.9, -0.1, 0.3, 0.5]
    cast[1]["box"] = [1.2, 0.2, 0.2, 0.7]
    shot = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        composition=True,
    )
    boxes = [c["box"] for c in shot["composition"]]
    assert [0.9, 0.0, 0.1, 0.4] in boxes
    # The one wholly outside is in no collage.
    assert len(boxes) == 2


def test_a_box_is_written_on_the_grounding_grid_x_first():
    assert grid_box([0.5, 0.38, 0.12, 0.42]) == "[500,380,620,800]"
    # Clamped to the frame; no box, or an empty one, is no grid box.
    assert grid_box([0.9, -0.1, 0.3, 0.5]) == "[900,0,1000,400]"
    assert grid_box(None) == grid_box([0.2, 0.2, 0, 0.1]) == ""


def test_a_grounded_still_is_one_box_line_per_thing_people_first():
    """For a model trained on box lines: a sentence, the photo line, the place
    pinned to picture 1, then pe:<n>[box] per person in cast order and o[box]
    per unheld prop; a held prop goes in its holder's line, and nothing is a
    collage."""
    people, outfits, cast = _three_people()
    things = {
        31: Item("Duck", "a yellow rubber duck", [71]),
        32: Item("Umbrella", "a red umbrella", [81]),
    }
    scene = _scene(
        cast=cast,
        props=[
            {"set_id": 31, "state": "on the bench", "box": [0.8, 0.3, 0.1, 0.1]},
            {"set_id": 32, "state": "", "held_by": 1},
        ],
    )
    shot = compose_shot(
        scene,
        location=STREET,
        people=people,
        outfits=outfits,
        props=things,
        grounded=True,
        composition=True,
    )
    lines = shot["prompt"].split("\n")
    assert lines[0].startswith("A photograph in Neon rain street.")
    assert lines[1] == "@eye-level, natural light; Photograph"
    assert lines[2].startswith("~The place in picture 1, kept as it is: a neon-lit")
    assert lines[3].startswith("pe:1[50,200,250,900] Mira (picture 2), a woman")
    assert lines[3].endswith("holding a red umbrella (picture 6).")
    assert lines[4].startswith("pe:2[400,200,600,900] Juno,")
    assert (
        lines[6] == "o[800,300,900,400] A yellow rubber duck (picture 7), on the bench."
    )
    assert shot["references"] == [10, 100, 42, 51, 61, 81, 71]
    assert shot["composition"] == []


def test_a_grounded_request_with_nothing_boxed_is_the_ordinary_shot():
    people, outfits, cast = _three_people()
    for member in cast:
        member["box"] = None
    scene = _scene(cast=cast)
    args = dict(location=STREET, people=people, outfits=outfits, props={})
    assert compose_shot(scene, grounded=True, **args) == compose_shot(scene, **args)


def test_a_weather_and_time_keep_the_capitals_they_were_written_with():
    people, outfits, cast = _three_people()
    scene = _scene(
        cast=cast, setting={"weather": "drizzle over Paris", "time": "LED-lit evening"}
    )
    args = dict(location=STREET, people=people, outfits=outfits, props={})
    still = compose_shot(scene, **args)["prompt"]
    grounded = compose_shot(scene, grounded=True, **args)["prompt"]
    assert "pe:1[" in grounded
    for prompt in (still, grounded):
        assert "Drizzle over Paris, LED-lit evening." in prompt
    clip = compose_shot(scene, kind="clip", picture_tag="<Picture {n}>", **args)
    assert "in <Subject 1>, drizzle over Paris, LED-lit evening." in clip["prompt"]
    assert "Neon rain street, drizzle over Paris, LED-lit evening." in clip["prompt"]


def test_a_time_after_the_weather_starts_lower_case():
    people, outfits, cast = _three_people()
    scene = _scene(cast=cast, setting={"weather": "Light rain", "time": "Late evening"})
    args = dict(location=STREET, people=people, outfits=outfits, props={})
    for prompt in (
        compose_shot(scene, **args)["prompt"],
        compose_shot(scene, grounded=True, **args)["prompt"],
    ):
        assert "Light rain, late evening." in prompt
    clip = compose_shot(scene, kind="clip", picture_tag="<Picture {n}>", **args)
    assert "in <Subject 1>, light rain, late evening." in clip["prompt"]
    assert "Neon rain street, light rain, late evening." in clip["prompt"]


def test_a_clip_keeps_an_acronym_that_opens_a_scene_s_text():
    people, outfits, cast = _three_people()
    cast[0]["pose"] = "TV-ready smile"
    cast[1]["pose"] = "N95 mask pulled down"
    scene = _scene(
        cast=cast, setting={"time": "LED-lit evening", "light": "LED strips overhead"}
    )
    prompt = compose_shot(
        scene,
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        kind="clip",
        picture_tag="<Picture {n}>",
    )["prompt"]
    assert "in <Subject 1>, LED-lit evening." in prompt
    assert "live-action video: LED strips overhead." in prompt
    assert "; TV-ready smile." in prompt
    assert "; N95 mask pulled down." in prompt
    assert "ambience of Neon rain street, LED-lit evening." in prompt


def test_a_collage_has_a_figure_for_a_person_without_a_reference():
    """Mira brings refs but has none: she is a figure all the same, so every
    boxed person is in the collage."""
    people, outfits, cast = _three_people()
    people[1] = Person("Mira", "a woman with short red hair", [])
    shot = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        composition=True,
    )
    assert shot["composition"][0] == _figure([0.05, 0.2, 0.2, 0.7])


def test_a_person_s_references_are_the_faces_the_app_picks(monkeypatch):
    """The references are the app's reference faces (the picked cluster, else
    the best-rated faces), one per picture in their order: not the picked
    cluster alone, which a person may never have had."""
    faces = [SimpleNamespace(picture_id=pid) for pid in (41, 33, 41, None, 42)]
    monkeypatch.setattr(
        studio_service,
        "select_reference_faces_for_character",
        lambda _session, character_id: faces if character_id == 6 else [],
    )
    found = SimpleNamespace(name="William", description="", thumbnail_picture_id=9)
    session = SimpleNamespace(
        get=lambda _model, _id: found,
        exec=lambda _query: SimpleNamespace(all=lambda: []),
    )
    # Every picture a still here; which are is test_only_stills_are_references.
    monkeypatch.setattr(studio_service, "_stills", lambda _session, ids: ids)
    assert studio_service.person(session, 6).reference_ids == [41, 33, 42]
    # No reference face at all: the thumbnail stands in.
    assert studio_service.person(session, 7).reference_ids == [9]


def test_a_collage_keeps_the_place_exactly_only_when_the_camera_holds_exactly():
    """With the camera free to move, nothing says the place stays exactly as
    picture 1 has it."""
    people, outfits, cast = _three_people()
    shot = compose_shot(
        _scene(cast=cast, camera={"shot": "medium", "view": 0, "hold": "near"}),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        composition=True,
    )
    assert "Picture 1 is the place with the scene blocked in." in shot["prompt"]
    assert "stays exactly" not in shot["prompt"]


def test_a_collage_takes_no_reference_room():
    """Three references: the collage is picture 1, so all three are named."""
    shot = _laid_out(composition=True, max_references=3)
    assert shot["references"] == [10, 100, 42]
    assert shot["composition"] == [
        _figure([0.05, 0.2, 0.2, 0.7]),
        _figure([0.4, 0.2, 0.2, 0.7]),
        _figure([0.75, 0.5, 0.1, 0.2]),
    ]
    assert "Picture 1 is the place with the scene blocked in." in shot["prompt"]


def test_a_collage_with_room_for_one_picture_is_the_figures_alone():
    """One picture: the place with the collage on it. A figure needs no picture
    of its own, so the people are still placed and sized."""
    shot = _laid_out(composition=True, max_references=1)
    assert shot["references"] == [10]
    assert [c.get("figure") for c in shot["composition"]] == ["person"] * 3
    assert "Picture 1 is the place with the scene blocked in." in shot["prompt"]


def test_a_collage_leaves_out_a_held_prop_and_keeps_an_unheld_boxed_one():
    people, outfits, cast = _three_people()
    duck = {31: Item("Duck", "a yellow rubber duck", [71])}
    held = _scene(
        cast=cast,
        props=[{"set_id": 31, "state": "", "held_by": 1, "box": [0.8, 0.3, 0.1, 0.1]}],
    )
    shot = compose_shot(
        held,
        location=STREET,
        people=people,
        outfits=outfits,
        props=duck,
        composition=True,
    )
    assert [c.get("picture_id") for c in shot["composition"]] == [None] * 3

    loose = _scene(
        cast=cast,
        props=[{"set_id": 31, "state": "", "box": [0.8, 0.3, 0.1, 0.1]}],
    )
    shot = compose_shot(
        loose,
        location=STREET,
        people=people,
        outfits=outfits,
        props=duck,
        composition=True,
    )
    assert [c.get("picture_id") for c in shot["composition"]] == [None] * 3 + [71]
    assert "A pasted rectangle in picture 1 marks where a thing is" in shot["prompt"]


def test_an_unboxed_shot_or_a_clip_is_unchanged_by_a_collage_request():
    people, outfits, cast = _three_people()
    unboxed = [{k: v for k, v in m.items() if k != "box"} for m in cast]
    plain = compose_shot(
        _scene(cast=unboxed), location=STREET, people=people, outfits=outfits, props={}
    )
    asked = compose_shot(
        _scene(cast=unboxed),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        composition=True,
    )
    assert asked == plain and asked["composition"] == []
    clip = _laid_out(kind="clip", composition=True)
    assert clip["composition"] == [] and "collage" not in clip["prompt"]


def test_an_unboxed_scene_or_a_clip_keeps_the_plain_wording():
    people, outfits, cast = _three_people()
    unboxed = [{k: v for k, v in m.items() if k != "box"} for m in cast]
    plain = compose_shot(
        _scene(cast=unboxed), location=STREET, people=people, outfits=outfits, props={}
    )
    assert plain["prompt"].startswith("A medium shot in a neon-lit street")
    assert "3 people, each a different person" in plain["prompt"]
    clip = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits=outfits,
        props={},
        kind="clip",
    )
    assert "the place shown in" not in clip["prompt"]
    assert "On the left in the foreground, Mira" in clip["prompt"]


@pytest.mark.parametrize(
    "box, words",
    [
        (
            [0.0, 0.6, 0.1, 0.15],
            "fairly small, from the left edge of the frame to one tenth of the way "
            "across, from three fifths to three quarters of the way down",
        ),
        (
            [0.3, 0.3, 0.4, 0.7],
            "large, from three tenths to seven tenths of the way across, from "
            "three tenths of the way down to the bottom of the frame",
        ),
        (
            [0.6, 0.0, 0.3, 0.1],
            "fairly small, from three fifths to nine tenths of the way across, "
            "from the top of the frame to one tenth of the way down",
        ),
        (
            [0.62, 0.55, 0.04, 0.08],
            "small, from three fifths to two thirds of the way across, at about "
            "three fifths of the way down",
        ),
        (None, ""),
        (["a", 0, 0, 0], ""),
    ],
)
def test_a_box_is_laid_out_in_words(box, words):
    assert layout_words(box) == words


@pytest.mark.parametrize(
    "box, words",
    [
        ([0.0, 0.0, 0.2, 0.5], "on the left"),
        ([0.4, 0.0, 0.2, 0.5], "in the centre"),
        ([0.8, 0.0, 0.2, 0.7], "on the right in the foreground"),
        ([0.4, 0.0, 0.2, 0.2], "in the centre in the background"),
        (None, ""),
    ],
)
def test_a_box_is_placed_in_words(box, words):
    assert place_words(box) == words


def test_a_laid_out_shot_of_many_people_says_their_count_in_words_only():
    """A cast past twelve is still said in words: MiniMax draws any digit."""
    people = {
        i: Person(f"Sam {'abcdefghijklm'[i - 1]}", "a person in a grey coat", [100 + i])
        for i in range(1, 14)
    }
    cast = [
        {"character_id": i, "box": [(i - 1) / 13, 0.3, 0.05, 0.4]} for i in range(1, 14)
    ]
    shot = compose_shot(
        _scene(cast=cast),
        location=STREET,
        people=people,
        outfits={},
        props={},
        picture_tag="<Picture {n}>",
    )
    assert "There are exactly thirteen people in the picture" in shot["prompt"]
    words = re.sub(r"<Picture \d+>", "", shot["prompt"])
    assert not re.search(r"\d", words), words


def test_a_box_past_the_frame_is_placed_at_its_edge_and_one_wholly_off_has_no_words():
    assert layout_words([-0.2, 0.5, 0.4, 0.1]) == layout_words([0.0, 0.5, 0.2, 0.1])
    assert layout_words([1.1, 0.5, 0.1, 0.1]) == ""


def test_a_boxed_cast_member_the_frame_cannot_show_is_not_a_grounded_shot():
    """The gate asks what _grounded_shot would box: a member not in *people*
    is not shown, so a scene whose only box is theirs is the ordinary shot."""
    people, outfits, cast = _three_people()
    ghost = {"character_id": 99, "box": [0.1, 0.1, 0.2, 0.2]}
    scene = _scene(cast=[ghost])
    args = dict(location=STREET, people=people, outfits=outfits, props={})
    assert compose_shot(scene, grounded=True, **args) == compose_shot(scene, **args)


def test_a_held_prop_keeps_its_state_in_its_holders_line():
    people, outfits, cast = _three_people()
    things = {32: Item("Umbrella", "a red umbrella", [81])}
    scene = _scene(
        cast=cast, props=[{"set_id": 32, "state": "half full", "held_by": 1}]
    )
    args = dict(
        location=STREET,
        people=people,
        outfits=outfits,
        props=things,
        picture_tag="<Picture {n}>",
    )
    clip = compose_shot(scene, kind="clip", **args)["prompt"]
    assert "<Subject 2> holds <Subject 5>, half full." in clip
    grounded = compose_shot(
        scene, grounded=True, **{k: v for k, v in args.items() if k != "picture_tag"}
    )
    assert (
        grounded["prompt"]
        .split("\n")[3]
        .endswith("holding a red umbrella (picture 6), half full.")
    )


# ── the routes ──────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def env():
    with tempfile.TemporaryDirectory() as temp_dir:
        os.makedirs(os.path.join(temp_dir, "images"), exist_ok=True)
        config = os.path.join(temp_dir, "server-config.json")
        with open(config, "w") as f:
            f.write(json.dumps({"port": 8000}))
        server = Server(config)
        try:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "example-password"}
            )
            assert resp.status_code == 200, resp.text
            yield SimpleNamespace(client=client, server=server, temp_dir=temp_dir)
        finally:
            server.close()
            gc.collect()


def _name(prefix: str) -> str:
    return f"{prefix} {uuid.uuid4().hex[:8]}"


def _set(client, **body) -> int:
    resp = client.post(
        f"{API_PREFIX}/picture_sets", json={"name": _name("Set"), **body}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["picture_set"]["id"]


def _person(client) -> int:
    resp = client.post(f"{API_PREFIX}/characters", json={"name": _name("Person")})
    assert resp.status_code == 200, resp.text
    return resp.json()["character"]["id"]


def _project(client) -> int:
    resp = client.post(f"{API_PREFIX}/projects", json={"name": _name("Project")})
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _item(client, kind, **set_body) -> int:
    set_id = _set(client, **set_body)
    resp = client.put(f"{API_PREFIX}/studio/items/{set_id}", json={"kind": kind})
    assert resp.status_code == 200, resp.text
    return set_id


def test_only_stills_are_references_and_views_count_them_first(env, monkeypatch):
    """A video in a set (More angles files its shots video there) and a
    deleted picture are no angle and no person's reference: a model takes
    pictures, and a video goes to it as one frame of itself. The overview
    lists the stills first, so a view number names the same picture."""

    def add(session, **fields):
        picture = Picture(file_path=f"{uuid.uuid4().hex}.png", **fields)
        session.add(picture)
        session.flush()
        return picture.id

    set_id = _set(env.client)

    def write(session):
        ids = {
            "still": add(session),
            "video": add(session, is_video=True),
            "deleted": add(session, deleted=True),
            "later": add(session),
        }
        for pid in ids.values():
            session.add(PictureSetMember(set_id=set_id, picture_id=pid))
        session.commit()
        return ids

    ids = env.server.vault.db.run_task(write, priority=DBPriority.IMMEDIATE)
    stills = [ids["still"], ids["later"]]
    assert (
        env.server.vault.db.run_task(lambda s: studio_service.angles(s, set_id))
        == stills
    )

    faces = [
        SimpleNamespace(picture_id=ids["video"]),
        SimpleNamespace(picture_id=ids["later"]),
    ]
    monkeypatch.setattr(
        studio_service, "select_reference_faces_for_character", lambda _s, _c: faces
    )
    person = _person(env.client)
    refs = env.server.vault.db.run_task(lambda s: studio_service.person(s, person))
    assert refs.reference_ids == [ids["later"]]

    resp = env.client.put(
        f"{API_PREFIX}/studio/items/{set_id}", json={"kind": "location"}
    )
    assert resp.status_code == 200, resp.text
    listed = env.client.get(f"{API_PREFIX}/studio/overview").json()
    [location] = [loc for loc in listed["locations"] if loc["id"] == set_id]
    assert location["picture_ids"] == [*stills, ids["video"]]
    assert location["video_ids"] == [ids["video"]]
    filtered = env.client.get(
        f"{API_PREFIX}/studio/overview", params={"stills_only": True}
    ).json()
    [location] = [loc for loc in filtered["locations"] if loc["id"] == set_id]
    assert location["picture_ids"] == stills


def test_a_scene_is_made_cast_and_listed_in_its_project(env, monkeypatch):
    client = env.client
    project = _project(client)
    other = _project(client)
    location = _item(client, "location", project_ids=[project])
    person = _person(client)
    outfit = _item(client, "outfit", parent_character_id=person)
    prop = _item(client, "prop", project_ids=[project])
    resp = client.post(
        f"{API_PREFIX}/studio/scenes",
        json={"name": "Taxi rank", "project_id": project, "location_set_id": location},
    )
    assert resp.status_code == 201, resp.text
    scene = resp.json()
    resp = client.patch(
        f"{API_PREFIX}/studio/scenes/{scene['id']}",
        json={
            "cast": [
                {
                    "character_id": person,
                    "outfit_set_id": outfit,
                    "doing": "waving",
                    "box": [0.1, 0.1, 0.3, 0.8],
                }
            ],
            "props": [{"set_id": prop, "state": "open", "held_by": person}],
            "setting": {"weather": "rain"},
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["props"][0]["held_by"] == person

    listed = client.get(
        f"{API_PREFIX}/studio/overview", params={"project_id": project}
    ).json()
    assert scene["id"] in [s["id"] for s in listed["scenes"]]
    assert location in [s["id"] for s in listed["locations"]]
    assert prop in [s["id"] for s in listed["props"]]
    elsewhere = client.get(
        f"{API_PREFIX}/studio/overview", params={"project_id": other}
    ).json()
    assert scene["id"] not in [s["id"] for s in elsewhere["scenes"]]
    assert location not in [s["id"] for s in elsewhere["locations"]]
    everywhere = client.get(f"{API_PREFIX}/studio/overview").json()
    outfits = {o["id"]: o for o in everywhere["outfits"]}
    assert outfits[outfit]["character_id"] == person
    cast = {c["id"]: c for c in everywhere["cast"]}
    assert outfit in cast[person]["outfit_ids"]
    assert cast[person]["scene_count"] >= 1
    # Each card says every project it is in, for its Project menu.
    assert {s["id"]: s["project_ids"] for s in everywhere["scenes"]}[scene["id"]] == [
        project
    ]
    locations = {s["id"]: s for s in everywhere["locations"]}
    assert locations[location]["project_ids"] == [project]
    assert outfits[outfit]["project_ids"] == []
    client.patch(
        f"{API_PREFIX}/characters/{person}", json={"project_ids": [project, other]}
    )
    cast = {
        c["id"]: c for c in client.get(f"{API_PREFIX}/studio/overview").json()["cast"]
    }
    assert cast[person]["project_ids"] == sorted([project, other])

    shot = client.post(f"{API_PREFIX}/studio/scenes/{scene['id']}/shot", json={}).json()
    assert "waving" in shot["prompt"] and "held by" in shot["prompt"]
    # The pre-flight's tag reaches the prompt writer; only the two known ones
    # are read.
    asked = {}
    real_shot_for = studio_service.shot_for

    def shot_for(*args, **kwargs):
        asked.update(kwargs)
        return real_shot_for(*args, **kwargs)

    monkeypatch.setattr(studio_service, "shot_for", shot_for)
    client.post(
        f"{API_PREFIX}/studio/scenes/{scene['id']}/shot",
        json={"picture_tag": "<Picture {n}>", "max_references": 40},
    )
    assert asked["picture_tag"] == "<Picture {n}>"
    assert asked["max_references"] == 40
    assert asked["grounded"] is False
    client.post(
        f"{API_PREFIX}/studio/scenes/{scene['id']}/shot", json={"grounded": True}
    )
    assert asked["grounded"] is True
    assert (
        client.post(
            f"{API_PREFIX}/studio/scenes/{scene['id']}/shot",
            json={"picture_tag": "{n.__class__}"},
        ).status_code
        == 422
    )


def test_the_studio_reads_the_library_open_now_not_the_one_it_started_with(env):
    # A library switch puts a new vault on the server and closes the old
    # one's database; the Studio must follow it (VaultDatabase is closed).
    vault = env.server.vault
    real = vault.db
    used = []

    class OpenNow:
        def __getattr__(self, name):
            used.append(name)
            return getattr(real, name)

    # As the switch does: the vault's database and auth's, one object.
    vault.db = env.server.auth.vault_db = OpenNow()
    try:
        assert env.client.get(f"{API_PREFIX}/studio/overview").status_code == 200
    finally:
        vault.db = env.server.auth.vault_db = real
    assert "run_immediate_read_task" in used


def test_a_take_sent_to_the_scrapheap_leaves_the_scene(env):
    client = env.client
    path = os.path.join(env.temp_dir, "gone-take.png")
    Image.new("RGB", (80, 60), (10, 200, 40)).save(path)
    with open(path, "rb") as f:
        status = upload_pictures_and_wait(
            client, [("file", ("gone-take.png", f.read(), "image/png"))]
        )
    picture_id = status["results"][0]["picture_id"]
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Gone"}).json()
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    key = f"run-{uuid.uuid4().hex}"
    client.post(f"{url}/runs", json={"runs": [{"key": key}]})
    comfyui_service.record_run_outcome(key, "completed", picture_ids=[picture_id])
    assert [t["picture_id"] for t in client.get(url).json()["takes"]] == [picture_id]

    resp = client.request(
        "DELETE", f"{API_PREFIX}/pictures", json={"picture_ids": [picture_id]}
    )
    assert resp.status_code == 200, resp.text
    assert client.get(url).json()["takes"] == []
    card = {
        c["id"]: c for c in client.get(f"{API_PREFIX}/studio/overview").json()["scenes"]
    }[scene["id"]]
    assert card["take_count"] == 0 and card["cover_picture_id"] is None


def test_an_items_card_takes_the_shape_of_its_pictures(env):
    client = env.client
    path = os.path.join(env.temp_dir, "wide-view.png")
    Image.new("RGB", (160, 90), (40, 120, 200)).save(path)
    with open(path, "rb") as f:
        status = upload_pictures_and_wait(
            client, [("file", ("wide-view.png", f.read(), "image/png"))]
        )
    picture_id = status["results"][0]["picture_id"]
    location = _item(client, "location")
    empty = _item(client, "prop")
    resp = client.post(
        f"{API_PREFIX}/picture_sets/{location}/members",
        json={"picture_ids": [picture_id]},
    )
    assert resp.status_code == 200, resp.text
    overview = client.get(f"{API_PREFIX}/studio/overview").json()
    assert {i["id"]: i["aspect"] for i in overview["locations"]}[location] == 1.7778
    # Nothing to measure: no shape, and the card keeps its own.
    assert {i["id"]: i["aspect"] for i in overview["props"]}[empty] is None

    # Deleted, to the Scrapheap: it leaves the location with it.
    resp = client.request(
        "DELETE", f"{API_PREFIX}/pictures", json={"picture_ids": [picture_id]}
    )
    assert resp.status_code == 200, resp.text
    overview = client.get(f"{API_PREFIX}/studio/overview").json()
    shown = {i["id"]: i["picture_ids"] for i in overview["locations"]}[location]
    assert picture_id not in shown


def test_a_prop_is_held_only_by_someone_in_the_cast(env):
    client = env.client
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Alone"}).json()
    prop = _item(client, "prop")
    stranger = _person(client)
    resp = client.patch(
        f"{API_PREFIX}/studio/scenes/{scene['id']}",
        json={"props": [{"set_id": prop, "held_by": stranger}]},
    )
    assert resp.status_code == 422, resp.text


def test_leaving_the_cast_puts_down_what_was_held(env):
    client = env.client
    person = _person(client)
    prop = _item(client, "prop")
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Hand-off"}).json()
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    client.patch(
        url,
        json={
            "cast": [{"character_id": person}],
            "props": [{"set_id": prop, "held_by": person}],
        },
    )
    resp = client.patch(url, json={"cast": []})
    assert resp.status_code == 200, resp.text
    assert resp.json()["props"] == [
        {"set_id": prop, "state": "", "held_by": None, "box": None}
    ]


def test_a_scene_whose_person_was_deleted_can_still_be_renamed(env):
    client = env.client
    person = _person(client)
    prop = _item(client, "prop")
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Gone"}).json()
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    client.patch(
        url,
        json={
            "cast": [{"character_id": person}],
            "props": [{"set_id": prop, "held_by": person}],
        },
    )
    assert client.delete(f"{API_PREFIX}/characters/{person}").status_code == 200
    resp = client.patch(url, json={"name": "Renamed"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Renamed"
    # The shot leaves out who is gone rather than failing.
    shot = client.post(f"{url}/shot", json={}).json()
    assert "Person" not in shot["prompt"]


def test_a_name_of_spaces_alone_is_no_name(env):
    client = env.client
    assert (
        client.post(f"{API_PREFIX}/studio/scenes", json={"name": "   "}).status_code
        == 422
    )
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": " Kept "}).json()
    assert scene["name"] == "Kept"
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    assert client.patch(url, json={"name": "  "}).status_code == 422
    assert client.get(url).json()["name"] == "Kept"


def test_a_scene_camera_keeps_its_canvas_aspect_and_megapixels(env):
    client = env.client
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Canvas"}).json()
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    camera = {"shot": "wide", "view": 1, "aspect": "16:9", "megapixels": 8}
    resp = client.patch(url, json={"camera": camera})
    assert resp.status_code == 200, resp.text
    assert resp.json()["camera"] == camera
    assert client.get(url).json()["camera"] == camera

    resp = client.patch(url, json={"camera": {"aspect": None, "megapixels": None}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["camera"]["aspect"] is None
    assert resp.json()["camera"]["megapixels"] is None
    resp = client.patch(url, json={"camera": {"hold": "loose", "view": 7}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["camera"]["hold"] == "loose"
    assert resp.json()["camera"]["view"] == 7

    for refused in ({"aspect": "5:4"}, {"megapixels": 3}, {"hold": "far"}):
        resp = client.patch(url, json={"camera": refused})
        assert resp.status_code == 422, refused


def test_a_partial_camera_or_setting_patch_keeps_the_fields_it_leaves_out(env):
    client = env.client
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Partial"}).json()
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    resp = client.patch(
        url,
        json={
            "camera": {"shot": "close", "view": 2},
            "setting": {"weather": "rain", "time": "dusk"},
        },
    )
    assert resp.status_code == 200, resp.text
    resp = client.patch(
        url, json={"camera": {"aspect": "1:1"}, "setting": {"light": "lamps"}}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["camera"] == {"shot": "close", "view": 2, "aspect": "1:1"}
    assert resp.json()["setting"] == {
        "weather": "rain",
        "time": "dusk",
        "light": "lamps",
    }


def test_a_shot_with_composition_answers_a_collage_list_even_when_empty(env):
    """No location, so no layout and no collage: the key is there and empty."""
    client = env.client
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Bare"}).json()
    resp = client.post(
        f"{API_PREFIX}/studio/scenes/{scene['id']}/shot",
        json={"composition": True},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["composition"] == []


def test_a_scene_naming_a_missing_set_is_refused(env):
    resp = env.client.post(
        f"{API_PREFIX}/studio/scenes",
        json={"name": "Nowhere", "location_set_id": 987654},
    )
    assert resp.status_code == 404


def test_a_finished_run_becomes_takes_and_a_lost_one_is_said(env):
    client = env.client
    path = os.path.join(env.temp_dir, "take.png")
    Image.new("RGB", (96, 64), (200, 40, 40)).save(path)
    with open(path, "rb") as f:
        status = upload_pictures_and_wait(
            client, [("file", ("take.png", f.read(), "image/png"))]
        )
    assert status["status"] == "completed", status
    picture_id = status["results"][0]["picture_id"]
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Shot"}).json()
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    done, lost = f"run-{uuid.uuid4().hex}", f"run-{uuid.uuid4().hex}"
    resp = client.post(
        f"{url}/runs", json={"runs": [{"key": done}, {"key": lost, "kind": "clip"}]}
    )
    assert [r["key"] for r in resp.json()["runs"]] == [done, lost]
    comfyui_service.record_run_outcome(done, "running")
    still_running = client.get(url).json()
    assert [r["key"] for r in still_running["runs"]] == [done]
    assert [e["status"] for e in still_running["ended"]] == ["lost"]

    comfyui_service.record_run_outcome(done, "completed", picture_ids=[picture_id])
    filed = client.get(url).json()
    assert filed["runs"] == []
    assert [t["picture_id"] for t in filed["takes"]] == [picture_id]
    assert filed["takes"][0]["format"].lower() == "png"
    assert filed["ended"][0]["picture_count"] == 1
    # The scene's card takes its cover's shape.
    cards = client.get(f"{API_PREFIX}/studio/overview").json()["scenes"]
    assert {c["id"]: c["cover_aspect"] for c in cards}[scene["id"]] == 1.5

    # A picture already filed is not filed again, by another run or twice, and
    # one deleted since is no take.
    again = f"run-{uuid.uuid4().hex}"
    client.post(f"{url}/runs", json={"runs": [{"key": again}]})
    comfyui_service.record_run_outcome(
        again, "completed", picture_ids=[picture_id, picture_id, 9_999_999]
    )
    refiled = client.get(url).json()
    assert [t["picture_id"] for t in refiled["takes"]] == [picture_id]
    assert refiled["ended"][0]["picture_count"] == 0

    # Two runs ending in one read with the same picture file it once.
    other = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Twice"}).json()
    other_url = f"{API_PREFIX}/studio/scenes/{other['id']}"
    first, second = f"run-{uuid.uuid4().hex}", f"run-{uuid.uuid4().hex}"
    client.post(f"{other_url}/runs", json={"runs": [{"key": first}, {"key": second}]})
    for key in (first, second):
        comfyui_service.record_run_outcome(key, "completed", picture_ids=[picture_id])
    assert [t["picture_id"] for t in client.get(other_url).json()["takes"]] == [
        picture_id
    ]

    # A clip from that still must name one of the scene's takes.
    assert (
        client.post(
            f"{url}/shot", json={"kind": "clip", "from_picture_id": 424242}
        ).status_code
        == 404
    )
    clip = client.post(
        f"{url}/shot", json={"kind": "clip", "from_picture_id": picture_id}
    ).json()
    assert clip["references"] == [picture_id]

    taken_out = client.delete(f"{url}/takes/{picture_id}").json()
    assert taken_out["takes"] == []
    still_there = env.server.vault.db.run_immediate_read_task(
        lambda session: session.get(Picture, picture_id)
    )
    assert still_there is not None


def test_a_finished_picture_is_filed_beside_the_take_it_came_from(env):
    client = env.client
    source, finished, stranger, binned = _pictures(env, 4, "finished-take")
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Finish"}).json()
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    run = f"run-{uuid.uuid4().hex}"
    client.post(f"{url}/runs", json={"runs": [{"key": run}]})
    comfyui_service.record_run_outcome(run, "completed", picture_ids=[source])
    assert [t["picture_id"] for t in client.get(url).json()["takes"]] == [source]

    body = {"takes": [{"picture_id": finished, "from_picture_id": source}]}
    filed = client.post(f"{url}/takes", json=body)
    assert filed.status_code == 200, filed.text
    takes = {t["picture_id"]: t for t in filed.json()["takes"]}
    assert set(takes) == {source, finished}
    assert takes[finished]["from_picture_id"] == source
    assert takes[finished]["kind"] == "still"
    # Filed again, it stays one take.
    client.post(f"{url}/takes", json=body)
    assert len(client.get(url).json()["takes"]) == 2

    # Only from one of this scene's takes, and only a picture that is there.
    not_a_take = {"takes": [{"picture_id": stranger, "from_picture_id": stranger}]}
    assert client.post(f"{url}/takes", json=not_a_take).status_code == 404
    missing = {"takes": [{"picture_id": 9_999_999, "from_picture_id": source}]}
    assert client.post(f"{url}/takes", json=missing).status_code == 404
    client.request("DELETE", f"{API_PREFIX}/pictures", json={"picture_ids": [binned]})
    in_scrapheap = {"takes": [{"picture_id": binned, "from_picture_id": source}]}
    assert client.post(f"{url}/takes", json=in_scrapheap).status_code == 404
    assert {t["picture_id"] for t in client.get(url).json()["takes"]} == {
        source,
        finished,
    }

    reader = bearer_client(env.server, mint_read_token(client, "finish check"))
    assert reader.post(f"{url}/takes", json=body).status_code == 403


def test_a_filter_that_changes_nothing_answers_with_the_picture_itself(env):
    """What Finish reads to say a take stays as it is, and files nothing."""
    client = env.client
    # Saved as another encoder would: PIL's own re-encode then differs in bytes,
    # so only the pixels can say the filter changed nothing.
    path = os.path.join(env.temp_dir, "unchanged-by-filter.png")
    Image.new("RGB", (64, 48), (17, 171, 93)).save(path, compress_level=0)
    with open(path, "rb") as f:
        status = upload_pictures_and_wait(
            client, [("file", ("unchanged-by-filter.png", f.read(), "image/png"))]
        )
    source = status["results"][0]["picture_id"]
    url = f"{API_PREFIX}/pictures/plugins/brightness_contrast"

    def run(brightness):
        body = {"picture_ids": [source], "parameters": {"brightness": brightness}}
        resp = client.post(url, json=body)
        assert resp.status_code == 200, resp.text
        return resp.json()

    same = run(1.0)
    assert same["output_picture_ids"] == [source]
    assert same["created_picture_ids"] == []
    assert same["duplicate_picture_ids"] == [source]
    # A filter that does change the picture still makes a new one.
    brighter = run(1.5)
    assert brighter["created_picture_ids"] == brighter["output_picture_ids"]
    assert brighter["output_picture_ids"] != [source]


def test_a_shoot_puts_its_scene_first_in_the_overview(env):
    client = env.client
    older = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Older"}).json()
    client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Newer"})
    client.post(
        f"{API_PREFIX}/studio/scenes/{older['id']}/runs",
        json={"runs": [{"key": f"run-{uuid.uuid4().hex}"}]},
    )
    scenes = client.get(f"{API_PREFIX}/studio/overview").json()["scenes"]
    assert scenes[0]["id"] == older["id"]


def test_a_favourite_is_starred_and_unstarred(env):
    client = env.client
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Starred"}).json()
    body = {"kind": "scene", "item_id": scene["id"], "favourite": True}
    assert client.put(f"{API_PREFIX}/studio/favourites", json=body).status_code == 200
    assert (
        client.get(f"{API_PREFIX}/studio/scenes/{scene['id']}").json()["favourite"]
        is True
    )
    body["favourite"] = False
    client.put(f"{API_PREFIX}/studio/favourites", json=body)
    assert (
        client.get(f"{API_PREFIX}/studio/scenes/{scene['id']}").json()["favourite"]
        is False
    )


def test_a_read_token_reaches_none_of_the_studio(env):
    client = env.client
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Private"}).json()
    # The owner's own reads work, so the refusals below are the token's.
    assert client.get(f"{API_PREFIX}/studio/overview").status_code == 200
    assert client.get(f"{API_PREFIX}/studio/scenes/{scene['id']}").status_code == 200
    reader = bearer_client(env.server, mint_read_token(client, "studio check"))
    assert reader.get(f"{API_PREFIX}/studio/overview").status_code == 403
    assert reader.get(f"{API_PREFIX}/studio/scenes/{scene['id']}").status_code == 403
    assert (
        reader.post(f"{API_PREFIX}/studio/scenes", json={"name": "x"}).status_code
        == 403
    )


# ── A take lands in its scene only ──────────────────────────────────────────


def _pictures(env, count, stem):
    files = []
    for n in range(count):
        path = os.path.join(env.temp_dir, f"{stem}-{n}.png")
        # Pixels unique to the stem and the number: the import dedups, so a
        # colour another test used would hand back that test's picture.
        seed = zlib.crc32(f"{stem}-{n}".encode())
        colour = (seed & 0xFF, (seed >> 8) & 0xFF, (seed >> 16) & 0xFF)
        Image.new("RGB", (64, 48), colour).save(path)
        with open(path, "rb") as f:
            files.append(("file", (f"{stem}-{n}.png", f.read(), "image/png")))
    status = upload_pictures_and_wait(env.client, files)
    return sorted(r["picture_id"] for r in status["results"])


# ── A shoot is filed when it ends, whether or not its scene is open ─────────


@pytest.fixture
def shoot(env, monkeypatch):
    """A scene following one run, and that run's end as ComfyUI brings it.

    ``end(error)`` runs the import thread's body to its end and then forgets
    every outcome, as a restart of PixlStash does.
    """
    client, server = env.client, env.server
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Shoot"}).json()
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    run_id, prompt_id = f"run-{uuid.uuid4().hex}", f"prompt-{uuid.uuid4().hex}"
    lease = server.library_coordinator.acquire_read()
    library_uuid = lease.library_uuid
    server.library_coordinator.release_read(lease)
    said = []

    def start(key=run_id):
        comfyui_service.record_run_outcome(
            prompt_id, "running", library_uuid=library_uuid, run_id=run_id
        )
        monkeypatch.setitem(comfyui_service._run_ids, run_id, prompt_id)
        run = {"key": key, "kind": "clip", "from_picture_id": 999}
        assert client.post(f"{url}/runs", json={"runs": [run]}).status_code == 200

    def end(error=None, forget=True):
        def outputs(*_args, **_kwargs):
            if error:
                raise RuntimeError(error)
            return [{"filename": "shot.png"}], None

        seed = zlib.crc32(prompt_id.encode())
        made = io.BytesIO()
        Image.new("RGB", (64, 48), (seed & 0xFF, seed >> 8 & 0xFF, 77)).save(
            made, format="PNG"
        )
        monkeypatch.setattr(comfyui_service, "_wait_for_comfyui_outputs", outputs)
        monkeypatch.setattr(
            comfyui_service,
            "_download_comfyui_image",
            lambda *_args, **_kwargs: (made.getvalue(), ".png"),
        )
        # What the card says at the moment the ending is announced.
        monkeypatch.setattr(
            comfyui_service,
            "_emit_comfyui_progress",
            lambda _server, _prompt, status, *_a, **_k: said.append((status, card())),
        )
        comfyui_service._process_comfyui_outputs(
            server,
            "http://comfy",
            prompt_id,
            None,
            None,
            None,
            origin_library_uuid=library_uuid,
        )
        made_ids = comfyui_service.run_outcome(prompt_id)["picture_ids"]
        if forget:
            with comfyui_service._run_outcomes_lock:
                comfyui_service._run_outcomes.clear()
        return made_ids

    def card():
        scenes = client.get(f"{API_PREFIX}/studio/overview").json()["scenes"]
        return next(s for s in scenes if s["id"] == scene["id"])

    return SimpleNamespace(
        url=url,
        run_id=run_id,
        prompt_id=prompt_id,
        start=start,
        end=end,
        card=card,
        said=said,
    )


@pytest.mark.parametrize("named_by", ["run_id", "prompt_id"])
def test_a_shoot_is_filed_when_it_ends_with_nobody_looking(env, shoot, named_by):
    """It was filed only by opening the scene, so one that ended before a
    restart was lost to it, and the card said it was still drawing."""
    client, key = env.client, getattr(shoot, named_by)
    shoot.start(key)
    started = shoot.card()
    assert started["running"] == 1
    [made] = shoot.end()

    # Filed before anybody was told, so a card read on hearing of it is right.
    [(status, card)] = [entry for entry in shoot.said if entry[0] != "running"]
    assert status == "completed"
    for seen in (card, shoot.card()):
        assert (seen["running"], seen["take_count"]) == (0, 1)
        assert seen["cover_picture_id"] == made
        # The scene shot last comes first.
        assert seen["updated_at"] > started["updated_at"]

    opened = client.get(shoot.url).json()
    [take] = opened["takes"]
    assert (take["picture_id"], take["kind"]) == (made, "clip")
    assert take["from_picture_id"] == 999
    assert opened["ended"] == [
        {"key": key, "status": "completed", "message": None, "picture_count": 1}
    ]
    assert opened["runs"] == []
    # Said once.
    assert client.get(shoot.url).json()["ended"] == []


def test_a_shoot_that_failed_says_why_after_a_restart(env, shoot):
    client = env.client
    shoot.start()
    assert shoot.end(error="The sampler broke") == []
    assert shoot.said[-1][0] == "failed"
    assert (shoot.said[-1][1]["running"], shoot.said[-1][1]["take_count"]) == (0, 0)
    [ended] = client.get(shoot.url).json()["ended"]
    assert (ended["key"], ended["status"]) == (shoot.run_id, "failed")
    assert "The sampler broke" in ended["message"]


def test_a_change_to_the_scene_leaves_an_ending_to_be_told(env, shoot):
    """The page asks how its runs did for as long as an answer lists one."""
    client = env.client
    shoot.start()
    shoot.end()
    before = shoot.card()["updated_at"]
    changed = client.patch(shoot.url, json={"name": "Renamed"}).json()
    assert changed["runs"] == [
        {"key": shoot.run_id, "kind": "clip", "from_picture_id": 999}
    ]
    assert len(changed["takes"]) == 1
    # Following it again does not draw it again.
    again = client.post(f"{shoot.url}/runs", json={"runs": [{"key": shoot.run_id}]})
    assert [run["key"] for run in again.json()["runs"]] == [shoot.run_id]
    moved = shoot.card()["updated_at"]
    assert moved > before
    [ended] = client.get(shoot.url).json()["ended"]
    assert ended["status"] == "completed"
    # Reading how it ended is no shoot: the scene keeps its place.
    assert shoot.card()["updated_at"] == moved


def test_a_run_of_no_scene_waits_for_no_writer(env, monkeypatch):
    written = []
    monkeypatch.setattr(
        studio_takes.studio_db, "run_write", lambda *_args: written.append(1)
    )
    outcome = comfyui_service.record_run_outcome(
        f"prompt-{uuid.uuid4().hex}", "completed", run_id=f"run-{uuid.uuid4().hex}"
    )
    studio_takes.file_ended_run(env.server.vault, outcome)
    assert written == []


def test_a_shoot_that_cannot_be_filed_still_ends(env, shoot, monkeypatch, caplog):
    client = env.client

    def broken(*_args):
        raise RuntimeError("the library is busy")

    shoot.start()
    with monkeypatch.context() as patch:
        patch.setattr(studio_takes, "file_ended_run", broken)
        [made] = shoot.end(forget=False)
    assert shoot.said[-1][0] == "completed"
    assert shoot.run_id in caplog.text and "the library is busy" in caplog.text
    # Not filed, but over: the card says so, and opening the scene files it.
    assert (shoot.card()["running"], shoot.card()["take_count"]) == (0, 0)
    opened = client.get(shoot.url).json()
    assert [take["picture_id"] for take in opened["takes"]] == [made]


def test_a_scene_s_take_is_put_in_no_picture_set(env):
    # There is no Workbench: a take is filed in its scene and nowhere else.
    client = env.client
    (a,) = _pictures(env, 1, "take-no-set")
    project = _project(client)
    scene = client.post(
        f"{API_PREFIX}/studio/scenes", json={"name": "Arrival", "project_id": project}
    ).json()
    url = f"{API_PREFIX}/studio/scenes/{scene['id']}"
    key = f"run-{uuid.uuid4().hex}"
    client.post(f"{url}/runs", json={"runs": [{"key": key}]})
    comfyui_service.record_run_outcome(key, "completed", picture_ids=[a])
    assert [t["picture_id"] for t in client.get(url).json()["takes"]] == [a]
    sets = client.get(f"{API_PREFIX}/picture_sets", params={"project_id": project})
    assert sets.status_code == 200, sets.text
    assert sets.json() == []


# ── More angles of one location ─────────────────────────────────────────────


def _shots_video(path, shots=4, seconds=2, fps=12, size=(160, 96), blur_first=8):
    """Static shots joined by hard cuts, each a distinct pattern; the first
    frames after each cut are blurred, so the sharpest is past the settle."""
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, size)
    for shot in range(shots):
        # Flat shapes on a flat ground, another layout each shot, so a cut
        # changes most pixels and the settle's blur only the edges.
        base = np.full(
            (size[1], size[0], 3), (40 + 50 * shot, 90, 200 - 40 * shot), np.uint8
        )
        for k in range(3):
            x = 10 + ((shot * 37 + k * 45) % (size[0] - 40))
            cv2.rectangle(
                base, (x, 15 + k * 22), (x + 30, 30 + k * 22), (255, 255, 255), -1
            )
        for frame in range(seconds * fps):
            image = cv2.GaussianBlur(base, (7, 7), 0) if frame < blur_first else base
            writer.write(image)
    writer.release()


def test_the_shots_prompt_has_the_picture_first_and_a_cut_per_shot():
    prompt = location_angles.location_shots_prompt(
        "a pub",
        "The room has exactly one open fireplace, on the left wall",
        [
            {"preset": "closer", "words": "the fireplace"},
            {"preset": "reverse", "words": ""},
            {"preset": "nonsense", "words": "the bar"},
        ],
    )
    assert prompt.startswith("Gimbal footage inside a pub, plain daylight, no people.")
    assert "exactly one open fireplace" in prompt
    assert "A sequence of 4 static shots" in prompt
    assert "SHOT 1: exactly <Picture 1>, held still." in prompt
    assert (
        "SHOT 2: cut to a static shot from closer in, looking at the fireplace."
        in prompt
    )
    # An empty row still names its move; an unknown preset is taken as closer.
    assert "looking back towards where the first shot's camera stands" in prompt
    assert "SHOT 4: cut to a static shot from closer in, looking at the bar." in prompt
    assert location_angles.shots_seconds(3) == 8


def test_two_pictures_film_the_new_views_between_them():
    prompt = location_angles.location_shots_prompt(
        "", "", [{"preset": "closer", "words": "the bar"}], last_picture=True
    )
    assert prompt.startswith(
        "Gimbal footage inside the place in <Picture 1> and <Picture 2>"
    )
    assert "A sequence of 3 static shots" in prompt
    assert "SHOT 1: exactly <Picture 1>, held still." in prompt
    assert prompt.endswith("SHOT 3: exactly <Picture 2>, held still.")
    assert location_angles.shots_seconds(3, last_picture=True) == 10
    # The last shot is the second picture, not a new view.
    spans = [(10, 30), (30, 50), (50, 70)]
    assert location_angles.new_spans_before_the_last_picture(spans) == spans[:2]
    with pytest.raises(location_angles.ShotsNotFound):
        location_angles.new_spans_before_the_last_picture([(10, 70)])


def test_every_cut_the_video_made_is_found_and_none_refuses():
    diffs = [0.3] * 47
    for at in (11, 23, 35):
        diffs[at] = 30.0
    diffs[24] = 28.0  # one cut spread over two frames is still one cut
    assert location_angles.find_cuts(diffs) == [12, 24, 36]
    # The model merged two shots: the cuts it did make are kept.
    diffs[23] = diffs[24] = 0.3
    assert location_angles.find_cuts(diffs) == [12, 36]
    with pytest.raises(location_angles.ShotsNotFound, match="no cut"):
        location_angles.find_cuts([0.3] * 47)


def test_the_sharpest_frame_of_each_new_shot_is_past_the_settle(tmp_path):
    path = str(tmp_path / "shots.mp4")
    _shots_video(path)
    picked = location_angles.sharpest_frames(path)
    assert len(picked) == 3
    for shot, index in enumerate(picked, start=1):
        # Each pick inside its own shot, after the blurred settle.
        assert shot * 24 + 8 <= index < (shot + 1) * 24


def test_a_short_picture_shot_at_the_end_takes_no_real_shot_with_it():
    # Cuts at 48 and 96 of 144 frames, the last shot (141-144) the second
    # picture held for three frames: the shot before it is still a new view.
    assert location_angles.shot_spans([48, 96, 141], 144, ends_on_picture=True) == [
        (48, 96),
        (96, 141),
    ]


def test_a_cut_too_near_the_end_gives_no_shot_of_its_own():
    # Cuts at 48 and 96 of 144 frames: two shots. One more at 141 is a flash,
    # and its three frames are the second shot's tail.
    assert location_angles.shot_spans([48, 96, 141], 144) == [(48, 96), (96, 144)]
    assert location_angles.shot_spans([48], 144) == [(48, 144)]
    with pytest.raises(location_angles.ShotsNotFound):
        location_angles.shot_spans([140], 144)


def test_a_quote_of_nothing_but_spaces_is_no_dialogue():
    assert studio_service._spoken('Hi " " there') == ("Hi  there", False)
    assert studio_service._spoken('She says "Go".') == (
        "She says <d>[English] Go.</d>.",
        True,
    )


def test_the_picked_frame_is_steady_over_its_neighbours_and_near_the_middle():
    # A still shot, every frame as sharp: the middle wins, not an edge.
    still = location_angles.pick_frame(0, 48, [100.0] * 48, [0.05] * 48)
    assert 22 <= still <= 25
    # A pan with a one-frame dip at 12: the dip's neighbours still move, so
    # the steady stretch at 30-36 wins although no frame there is sharper.
    motion = [2.0] * 48
    motion[12] = 0.0
    for i in range(28, 39):
        motion[i] = 0.1
    assert 30 <= location_angles.pick_frame(0, 48, [100.0] * 48, motion) <= 36
    # A shot shorter than two settles still never takes the blur after its
    # cut, however sharp a frame there reads.
    short = [100.0] * 8
    short[1] = 1000.0
    assert (
        location_angles.pick_frame(0, 8, short, [0.05] * 8)
        >= location_angles.SETTLE_FRAMES
    )


def test_the_things_in_a_picture_are_offered_biggest_first_with_their_side():
    regions = [
        ("wooden chair", [1700, 600, 1800, 800], None),
        ("brick fireplace", [100, 300, 700, 1000], None),
        ("a pub with tables", [0, 0, 2560, 1440], None),  # the place itself
        ("Brick  Fireplace", [1000, 300, 1200, 600], None),  # said already
        ("long oak bar", [1100, 400, 1500, 900], None),
        # The room again after "in"; a description rather than a thing.
        ("wooden bar stools in dimly lit room", [2000, 800, 2300, 1100], None),
        ("restored wooden booth with leather seats and table", [0, 0, 900, 900], None),
    ]
    assert location_angles.thing_phrases(regions, 2560, 1440) == [
        "the brick fireplace on the left",
        "the long oak bar in the middle",
        "the wooden bar stools on the right",
        "the wooden chair on the right",
    ]
    many = [(f"thing {i}", [i, 0, i + 10, 10], None) for i in range(20)]
    assert (
        len(location_angles.thing_phrases(many, 2560, 1440))
        == location_angles.THINGS_MAX
    )


def test_a_describer_that_fails_is_a_refusal_not_a_crash(tmp_path):
    Image.new("RGB", (64, 36)).save(tmp_path / "wide.png")

    def broken(_paths):
        raise RuntimeError("model did not load")

    server = SimpleNamespace(
        vault=SimpleNamespace(
            library_picture_path=lambda stored: str(tmp_path / stored),
            db=SimpleNamespace(
                run_immediate_read_task=lambda _fn, ids: [
                    SimpleNamespace(id=ids[0], file_path="wide.png")
                ]
            ),
            _engine=SimpleNamespace(describe_regions=broken),
        )
    )
    with pytest.raises(location_angles.SheetUnreadable):
        location_angles.things_in_picture(server, 7)


def test_a_restore_that_turns_back_into_the_original_is_refused():
    rng = np.random.default_rng(3)
    frame = Image.fromarray((rng.random((72, 128, 3)) * 255).astype(np.uint8))
    original = Image.fromarray((rng.random((72, 128, 3)) * 255).astype(np.uint8))
    kept = location_angles.restore_check(frame, frame, original)
    assert kept["ok"] and kept["frame_match"] > 0.99
    flipped = location_angles.restore_check(frame, original, original)
    assert not flipped["ok"] and "original" in flipped["reason"]


def test_the_shots_routes_take_frames_out_of_a_video_and_check_them(env):
    client = env.client
    path = os.path.join(env.temp_dir, "shots.mp4")
    _shots_video(path)
    with open(path, "rb") as f:
        status = upload_pictures_and_wait(
            client, [("file", ("shots.mp4", f.read(), "video/mp4"))]
        )
    assert status["status"] == "completed", status
    video_id = status["results"][0]["picture_id"]

    prompt = client.post(
        f"{API_PREFIX}/item-sheets/shots/prompt",
        json={"description": "a pub", "shots": [{"preset": "left"}] * 3},
    ).json()
    assert prompt["seconds"] == 8 and "SHOT 4" in prompt["prompt"]

    # Four new shots asked for, three filmed: the three are kept.
    made = client.post(
        f"{API_PREFIX}/item-sheets/shots",
        json={"video_picture_id": video_id, "shots": 4},
    )
    assert made.status_code == 200, made.text
    frames = made.json()["picture_ids"]
    assert len(frames) == 3 and video_id not in frames
    # Ending on a second picture: its shot is no new view.
    between = client.post(
        f"{API_PREFIX}/item-sheets/shots",
        json={"video_picture_id": video_id, "shots": 2, "ends_on_picture": True},
    )
    assert between.status_code == 200, between.text
    assert len(between.json()["picture_ids"]) == 2

    checked = client.post(
        f"{API_PREFIX}/item-sheets/shots/check",
        json={
            "original_id": frames[0],
            "pairs": [
                {"frame_id": frames[1], "restored_id": frames[1]},
                {"frame_id": frames[2], "restored_id": frames[0]},
            ],
        },
    ).json()["views"]
    assert [v["ok"] for v in checked] == [True, False]
    assert (
        client.post(
            f"{API_PREFIX}/item-sheets/shots",
            json={"video_picture_id": 999999, "shots": 3},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"{API_PREFIX}/item-sheets/shots/things", json={"picture_id": 999999}
        ).status_code
        == 404
    )

    # One shot and no cut: no new view, so it is refused.
    single = os.path.join(env.temp_dir, "single.mp4")
    _shots_video(single, shots=1)
    with open(single, "rb") as f:
        status = upload_pictures_and_wait(
            client, [("file", ("single.mp4", f.read(), "video/mp4"))]
        )
    assert status["status"] == "completed", status
    refused = client.post(
        f"{API_PREFIX}/item-sheets/shots",
        json={"video_picture_id": status["results"][0]["picture_id"], "shots": 3},
    )
    assert refused.status_code == 409 and "no cut" in refused.json()["detail"]


def _ramp(width=256, height=144):
    """A picture whose every column has its own colour, to find it again."""
    x = np.tile(np.arange(width), (height, 1))
    return np.dstack([x % 256, (x * 3) % 256, np.full((height, width), 90)]).astype(
        np.uint8
    )


def test_a_turned_view_is_the_photo_where_the_turned_camera_sees_it():
    photo, focal, horizon = _ramp(), 180.0, 72.0
    width = photo.shape[1]
    # No turn: the photo itself, all of it kept.
    still = location_angles.turn_window(photo, focal, horizon, 0.0)
    assert np.array_equal(still[..., :3], photo) and still[..., 3].min() == 255

    right = location_angles.turn_window(photo, focal, horizon, 30.0)
    # The photo's middle column is now left of the middle, by f tan 30.
    middle = round(width / 2 - focal * math.tan(math.radians(30)))
    assert np.array_equal(right[72, middle, :3], photo[72, width // 2])
    # Past where the photo's right edge lands, it is new: white, alpha 0.
    edge = width / 2 + focal * math.tan(math.atan(width / 2 / focal) - math.radians(30))
    assert right[72, int(edge) + 3, 3] == 0
    assert np.array_equal(right[72, int(edge) + 3, :3], [255, 255, 255])
    # The photo fades into the new part over the feather, and is whole past it.
    assert 0 < right[72, int(edge) - 10, 3] < 255
    assert right[72, int(edge) - location_angles.TURN_FEATHER - 2, 3] == 255

    left = location_angles.turn_window(photo, focal, horizon, -30.0)
    mirrored = round(width / 2 + focal * math.tan(math.radians(30)))
    assert np.array_equal(left[72, mirrored, :3], photo[72, width // 2])
    assert left[72, 0, 3] == 0 and left[72, width - 1, 3] == 255


def test_the_turn_built_in_keeps_the_photo_and_takes_qwen_where_it_is_new():
    graph = json.loads(
        (
            Path(location_angles.__file__).parent.parent
            / "data/comfyui-workflows/built-in"
            / "Qwen-Image 2.1 Location Turn (PixlStash).json"
        ).read_text(encoding="utf-8")
    )
    keep = graph["17"]["inputs"]
    # LoadImage's mask is 1 - alpha: 1 where the turned picture is new, so
    # Qwen's picture (source) goes there and the photo (destination) stays.
    assert graph["1"]["class_type"] == "LoadImage"
    assert keep["mask"] == ["1", 1]
    assert keep["destination"] == ["2", 0] and keep["source"] == ["16", 0]
    assert graph["18"]["inputs"]["images"] == ["17", 0]
    pad = graph["2"]["inputs"]
    assert pad["image"] == ["1", 0]
    assert [pad[k] for k in ("left", "top", "right", "bottom")] == [0, 0, 0, 0]


def test_a_location_picture_is_turned_into_pictures_in_no_set(env, monkeypatch):
    client = env.client
    path = os.path.join(env.temp_dir, "turn-me.png")
    # Past the room's 2560 px: the camera is read smaller, the turn is not.
    Image.fromarray(_ramp(2880, 1620)).save(path)
    with open(path, "rb") as f:
        status = upload_pictures_and_wait(
            client, [("file", ("turn-me.png", f.read(), "image/png"))]
        )
    picture_id = status["results"][0]["picture_id"]
    location = _item(client, "location")
    added = client.post(
        f"{API_PREFIX}/picture_sets/{location}/members",
        json={"picture_ids": [picture_id]},
    )
    assert added.status_code == 200, added.text
    # The room reading runs Depth Pro: its camera is given here instead.
    read_at = []

    def camera(frame):
        read_at.append(frame.size)
        return 0.7 * frame.width, frame.height / 2

    monkeypatch.setattr(location_angles, "_room_camera", camera)

    made = client.post(
        f"{API_PREFIX}/item-sheets/turns",
        json={"picture_id": picture_id, "sides": ["left", "right"]},
    )
    assert made.status_code == 200, made.text
    left_id, right_id = made.json()["picture_ids"]
    assert len({left_id, right_id, picture_id}) == 3

    def read(session):
        files = {
            pid: session.get(Picture, pid).file_path for pid in (left_id, right_id)
        }
        members = session.exec(
            select(PictureSetMember).where(
                PictureSetMember.picture_id.in_([left_id, right_id])
            )
        ).all()
        return files, members

    files, members = env.server.vault.db.run_immediate_read_task(read)
    # Not the location's: the Studio must not show a half-drawn view.
    assert members == []
    for pid, new_side, kept_side in ((left_id, 0, -1), (right_id, -1, 0)):
        stored = env.server.vault.library_picture_path(files[pid])
        with Image.open(stored) as window:
            assert window.mode == "RGBA" and window.size == (2880, 1620)
            alpha = np.asarray(window)[..., 3]
        assert alpha[810, new_side] == 0 and alpha[810, kept_side] == 255
    assert read_at == [(2560, 1440)]

    missing = client.post(
        f"{API_PREFIX}/item-sheets/turns",
        json={"picture_id": 999999, "sides": ["left"]},
    )
    assert missing.status_code == 404
    wrong = client.post(
        f"{API_PREFIX}/item-sheets/turns",
        json={"picture_id": picture_id, "sides": ["up"]},
    )
    assert wrong.status_code == 422


def test_a_location_picture_whose_exif_does_not_parse_is_turned(env, monkeypatch):
    """The library imports such a picture as stored. Wrong if the turn fails."""
    buffer = io.BytesIO()
    Image.fromarray(_ramp(320, 180)).save(
        buffer, "PNG", exif=b"XX*\x00\x08\x00\x00\x00"
    )
    status = upload_pictures_and_wait(
        env.client, [("file", ("damaged-exif.png", buffer.getvalue(), "image/png"))]
    )
    picture_id = status["results"][0]["picture_id"]
    monkeypatch.setattr(
        location_angles,
        "_room_camera",
        lambda frame: (0.7 * frame.width, frame.height / 2),
    )

    made = env.client.post(
        f"{API_PREFIX}/item-sheets/turns",
        json={"picture_id": picture_id, "sides": ["left"]},
    )

    assert made.status_code == 200, made.text
    assert len(made.json()["picture_ids"]) == 1


def test_only_an_item_that_exists_is_starred(env):
    client = env.client
    for kind in ("scene", "cast", "location"):
        body = {"kind": kind, "item_id": 987654, "favourite": True}
        answer = client.put(f"{API_PREFIX}/studio/favourites", json=body)
        assert answer.status_code == 404, kind
    # A star whose item has gone can still be taken off.
    body = {"kind": "location", "item_id": 987654, "favourite": False}
    assert client.put(f"{API_PREFIX}/studio/favourites", json=body).status_code == 200


def test_a_run_sent_twice_in_one_request_is_one_run(env):
    client = env.client
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": "Twice"}).json()
    key = f"run-{uuid.uuid4().hex}"
    resp = client.post(
        f"{API_PREFIX}/studio/scenes/{scene['id']}/runs",
        json={"runs": [{"key": key}, {"key": key}]},
    )
    assert [r["key"] for r in resp.json()["runs"]] == [key]


# ── a person's sheet tile ───────────────────────────────────────────────────


def _tile(pid, framing=None, **fields):
    return TilePicture(picture_id=pid, framing=framing, **fields)


def test_headshots_and_body_shots_go_by_framing_with_the_thumbnail_first():
    pictures = [
        _tile(1, "close-up", rating=5),
        _tile(2, "portrait", rating=4),
        _tile(3, "full body", rating=5),
        _tile(4, "upper body", rating=3),
        _tile(5, "full body", rating=1),
        # Pinned as the thumbnail though full length: still the first headshot.
        _tile(6, "full body", rating=1),
    ]
    heads, bodies = sheet_tile(pictures, thumbnail_id=6)
    # The best body shots take the body slots; the one left over fills the
    # empty headshot rather than leave a hole.
    assert heads == [6, 1, 2, 5]
    assert bodies == [3, 4]


def test_a_drawn_sheet_s_panels_fill_the_slots_in_sheet_order():
    # Panels 10-13 are passport photos, 14-15 body photos, whatever their
    # measured framing; a better-rated close-up waits behind them.
    panels = [_tile(10 + i, "upper body", source_picture_id=99) for i in range(6)]
    older = [_tile(20 + i, "close-up", source_picture_id=98) for i in range(5)]
    heads, bodies = sheet_tile([_tile(1, "close-up", rating=5), *panels, *older])
    assert heads == [10, 11, 12, 13]
    assert bodies == [14, 15]


def test_the_newest_of_two_sheets_wins():
    old = [_tile(10 + i, source_picture_id=90) for i in range(6)]
    new = [_tile(30 + i, source_picture_id=80) for i in range(6)]
    assert sheet_tile(old + new) == ([30, 31, 32, 33], [34, 35])


def test_unknown_framings_and_one_stack_member_fill_what_is_left():
    pictures = [
        _tile(1, "close-up", stack_id=7, rating=5),
        _tile(2, "close-up", stack_id=7, rating=1),
        _tile(3, None, rating=2),
        _tile(4, "full body", rating=1),
        _tile(5, "close-up", rating=0),
    ]
    heads, bodies = sheet_tile(pictures)
    assert heads == [1, 5, 3]
    assert bodies == [4]


def test_a_stacked_sheet_panel_still_marks_its_sheet():
    panels = [_tile(10 + i, source_picture_id=99) for i in range(6)]
    panels[1].stack_id = panels[2].stack_id = 3
    heads, bodies = sheet_tile(panels)
    assert heads[0] == 10 and bodies == [14, 15]


def test_tiles_read_the_largest_face_and_survive_a_bad_box():
    person = SimpleNamespace(id=5, thumbnail_picture_id=None)
    face = [100, 100, 300, 400]
    small, far, bad = [10, 10, 20, 20], [100, 10, 130, 40], [None, "a", 1, 2]
    rows = [
        # Picture 1: a big face high in a tall frame reads as a close-up; a
        # second, smaller face of the same person on it does not change that.
        (5, json.dumps(face), 1, 600, 400, None, None, None, None, 3, None),
        (5, json.dumps(small), 1, 600, 400, None, None, None, None, 3, None),
        # Picture 2: a small face over a tall frame reads as full body.
        (5, json.dumps(far), 2, 600, 2000, None, None, None, None, 1, None),
        # Picture 3: an unreadable box costs its framing, not the overview.
        (5, json.dumps(bad), 3, 600, 400, None, None, None, None, 0, None),
        # Picture 4: a turned TIFF is stored as shown, 1300 tall, so the face
        # leaves room for the body.
        (5, json.dumps(face), 4, 400, 1300, 6, "TIFF", None, None, 2, None),
    ]
    session = SimpleNamespace(exec=lambda _query: SimpleNamespace(all=lambda: rows))
    assert sheet_tiles(session, [person]) == {5: ([1, 3], [4, 2], 4)}


def test_a_person_s_card_carries_their_slots_in_the_overview(env):
    client = env.client
    person = _person(client)
    resp = client.get(f"{API_PREFIX}/studio/overview")
    assert resp.status_code == 200, resp.text
    (row,) = [c for c in resp.json()["cast"] if c["id"] == person]
    assert row["headshot_ids"] == []
    assert row["body_ids"] == []
    assert row["picture_count"] == 0


# ── the 3D-figure route (studio_figures) ────────────────────────────────────


def _figure_scene(env, monkeypatch, *, boxed=True):
    """A scene with a pictured location and one person whose reference is
    that picture; their box only when *boxed*."""
    client = env.client
    path = os.path.join(env.temp_dir, f"figure-room-{uuid.uuid4().hex[:6]}.png")
    Image.new("RGB", (160, 90), (90, 80, 70)).save(path)
    with open(path, "rb") as f:
        status = upload_pictures_and_wait(
            client, [("file", (os.path.basename(path), f.read(), "image/png"))]
        )
    picture_id = status["results"][0]["picture_id"]
    location = _item(client, "location", description="a quiet office")
    client.post(
        f"{API_PREFIX}/picture_sets/{location}/members",
        json={"picture_ids": [picture_id]},
    )
    person = _person(client)
    monkeypatch.setattr(
        studio_service,
        "select_reference_faces_for_character",
        lambda _s, _c: [SimpleNamespace(picture_id=picture_id)],
    )
    monkeypatch.setattr(figure_extra, "activate", lambda: True)
    scene = client.post(
        f"{API_PREFIX}/studio/scenes",
        json={"name": _name("Figures"), "location_set_id": location},
    ).json()
    member = {"character_id": person, "doing": "reading a letter"}
    if boxed:
        member["box"] = [0.4, 0.2, 0.2, 0.7]
    resp = client.patch(
        f"{API_PREFIX}/studio/scenes/{scene['id']}", json={"cast": [member]}
    )
    assert resp.status_code == 200, resp.text
    return scene["id"], picture_id


def _remove_faces(env, picture_id, face_indexes):
    """Take out the faces a test added to the picture the figure scenes share."""

    def remove(session):
        for face in session.exec(
            select(Face).where(
                Face.picture_id == picture_id, Face.face_index.in_(face_indexes)
            )
        ).all():
            session.delete(face)
        session.commit()

    env.server.vault.db.run_task(remove, priority=DBPriority.IMMEDIATE)


def test_the_figure_route_says_whether_it_can_shoot_and_refuses_until_installed(
    env, monkeypatch
):
    client = env.client
    monkeypatch.setattr(figure_extra, "installed", lambda: False)
    status = client.get(f"{API_PREFIX}/studio/figures")
    assert status.status_code == 200, status.text
    assert status.json() == {
        "installed": False,
        "installing": False,
        "error": None,
        "size_mb": figure_extra.INSTALL_SIZE_MB,
        "running": False,
    }
    scene = client.post(f"{API_PREFIX}/studio/scenes", json={"name": _name("F")}).json()
    resp = client.post(f"{API_PREFIX}/studio/scenes/{scene['id']}/figure-shoot")
    assert resp.status_code == 409, resp.text
    assert "Install" in resp.json()["detail"]
    resp = client.get(f"{API_PREFIX}/studio/figure-shoots/nope")
    assert resp.status_code == 404, resp.text


def test_the_figure_install_runs_for_the_owner_and_never_for_a_read_token(
    env, monkeypatch
):
    started = []
    monkeypatch.setattr(figure_extra, "start_install", lambda: started.append(1))
    monkeypatch.setattr(figure_extra, "installed", lambda: False)
    reader = bearer_client(env.server, mint_read_token(env.client, "figures"))
    assert reader.get(f"{API_PREFIX}/studio/figures").status_code == 403
    assert reader.post(f"{API_PREFIX}/studio/figures/install").status_code == 403
    assert started == []
    resp = env.client.post(f"{API_PREFIX}/studio/figures/install")
    assert resp.status_code == 200, resp.text
    assert started == [1]


def test_a_figure_shoot_finds_a_small_face_at_the_picture_s_edge(env, monkeypatch):
    """The stored box of a small face at the edge is rounded up over the person
    beside them, whose face is then the nearer one to its centre."""
    scene_id, picture_id = _figure_scene(env, monkeypatch)
    vault = env.server.vault
    own, beside = [2, 12, 54, 78], [62, 8, 118, 82]

    def add_face(session):
        person = session.get(Scene, scene_id).cast[0]["character_id"]
        session.add(
            Face(
                picture_id=picture_id,
                # The module's figure scenes share one picture.
                face_index=3,
                character_id=person,
                bbox=Face.expand_face_bbox(own, 160, 90, 0.25),
                detail_bbox=Face.widen_face_bbox(own, 160, 90, 0.25),
            )
        )
        session.commit()

    vault.db.run_task(add_face, priority=DBPriority.IMMEDIATE)
    try:
        plan = vault.db.run_immediate_read_task(
            lambda session: figure_shoot.plan_scene(
                session, vault, session.get(Scene, scene_id)
            )
        )
    finally:
        _remove_faces(env, picture_id, [3])
    [boxes] = plan.cast[0].face_boxes.values()
    found = [SimpleNamespace(bbox=beside), SimpleNamespace(bbox=own)]
    assert figure_swap.own_face(found, boxes).bbox == own


def test_a_figure_shoot_says_what_the_scene_lacks(env, monkeypatch):
    client = env.client
    scene_id, _picture = _figure_scene(env, monkeypatch, boxed=False)
    resp = client.post(f"{API_PREFIX}/studio/scenes/{scene_id}/figure-shoot")
    assert resp.status_code == 422, resp.text
    assert "on the stage first" in resp.json()["detail"]
    empty = client.post(f"{API_PREFIX}/studio/scenes", json={"name": _name("F")}).json()
    resp = client.post(f"{API_PREFIX}/studio/scenes/{empty['id']}/figure-shoot")
    assert resp.status_code == 422, resp.text
    assert "location" in resp.json()["detail"]
    resp = client.post(f"{API_PREFIX}/studio/scenes/987654/figure-shoot")
    assert resp.status_code == 404, resp.text
    # The location and one head each must fit in the render's ten pictures.
    crowded, _picture = _figure_scene(env, monkeypatch)
    monkeypatch.setattr(
        workflow_routes, "_read_object_info", lambda *_a, **_k: ({}, None)
    )
    monkeypatch.setattr(figure_shoot, "start", lambda *_a, **_k: "job-1")
    member = client.get(f"{API_PREFIX}/studio/scenes/{crowded}").json()["cast"][0]
    for count, status in ((9, 200), (10, 422)):
        resp = client.patch(
            f"{API_PREFIX}/studio/scenes/{crowded}", json={"cast": [member] * count}
        )
        assert resp.status_code == 200, resp.text
        resp = client.post(f"{API_PREFIX}/studio/scenes/{crowded}/figure-shoot")
        assert resp.status_code == status, resp.text
    assert "at most 9 people" in resp.json()["detail"]


def test_a_figure_shoot_starts_with_the_scene_and_both_workflows(env, monkeypatch):
    scene_id, picture_id = _figure_scene(env, monkeypatch)
    # The person's face in their reference picture, beside someone else's,
    # and once more (a second view of them).
    box, again = [96, 8, 128, 40], [96, 80, 128, 112]

    def faces(session):
        person = session.get(Scene, scene_id).cast[0]["character_id"]
        session.add(Face(picture_id=picture_id, face_index=0, bbox=[8, 8, 72, 72]))
        session.add(
            Face(picture_id=picture_id, face_index=1, character_id=person, bbox=box)
        )
        session.add(
            Face(picture_id=picture_id, face_index=2, character_id=person, bbox=again)
        )
        session.commit()

    env.server.vault.db.run_task(faces, priority=DBPriority.IMMEDIATE)
    monkeypatch.setattr(
        workflow_routes, "_read_object_info", lambda *_a, **_k: ({}, None)
    )
    started = {}

    def start(server, plan, comfyui_url, render, face):
        started.update(plan=plan, render=render, face=face)
        return "job-1"

    monkeypatch.setattr(figure_shoot, "start", start)
    try:
        resp = env.client.post(f"{API_PREFIX}/studio/scenes/{scene_id}/figure-shoot")
    finally:
        _remove_faces(env, picture_id, [0, 1, 2])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"job_id": "job-1"}
    plan = started["plan"]
    assert plan.scene_id == scene_id
    assert plan.where == "a quiet office"
    [member] = plan.cast
    assert member.box == [0.4, 0.2, 0.2, 0.7]
    assert member.doing == "reading a letter"
    assert member.reference_paths and all(p.is_file() for p in member.reference_paths)
    assert plan.location_path == member.reference_paths[0]
    assert member.face_boxes == {member.reference_paths[0]: [box, again]}
    assert started["render"]["cn_apply"]["class_type"] == "QwenImageDiffsynthControlnet"
    assert "q_lora" not in started["face"] and "enc" in started["face"]


def test_a_figure_shoot_plans_the_outfit_and_prop_pictures_the_camera_sees(
    env, monkeypatch
):
    client = env.client
    scene_id, _picture = _figure_scene(env, monkeypatch)
    person = client.get(f"{API_PREFIX}/studio/scenes/{scene_id}").json()["cast"][0][
        "character_id"
    ]
    front, three_quarter = _pictures(env, 2, "figure-outfit")
    (umbrella,) = _pictures(env, 1, "figure-umbrella")
    (lamp,) = _pictures(env, 1, "figure-lamp")
    outfit = _item(client, "outfit")
    held = _item(client, "prop", description="An umbrella")
    placed = _item(client, "prop", description="A lamp")
    for set_id, ids in (
        (outfit, [front, three_quarter]),
        (held, [umbrella]),
        (placed, [lamp]),
    ):
        client.post(
            f"{API_PREFIX}/picture_sets/{set_id}/members", json={"picture_ids": ids}
        )
    resp = client.patch(
        f"{API_PREFIX}/studio/scenes/{scene_id}",
        json={
            "cast": [
                {
                    "character_id": person,
                    "box": [0.4, 0.2, 0.2, 0.7],
                    "outfit_set_id": outfit,
                    "pose": "turned ¾ to the left",
                }
            ],
            "props": [
                {"set_id": held, "state": "open", "held_by": person},
                {"set_id": placed, "box": [0.7, 0.5, 0.2, 0.4]},
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    monkeypatch.setattr(
        workflow_routes, "_read_object_info", lambda *_a, **_k: ({}, None)
    )
    started = {}
    monkeypatch.setattr(
        figure_shoot, "start", lambda _s, plan, *_a: started.update(plan=plan) or "j"
    )
    resp = client.post(f"{API_PREFIX}/studio/scenes/{scene_id}/figure-shoot")
    assert resp.status_code == 200, resp.text
    files = env.server.vault.db.run_immediate_read_task(
        lambda session: {
            pid: Path(
                env.server.vault.library_picture_path(
                    session.get(Picture, pid).file_path
                )
            )
            for pid in (three_quarter, umbrella, lamp)
        }
    )
    plan = started["plan"]
    assert plan.cast[0].outfit_path == files[three_quarter]
    first, second = plan.props
    assert (first.what, first.state, first.path) == (
        "An umbrella",
        "open",
        files[umbrella],
    )
    assert first.holder == 0 and first.box is None
    assert (second.path, second.holder, second.box) == (
        files[lamp],
        None,
        [0.7, 0.5, 0.2, 0.4],
    )


def test_a_figure_shoot_of_a_one_picture_location_reads_the_fronts(env, monkeypatch):
    """A stored Reverse view the location has no picture for is the Front one,
    for the outfit and the prop too."""
    client = env.client
    scene_id, _picture = _figure_scene(env, monkeypatch)
    scene_url = f"{API_PREFIX}/studio/scenes/{scene_id}"
    scene = client.get(scene_url).json()
    person = scene["cast"][0]["character_id"]
    outfit_ids = _pictures(env, 4, "reverse-outfit")
    prop_ids = _pictures(env, 4, "reverse-prop")
    outfit, prop = _item(client, "outfit"), _item(client, "prop")
    for set_id, ids in ((outfit, outfit_ids), (prop, prop_ids)):
        client.post(
            f"{API_PREFIX}/picture_sets/{set_id}/members", json={"picture_ids": ids}
        )
    resp = client.patch(
        scene_url,
        json={
            "camera": {**(scene["camera"] or {}), "view": 1},
            "cast": [
                {
                    "character_id": person,
                    "box": [0.4, 0.2, 0.2, 0.7],
                    "outfit_set_id": outfit,
                }
            ],
            "props": [{"set_id": prop, "box": [0.7, 0.5, 0.2, 0.4]}],
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["camera"]["view"] == 1
    started = {}
    monkeypatch.setattr(
        workflow_routes, "_read_object_info", lambda *_a, **_k: ({}, None)
    )
    monkeypatch.setattr(
        figure_shoot, "start", lambda _s, plan, *_a: started.update(plan=plan) or "j"
    )
    resp = client.post(f"{scene_url}/figure-shoot")
    assert resp.status_code == 200, resp.text
    fronts = env.server.vault.db.run_immediate_read_task(
        lambda session: [
            Path(
                env.server.vault.library_picture_path(
                    session.get(Picture, pid).file_path
                )
            )
            for pid in (outfit_ids[0], prop_ids[0])
        ]
    )
    plan = started["plan"]
    assert [plan.cast[0].outfit_path, plan.props[0].path] == fronts
