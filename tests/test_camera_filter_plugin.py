"""The built-in camera filter: grain, lens fringing, and a flare only from a
light the person gives. No Server: the plugin is run directly."""

import numpy as np
import pytest
from PIL import Image

from pixlstash.image_plugins.registry import get_image_plugin_manager


def _camera_filter():
    plugin = get_image_plugin_manager().get_plugin("camera_filter")
    assert plugin is not None
    return plugin


def _noisy_picture(seed: int = 5) -> Image.Image:
    rng = np.random.default_rng(seed)
    return Image.fromarray((rng.random((90, 160, 3)) * 255).astype(np.uint8))


def test_camera_filter_is_a_still_filter_whose_light_starts_empty():
    plugin = _camera_filter()
    assert (plugin.supports_images, plugin.supports_videos) == (True, False)
    fields = {f["name"]: f for f in plugin.parameter_schema()}
    assert set(fields) == {"light_x", "light_y"}
    assert all(f["type"] == "number" and f["default"] is None for f in fields.values())


def test_camera_filter_gives_the_same_picture_the_same_output():
    plugin = _camera_filter()
    picture = _noisy_picture()
    first, second = plugin.run(
        [picture, picture.copy()], {"light_x": 20, "light_y": 10}
    )
    assert np.array_equal(np.asarray(first), np.asarray(second))
    assert not np.array_equal(np.asarray(first), np.asarray(picture))


def test_camera_filter_draws_one_grain_on_all_frames_of_an_animation():
    """New grain on each frame would flicker. Separate pictures keep their own."""
    plugin = _camera_filter()
    # Equal but for one corner pixel, which the fringing does not spread.
    frames = [Image.new("RGB", (160, 90), (120, 120, 120)) for _ in range(3)]
    for place, frame in enumerate(frames):
        frame.putpixel((0, 0), (place, 0, 0))

    def middles(outputs):
        return [np.asarray(output)[20:70, 40:120] for output in outputs]

    first, *others = middles(plugin.run_animation(frames))
    assert first.std() > 0
    assert all(np.array_equal(first, other) for other in others)

    stills = middles(plugin.run(frames))
    assert np.array_equal(stills[0], first)
    assert not np.array_equal(stills[0], stills[1])


def test_camera_filter_without_a_light_draws_no_flare():
    """Empty fields (as the form sends them) or none at all: grain and fringing
    only. A light brightens the picture around it."""
    plugin = _camera_filter()
    pixels = np.full((90, 160, 3), 100, np.uint8)
    pixels[60:80, 120:150] = 255  # a bright spot, which must not become a light
    grey = Image.fromarray(pixels)
    bare = np.asarray(plugin.run([grey])[0]).astype(float)
    beside_spot = bare[50:58, 110:150]
    assert abs(beside_spot.mean() - 100) < 1
    blank = np.asarray(plugin.run([grey], {"light_x": "", "light_y": None})[0])
    assert np.array_equal(bare, blank)

    lit = np.asarray(plugin.run([grey], {"light_x": 25, "light_y": 20})[0]).astype(
        float
    )
    near_light = (slice(10, 26), slice(32, 48))
    assert lit[near_light].mean() - bare[near_light].mean() > 5


def test_camera_filter_refuses_half_a_light_and_a_non_number():
    plugin = _camera_filter()
    for params in ({"light_x": 40}, {"light_y": 40, "light_x": ""}):
        with pytest.raises(ValueError, match="both across and down"):
            plugin.run([_noisy_picture()], params)
    with pytest.raises(ValueError, match="number of percent"):
        plugin.run([_noisy_picture()], {"light_x": "nan", "light_y": 5})
    with pytest.raises(ValueError, match="within 1000 percent"):
        plugin.run([_noisy_picture()], {"light_x": 1e300, "light_y": 5})


@pytest.mark.filterwarnings("error::RuntimeWarning")
def test_camera_filter_takes_a_light_off_frame_and_a_tiny_picture():
    plugin = _camera_filter()
    picture = _noisy_picture()
    off = np.asarray(plugin.run([picture], {"light_x": -40, "light_y": -30})[0])
    assert not np.array_equal(off, np.asarray(plugin.run([picture])[0]))
    for size in ((1, 1), (5, 1), (1, 5), (3, 3)):
        errors = []
        flat = Image.new("RGB", size, (90, 90, 90))
        out = np.asarray(plugin.run([flat], error_callback=errors.append)[0])
        assert errors == [], (size, errors)
        assert out.shape == (size[1], size[0], 3)
        assert abs(out.astype(float).mean() - 90) < 20


def test_camera_filter_grain_is_seeded_by_the_pixels_and_strongest_in_mid_tones():
    plugin = _camera_filter()

    def grain_of(level: int, touched: bool = False) -> np.ndarray:
        pixels = np.full((90, 160, 3), level, np.uint8)
        if touched:
            pixels[0, 0] = level + 1
        return np.asarray(plugin.run([Image.fromarray(pixels)])[0]) - float(level)

    mid, dark = grain_of(128), grain_of(12)
    assert mid.std() > 1.5 * dark.std()
    # One pixel changed in a corner: other grain everywhere, so the seed is the
    # pixels. Compared far from that corner, where the pixel itself reaches not.
    far = (slice(30, 90), slice(60, 160))
    assert not np.array_equal(grain_of(128)[far], grain_of(128, touched=True)[far])


def test_camera_filter_parts_red_and_blue_towards_the_edges():
    """Red is drawn larger and blue smaller about the centre: a white line near
    the right edge lands further right in red than in blue, ~2 px per corner."""
    plugin = _camera_filter()
    pixels = np.zeros((100, 200, 3), np.uint8)
    pixels[:, 185:187] = 255
    out = np.asarray(plugin.run([Image.fromarray(pixels)])[0]).astype(float)
    band = out[40:60, 160:200]
    columns = np.arange(160, 200)

    def centre(channel: int) -> float:
        weight = band[..., channel].sum(0)
        return float((weight * columns).sum() / weight.sum())

    assert 2.5 < centre(0) - centre(2) < 4.5
