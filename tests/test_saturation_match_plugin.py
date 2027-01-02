"""The built-in Saturation Match plugin, on drawn pictures with a stand-in parser.

The real parser is a 190 MB download the gate does not make, so a stub labels
pixels by their exact colour instead. Everything after the labels - the room
ring, the face rule, the cut and the byte-for-byte room - is the shipped code.
"""

import importlib.util
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from pixlstash.image_plugins.registry import get_image_plugin_manager

SOURCE = (
    Path(__file__).resolve().parents[1]
    / "pixlstash"
    / "image_plugins"
    / "built-in"
    / "saturation_match.py"
)
_spec = importlib.util.spec_from_file_location("saturation_match_under_test", SOURCE)
sm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sm)

ROOM = (200, 150, 110)  # a warm room, HSV S 115
COAT = (250, 210, 20)  # a loud yellow coat, S 235
FACE_RGB = (240, 150, 100)  # a face redder than the room, S 148 (gap 33)
LOUD_FACE = (250, 120, 60)  # a face far louder than the room, S 194 (gap 79)
TROUSERS = (40, 40, 50)


def _picture(face=LOUD_FACE, room=ROOM, coat=COAT):
    """A 600 x 400 room with one person standing in it; and their mask."""
    rgb = np.empty((400, 600, 3), np.uint8)
    rgb[:] = room
    rgb[100:300, 260:340] = coat
    rgb[300:380, 270:330] = TROUSERS
    rgb[50:100, 280:320] = face
    person = np.zeros((400, 600), bool)
    person[100:380, 260:340] = True
    person[50:100, 280:320] = True
    return rgb, person


GREY_FACE = (120, 110, 100)  # a face greyer than the room, S 42


def _parse(rgb8, side, out_hw):
    """Label by colour: coat and trousers are clothes, the face colours faces."""
    seen = cv2.resize(rgb8, out_hw[::-1], interpolation=cv2.INTER_NEAREST)
    labels = np.zeros(out_hw, np.int64)
    labels[(seen == COAT).all(-1)] = 4
    labels[(seen == TROUSERS).all(-1)] = 6
    for face in (FACE_RGB, LOUD_FACE, GREY_FACE):
        labels[(seen == face).all(-1)] = sm.FACE
    return labels


def _hsv_s(rgb):
    return cv2.cvtColor(np.ascontiguousarray(rgb), cv2.COLOR_RGB2HSV)[..., 1]


def test_a_loud_coat_is_toned_down_and_nothing_else_changes():
    rgb, person = _picture()
    out = sm.saturation_match(rgb, _parse, 0.8)

    coat = (slice(150, 250), slice(280, 320))
    assert _hsv_s(out[coat]).mean() < _hsv_s(rgb[coat]).mean() - 10
    # Colour only: the coat's luminance, in linear light, stays where it was.
    luma = sm.to_linear(out[coat]) @ sm.REC709
    before = sm.to_linear(rgb[coat]) @ sm.REC709
    assert np.abs(luma - before).max() < 0.005
    # The room, beyond the person's feathered edge, byte for byte.
    near = cv2.dilate(person.astype(np.uint8), np.ones((9, 9), np.uint8)) > 0
    assert np.array_equal(out[~near], rgb[~near])
    # Never raises colour anywhere.
    assert (_hsv_s(out).astype(int) <= _hsv_s(rgb).astype(int) + 1).all()


def test_the_same_picture_gives_the_same_output_twice():
    rgb, _ = _picture()
    parse = _parse
    assert np.array_equal(
        sm.saturation_match(rgb, parse, 0.8), sm.saturation_match(rgb, parse, 0.8)
    )


@pytest.mark.parametrize(
    "face, room",
    [
        (FACE_RGB, ROOM),  # a face above the room, but within the allowance
        ((120, 110, 100), ROOM),  # a face greyer than the room
    ],
)
def test_nobody_louder_than_the_room_returns_the_picture_unchanged(face, room):
    rgb, _ = _picture(face=face, room=room)
    out = sm.saturation_match(rgb, _parse, 1.0)
    assert out is rgb


def test_a_loud_coat_with_a_calm_face_is_left_alone():
    """The face decides, never the clothes (idea 269)."""
    rgb, _ = _picture(face=FACE_RGB)
    assert sm.saturation_match(rgb, _parse, 1.0) is rgb


def test_a_picture_with_nobody_in_it_is_unchanged():
    rgb = np.full((300, 400, 3), COAT, np.uint8)
    assert sm.saturation_match(rgb, lambda rgb8, side, hw: np.zeros(hw), 1.0) is rgb


def _measured_person():
    rgb, _ = _picture()
    people = sm.find_people(rgb, _parse)
    assert len(people) == 1
    (room_s,) = sm.room_saturations(rgb, people)
    assert room_s == pytest.approx(_hsv_s(np.array([[ROOM]], np.uint8))[0, 0])
    return people[0], room_s


def test_strength_is_how_much_of_the_cut_is_made():
    person, room_s = _measured_person()
    kept = [sm.colour_kept(person, room_s, s / 100) for s in sm.STRENGTHS]
    assert kept == sorted(kept, reverse=True)
    assert len(set(kept)) == len(kept)
    # The full cut keeps at most 85 % of the colour.
    assert kept[-1] <= sm.MAX_KEPT
    assert sm.colour_kept(person, room_s, 0.0) == 1.0


def test_no_face_is_taken_below_the_floor(monkeypatch):
    """A white room cannot pull a face grey (idea 263's floor, S 53)."""
    person, room_s = _measured_person()
    # No allowance and no cap, so only the floor stops the cut.
    monkeypatch.setattr(sm, "ALLOWANCE", -room_s)
    monkeypatch.setattr(sm, "MAX_KEPT", 1.0)
    k = sm.colour_kept(person, room_s, 1.0)
    assert k < 1.0
    assert sm._median_s(person.face_lin, k) >= sm.FACE_FLOOR - 1


def test_the_room_ring_leaves_other_people_out():
    person = np.zeros((200, 300), bool)
    person[50:150, 100:140] = True
    other = np.zeros_like(person)
    other[50:150, 150:190] = True
    ring = sm._room_ring(person, person | other, 100)
    assert not (ring & person).any()
    assert not (ring & other).any()
    assert ring[100, 95]  # just beside the person
    assert not ring[100, 70]  # beyond a quarter of their height


@pytest.mark.parametrize("room_shows", [False, True])
def test_only_a_room_that_shows_tones_down_a_person_with_transparency(
    monkeypatch, room_shows
):
    """A cut-out person keeps their colour: the pixels round them still have
    one, here black, but nobody sees it. A room that does show counts as in an
    opaque picture. Either way the picture comes back with its transparency."""
    plugin = sm.SaturationMatchPlugin()
    monkeypatch.setattr(plugin, "_parse", _parse)
    rgb, _ = _picture(room=(0, 0, 0))
    drawn = rgb.any(axis=-1)  # _picture's mask is wider than the trousers
    alpha = np.where(drawn | room_shows, 255, 0).astype(np.uint8)
    alpha[:, :8] = 0  # far from the person
    image = Image.fromarray(np.dstack((rgb, alpha)))

    (out,) = plugin.run([image], {"strength": 100})
    (opaque,) = plugin.run([Image.fromarray(rgb)], {"strength": 100})

    assert out.mode == "RGBA"
    assert np.array_equal(np.asarray(out)[..., 3], alpha)
    assert not np.array_equal(np.asarray(opaque), rgb)
    expected = np.asarray(opaque) if room_shows else rgb
    assert np.array_equal(np.asarray(out)[..., :3], expected)


def test_the_plugin_is_offered_with_its_strength_stops():
    plugin = get_image_plugin_manager().get_plugin("saturation_match")
    assert plugin is not None
    (strength,) = plugin.plugin_schema()["parameters"]
    assert strength["enum"] == [25, 50, 80, 100]
    assert strength["default"] == 80
    assert plugin.supports_videos is False


def test_run_reads_the_strength_and_returns_one_picture_each(monkeypatch):
    plugin = sm.SaturationMatchPlugin()
    monkeypatch.setattr(plugin, "_parse", _parse)
    rgb, _ = _picture()
    calm, _ = _picture(face=FACE_RGB)
    images = [Image.fromarray(rgb), Image.fromarray(calm)]
    progress = []

    soft, untouched = plugin.run(
        images, {"strength": 25}, progress_callback=progress.append
    )
    (hard,) = plugin.run(images[:1], {"strength": 100})

    coat = (slice(150, 250), slice(280, 320))
    assert (
        _hsv_s(np.asarray(hard)[coat]).mean()
        < _hsv_s(np.asarray(soft)[coat]).mean()
        < _hsv_s(rgb[coat]).mean()
    )
    assert np.array_equal(np.asarray(untouched), calm)
    assert len(progress) == 2
