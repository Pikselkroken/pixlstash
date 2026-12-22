"""The skin-detail routes: a person's layers and sets, previews and the face map.

The face landmarks are the synthetic canonical face from ``test_skin_detail`` (InsightFace is not loaded). The
freckle map maker and the blemish placement are replaced by fakes, set on the real module, so each test reads its
own fixed records; ``test_skin_detail_build`` tests the real ones.
"""

import gc
import json
import os
import tempfile
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from pixlstash.db_models import Character, Face, Picture, PictureSetMember
from pixlstash.db_models.skin_detail_render import SkinDetailRender
from pixlstash.db_models.skin_detail import SkinDetailApplied, SkinDetailLayer
from pixlstash.image_plugins.service import import_derived_outputs
from pixlstash.server import Server
from pixlstash.services import skin_detail_service as S
from pixlstash.skin_detail import apply as A
from pixlstash.skin_detail import build as B
from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail import layers as L
from pixlstash.skin_detail.colour import HairFinderError, NoSkinLightError
from pixlstash.skin_detail.layers import FRECKLE_RANGES, default_rule
from tests.utils import (
    API_PREFIX,
    bearer_client,
    mint_read_token,
    seeded_freckle_maps,
    synthetic_face_landmarks,
    synthetic_face_picture,
)

BOX = [60.0, 40.0, 360.0, 380.0]


def _fakes():
    """Fake functions standing in for the map maker and the blemish placement, keyed by (module, name)."""

    lab, ext = seeded_freckle_maps()

    def freckle_maps(seed):
        fields = dict(
            amount=0.24,
            nose=0.3,
            seeds=dict(nose=1, face=2, face_thin=3, map_thin=4),
            map=dict(master_blur_map_px=1.4),
            # the two-ended sliders' default ends, as the real builder gives a new layer
            **{k: list(lim[2]) for k, lim in FRECKLE_RANGES.items()},
        )
        return lab, ext, fields

    def place_blemishes(seed, count, avoid):
        return [
            dict(
                id=f"b{i}{seed % 97}",
                kind="faded",
                seed=seed + i,
                u=300.0 + 3 * i,
                v=400.0,
                d_mm=1.2,
            )
            for i in range(count)
        ]

    return {
        (B, "freckle_maps"): freckle_maps,
        (B, "place_blemishes"): place_blemishes,
    }


@pytest.fixture(scope="module")
def env():
    mp = pytest.MonkeyPatch()
    mp.setattr(
        S, "face_landmarks", lambda bgr, face_id, bbox: synthetic_face_landmarks()
    )
    for (module, name), fake in _fakes().items():
        mp.setattr(module, name, fake)
    # The face parser is a 53 MB download; the synthetic picture has no hair for it to find.
    mp.setattr(
        A, "parse_hair", lambda img, face, classes: np.zeros(img.shape[:2], bool)
    )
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

            image_root = server.vault.image_root
            fitted = G.fit_face(
                synthetic_face_landmarks().lm68, synthetic_face_landmarks().lm106, None
            )
            img = synthetic_face_picture(fitted)
            rel = os.path.join("skin_test", "picture.png")
            os.makedirs(os.path.dirname(os.path.join(image_root, rel)), exist_ok=True)
            cv2.imwrite(os.path.join(image_root, rel), img)

            def seed_rows(session):
                ids = {}
                for name in ("Alder", "Birch"):
                    c = Character(name=name)
                    session.add(c)
                    session.flush()
                    ids[name] = c.id
                pic = Picture(
                    file_path=rel.replace(os.sep, "/"), deleted=False, score=5
                )
                session.add(pic)
                session.flush()
                ids["picture"] = pic.id
                session.add(
                    Face(
                        picture_id=pic.id,
                        face_index=0,
                        character_id=ids["Alder"],
                        bbox=BOX,
                    )
                )
                session.add(
                    Face(
                        picture_id=pic.id,
                        face_index=1,
                        character_id=ids["Birch"],
                        bbox=BOX,
                    )
                )
                session.commit()
                return ids

            ids = server.vault.db.run_task(seed_rows)
            yield SimpleNamespace(
                client=client,
                server=server,
                temp_dir=temp_dir,
                image_root=image_root,
                **ids,
            )
        finally:
            server.close()
            mp.undo()
            gc.collect()


def _url(cid, tail=""):
    return f"{API_PREFIX}/characters/{cid}/skin-detail{tail}"


def _make_set(env, cid, name="Everyday", **extra):
    r = env.client.post(_url(cid, "/sets"), json={"name": name, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def _make_moles(env, cid, picture_id, points=((250, 200),), d_px=8.0):
    body = {
        "kind": "moles",
        "picture_id": picture_id,
        "moles": [{"x": x, "y": y, "d_px": d_px} for x, y in points],
    }
    r = env.client.post(_url(cid, "/layers"), json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _freckle(env, cid, set_id=None):
    body = {"kind": "freckles"}
    if set_id is not None:
        body["set_id"] = set_id
    r = env.client.post(_url(cid, "/layers"), json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _map_file(env, layer_id):
    def fetch(session):
        return session.get(SkinDetailLayer, layer_id).map_file

    return env.server.vault.db.run_task(fetch)


def test_a_new_person_has_the_limits_and_nothing_saved(env):
    r = env.client.get(_url(env.Alder))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["layers"] == [] and body["sets"] == []
    assert body["limits"]["strength"]["moles"] == [0.4, 0.85, 0.5]
    assert body["limits"]["max_moles"] == 3 and body["limits"]["max_blemishes"] == 40
    assert body["limits"]["blemish_count"] == [0, 40, 3]
    assert body["limits"]["freckles"]["colour"] == [0.0, 2.5, 0.6]


def test_a_set_takes_the_next_colour_and_can_copy_another(env):
    first = _make_set(env, env.Alder, "Everyday")
    assert first["colour"] == 0 and first["layers"] == []
    second = _make_set(env, env.Alder, "Evening")
    assert second["colour"] == 1
    copy = _make_set(env, env.Alder, "Copy", copy_of=first["id"])
    assert copy["id"] not in (first["id"], second["id"])


def test_moles_from_picture_points_are_fitted_and_named(env):
    layer = _make_moles(env, env.Alder, env.picture, points=((250, 200), (300, 260)))
    assert layer["kind"] == "moles" and layer["set_ids"] == []
    assert len(layer["moles"]) == 2
    for mole in layer["moles"]:
        assert mole["d_mm"] > 0
        assert isinstance(mole["part"], str)
    # A mole layer is stored in map coordinates, so a second read gives the same records.
    again = next(
        x
        for x in env.client.get(_url(env.Alder)).json()["layers"]
        if x["id"] == layer["id"]
    )
    assert [m["id"] for m in again["moles"]] == [m["id"] for m in layer["moles"]]


def test_more_than_three_moles_is_refused_by_the_core_limit(env):
    body = {
        "kind": "moles",
        "picture_id": env.picture,
        "moles": [{"x": 250, "y": 200 + 10 * i, "d_px": 8} for i in range(4)],
    }
    r = env.client.post(_url(env.Alder, "/layers"), json=body)
    assert r.status_code == 422, r.text


def test_a_mole_placed_off_the_face_is_refused(env):
    body = {
        "kind": "moles",
        "picture_id": env.picture,
        "moles": [{"x": 2, "y": 2, "d_px": 8}],
    }
    r = env.client.post(_url(env.Alder, "/layers"), json=body)
    assert r.status_code == 422, r.text


def test_a_set_cannot_take_another_persons_layer(env):
    birch_layer = _make_moles(env, env.Birch, env.picture)
    alder_set = _make_set(env, env.Alder, "Mine")
    r = env.client.patch(
        _url(env.Alder, f"/sets/{alder_set['id']}"),
        json={"layers": [{"layer_id": birch_layer["id"], "strength": 0.5}]},
    )
    assert r.status_code == 422, r.text
    # Nothing was written: the set is still empty.
    assert env.client.get(_url(env.Alder)).json()["sets"][0]["layers"] == []


def test_another_persons_set_is_a_404_on_every_route(env):
    birch_set = _make_set(env, env.Birch, "Theirs")
    sid = birch_set["id"]
    assert (
        env.client.patch(
            _url(env.Alder, f"/sets/{sid}"), json={"name": "x"}
        ).status_code
        == 404
    )
    r = env.client.delete(_url(env.Alder, f"/sets/{sid}"))
    assert r.status_code == 404
    body = {"kind": "blemishes", "set_id": sid}
    assert env.client.post(_url(env.Alder, "/layers"), json=body).status_code == 404


def test_another_persons_layer_is_a_404_on_every_layer_route(env):
    birch_layer = _make_moles(env, env.Birch, env.picture)
    lid = birch_layer["id"]
    assert (
        env.client.patch(
            _url(env.Alder, f"/layers/{lid}"), json={"name": "x"}
        ).status_code
        == 404
    )
    assert (
        env.client.post(_url(env.Alder, f"/layers/{lid}/copy"), json={}).status_code
        == 404
    )
    r = env.client.delete(_url(env.Alder, f"/layers/{lid}"))
    assert r.status_code == 404


def test_strength_is_checked_against_the_kind_range(env):
    moles = _make_moles(env, env.Alder, env.picture)
    mine = _make_set(env, env.Alder, "Strength")
    too_strong = {"layers": [{"layer_id": moles["id"], "strength": 0.9}]}
    assert (
        env.client.patch(
            _url(env.Alder, f"/sets/{mine['id']}"), json=too_strong
        ).status_code
        == 422
    )
    ok = {"layers": [{"layer_id": moles["id"], "strength": 0.5}]}
    r = env.client.patch(_url(env.Alder, f"/sets/{mine['id']}"), json=ok)
    assert r.status_code == 200, r.text
    assert r.json()["layers"] == [{"layer_id": moles["id"], "strength": 0.5}]


def test_a_freckle_layer_is_made_at_once_from_no_picture_and_filed_in_its_set(env):
    set_row = _make_set(env, env.Alder, "Freckled")
    lid = _freckle(env, env.Alder, set_id=set_row["id"])
    rel = _map_file(env, lid)
    assert rel and os.path.isfile(os.path.join(env.image_root, rel))
    assert rel.startswith(os.path.join("skin_detail", str(env.Alder)))
    layers = env.client.get(_url(env.Alder)).json()["layers"]
    freckle = next(x for x in layers if x["id"] == lid)
    assert freckle["kind"] == "freckles" and freckle["set_ids"] == [set_row["id"]]


def test_a_freckle_layer_saved_before_the_new_dials_shows_them_at_0_and_saves_them(env):
    # Stored the way a freckle layer was saved before size, uneven and colour existed.
    lid = _freckle(env, env.Birch)

    def stored(session):
        return json.loads(session.get(SkinDetailLayer, lid).layer_json)

    def make_old(session):
        row = session.get(SkinDetailLayer, lid)
        layer = json.loads(row.layer_json)
        for k in ("dials", "centre", "hairline", "measured"):
            del layer["draw"][k]
        for k in (
            "size",
            "uneven",
            "colour",
            "paler",
            "edges",
            "sizes_mm",
            "darkness",
            "colours",
        ):
            layer.pop(k, None)
        row.layer_json = json.dumps(layer)
        session.add(row)
        session.commit()

    env.server.vault.db.run_task(make_old)
    assert "dials" not in env.server.vault.db.run_task(stored)["draw"]
    view = next(
        x for x in env.client.get(_url(env.Birch)).json()["layers"] if x["id"] == lid
    )
    assert (view["size"], view["uneven"], view["colour"]) == (0.0, 0.0, 0.0)
    # The colour slider's mark, one swatch per 0.01 step to the Colour range's top (2.5), even for a layer saved
    # before the dials.
    assert len(view["colour_swatches"]) == 251
    r = env.client.patch(
        _url(env.Birch, f"/layers/{lid}"), json={"colour": 0.8, "size": 0.4}
    )
    assert r.status_code == 200, r.text
    assert (r.json()["colour"], r.json()["size"], r.json()["uneven"]) == (0.8, 0.4, 0.0)
    layer = env.server.vault.db.run_task(stored)
    assert layer["colour"] == 0.8
    for k in ("dials", "centre", "hairline"):
        assert layer["draw"][k] == default_rule("freckles")[k]
    for bad in ({"colour": 2.6}, {"uneven": -0.1}):
        r = env.client.patch(_url(env.Birch, f"/layers/{lid}"), json=bad)
        assert r.status_code == 422, (bad, r.text)
    moles = _make_moles(env, env.Birch, env.picture)
    r = env.client.patch(_url(env.Birch, f"/layers/{moles['id']}"), json={"size": 0.5})
    assert r.status_code == 422, r.text


def test_every_freckle_preset_saves_as_given(env):
    limits = env.client.get(_url(env.Birch)).json()["limits"]
    presets = limits["freckle_presets"]
    assert list(presets) == ["subtle", "medium", "full"]
    lid = _freckle(env, env.Birch)
    for name, values in presets.items():
        r = env.client.patch(_url(env.Birch, f"/layers/{lid}"), json=values)
        assert r.status_code == 200, (name, r.text)
        view = next(
            x
            for x in env.client.get(_url(env.Birch)).json()["layers"]
            if x["id"] == lid
        )
        assert {k: view[k] for k in values} == values, name


def test_a_freckle_layer_takes_the_paler_and_edges_dials(env):
    lid = _freckle(env, env.Birch)
    limits = env.client.get(_url(env.Birch)).json()["limits"]["freckles"]
    assert limits["paler"] == [0.0, 1.0, 0.0] and limits["edges"] == [0.0, 1.0, 0.4]
    r = env.client.patch(
        _url(env.Birch, f"/layers/{lid}"), json={"paler": 0.6, "edges": 0.2}
    )
    assert r.status_code == 200, r.text
    view = next(
        x for x in env.client.get(_url(env.Birch)).json()["layers"] if x["id"] == lid
    )
    assert (view["paler"], view["edges"]) == (0.6, 0.2)
    for bad in ({"paler": 1.2}, {"edges": -0.1}):
        r = env.client.patch(_url(env.Birch, f"/layers/{lid}"), json=bad)
        assert r.status_code == 422, (bad, r.text)


def test_a_freckle_layer_takes_two_ended_size_darkness_and_colour(env):
    lid = _freckle(env, env.Birch)
    limits = env.client.get(_url(env.Birch)).json()["limits"]["freckles"]
    assert limits["sizes_mm"] == [0.2, 5.0, [0.31, 1.15]]  # Subtle's ends

    def view():
        return next(
            x
            for x in env.client.get(_url(env.Birch)).json()["layers"]
            if x["id"] == lid
        )

    assert view()["sizes_mm"] == [0.31, 1.15]  # a new layer starts at Subtle
    ends = {"sizes_mm": [0.4, 3.0], "darkness": [0.05, 0.3], "colours": [0.2, 0.7]}
    r = env.client.patch(_url(env.Birch, f"/layers/{lid}"), json=ends)
    assert r.status_code == 200, r.text
    assert {k: view()[k] for k in ends} == ends
    for bad in ({"sizes_mm": [2.0, 1.0]}, {"darkness": [0.0, 0.9]}, {"colours": [0.1]}):
        r = env.client.patch(_url(env.Birch, f"/layers/{lid}"), json=bad)
        assert r.status_code == 422, (bad, r.text)


def _map_files(env, cid):
    folder = os.path.join(env.image_root, "skin_detail", str(cid))
    return set(os.listdir(folder)) if os.path.isdir(folder) else set()


def test_a_freckle_layer_that_cannot_be_saved_leaves_no_map_file(env):
    # The map is written before the row; a set of another person refuses the row, and the file must go too.
    other = _make_set(env, env.Birch, "Not Alder's")
    before = _map_files(env, env.Alder)
    r = env.client.post(
        _url(env.Alder, "/layers"), json={"kind": "freckles", "set_id": other["id"]}
    )
    assert r.status_code == 404, r.text
    assert _map_files(env, env.Alder) == before


def test_a_freckle_map_that_cannot_be_made_says_why_in_plain_words(env, monkeypatch):
    def refuse(seed):
        raise ValueError("seed must be a whole number, 0 or more")

    monkeypatch.setattr(B, "freckle_maps", refuse)
    before = _map_files(env, env.Alder)
    r = env.client.post(_url(env.Alder, "/layers"), json={"kind": "freckles"})
    assert r.status_code == 422, r.text
    assert "seed must be a whole number" in r.text
    assert _map_files(env, env.Alder) == before


def test_copying_a_freckle_layer_copies_its_file(env):
    lid = _freckle(env, env.Birch)
    src = _map_file(env, lid)
    r = env.client.post(_url(env.Birch, f"/layers/{lid}/copy"), json={"name": "Copy"})
    assert r.status_code == 201, r.text
    new_id = r.json()["id"]
    dest = _map_file(env, new_id)
    assert dest != src
    assert os.path.isfile(os.path.join(env.image_root, src))
    assert os.path.isfile(os.path.join(env.image_root, dest))


def test_copy_into_a_set_moves_its_reference_at_the_same_strength(env):
    lid = _freckle(env, env.Birch)
    mine = _make_set(env, env.Birch, "Swap")
    env.client.patch(
        _url(env.Birch, f"/sets/{mine['id']}"),
        json={"layers": [{"layer_id": lid, "strength": 0.6}]},
    )
    r = env.client.post(
        _url(env.Birch, f"/layers/{lid}/copy"), json={"replace_in_set": mine["id"]}
    )
    assert r.status_code == 201, r.text
    members = env.client.get(_url(env.Birch)).json()["sets"]
    swapped = next(s for s in members if s["id"] == mine["id"])
    assert swapped["layers"] == [{"layer_id": r.json()["id"], "strength": 0.6}]


def test_deleting_a_layer_deletes_its_map_file(env):
    lid = _freckle(env, env.Birch)
    rel = _map_file(env, lid)
    path = os.path.join(env.image_root, rel)
    assert os.path.isfile(path)
    r = env.client.delete(_url(env.Birch, f"/layers/{lid}"))
    assert r.status_code == 204, r.text
    assert not os.path.exists(path)


def test_deleting_a_set_keeps_layers_used_elsewhere(env):
    shared = _make_moles(env, env.Alder, env.picture)
    only_here = _make_moles(env, env.Alder, env.picture, points=((280, 230),))
    a = _make_set(env, env.Alder, "A")
    b = _make_set(env, env.Alder, "B")
    env.client.patch(
        _url(env.Alder, f"/sets/{a['id']}"),
        json={
            "layers": [
                {"layer_id": shared["id"], "strength": 0.5},
                {"layer_id": only_here["id"], "strength": 0.5},
            ]
        },
    )
    env.client.patch(
        _url(env.Alder, f"/sets/{b['id']}"),
        json={"layers": [{"layer_id": shared["id"], "strength": 0.5}]},
    )
    r = env.client.delete(_url(env.Alder, f"/sets/{a['id']}?delete_layers=true"))
    assert r.status_code == 200, r.text
    assert r.json()["deleted_layers"] == [only_here["id"]]
    remaining = {x["id"] for x in env.client.get(_url(env.Alder)).json()["layers"]}
    assert shared["id"] in remaining
    assert only_here["id"] not in remaining


def test_a_character_delete_removes_its_map_folder(env):
    def make(session):
        c = Character(name="Doomed")
        session.add(c)
        session.flush()
        session.add(
            Face(picture_id=env.picture, face_index=7, character_id=c.id, bbox=BOX)
        )
        session.commit()
        return c.id

    doomed = env.server.vault.db.run_task(make)
    lid = _freckle(env, doomed)
    folder = os.path.join(env.image_root, "skin_detail", str(doomed))
    assert os.path.isdir(folder)
    r = env.client.delete(f"{API_PREFIX}/characters/{doomed}")
    assert r.status_code == 200, r.text
    assert not os.path.exists(folder)

    def gone(session):
        return session.exec(
            select(SkinDetailLayer).where(SkinDetailLayer.id == lid)
        ).first()

    assert env.server.vault.db.run_task(gone) is None


def test_a_preview_is_a_jpeg_and_saves_nothing(env):
    layer = _make_moles(env, env.Alder, env.picture)
    mine = _make_set(env, env.Alder, "Preview")
    env.client.patch(
        _url(env.Alder, f"/sets/{mine['id']}"),
        json={"layers": [{"layer_id": layer["id"], "strength": 0.5}]},
    )
    before = len(env.client.get(_url(env.Alder)).json()["layers"])
    r = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/preview",
        json={"people": {str(env.Alder): {"set_id": mine["id"]}}},
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["x-skin-detail-drawn"] in {"0", "1"}
    assert r.headers["x-content-type-options"] == "nosniff"
    decoded = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None and decoded.shape[:2] == (420, 420)
    assert len(env.client.get(_url(env.Alder)).json()["layers"]) == before


def test_a_preview_names_a_set_the_person_does_not_have(env):
    birch_set = _make_set(env, env.Birch, "Other")
    r = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/preview",
        json={"people": {str(env.Alder): {"set_id": birch_set["id"]}}},
    )
    assert r.status_code == 422, r.text


def _preview(env, cid, choice):
    return env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/preview",
        json={"people": {str(cid): choice}},
    )


def test_a_preview_draws_a_layers_unsaved_settings_and_saves_none(env):
    layer = _make_moles(env, env.Alder, env.picture)
    mine = _make_set(env, env.Alder, "Drafts")
    env.client.patch(
        _url(env.Alder, f"/sets/{mine['id']}"),
        json={"layers": [{"layer_id": layer["id"], "strength": 0.6}]},
    )
    lid = str(layer["id"])
    saved = _preview(env, env.Alder, {"set_id": mine["id"]})
    m = layer["moles"][0]
    big = {"u": m["u"], "v": m["v"], "d_mm": 8.0}
    drafted = _preview(
        env, env.Alder, {"set_id": mine["id"], "layers": {lid: {"moles": [big]}}}
    )
    assert saved.status_code == 200 and drafted.status_code == 200, drafted.text
    assert drafted.content != saved.content
    after = next(
        x
        for x in env.client.get(_url(env.Alder)).json()["layers"]
        if x["id"] == layer["id"]
    )
    assert after["moles"] == layer["moles"]
    # A setting the kind does not have, a size past the core's limit and a layer outside the set are refused.
    for drafts in (
        {lid: {"amount": 0.5}},
        {lid: {"moles": [dict(big, d_mm=25.0)]}},
        {"999999": {"moles": [big]}},
    ):
        r = _preview(env, env.Alder, {"set_id": mine["id"], "layers": drafts})
        assert r.status_code == 422, (drafts, r.text)


def test_a_hidden_layer_is_left_out_of_the_preview(env):
    layer = _make_moles(env, env.Alder, env.picture)
    mine = _make_set(env, env.Alder, "Eye")
    env.client.patch(
        _url(env.Alder, f"/sets/{mine['id']}"),
        json={"layers": [{"layer_id": layer["id"], "strength": 0.6}]},
    )
    lid = str(layer["id"])
    shown = _preview(env, env.Alder, {"set_id": mine["id"]})
    hidden = _preview(env, env.Alder, {"set_id": mine["id"], "hidden": [lid]})
    assert shown.status_code == 200 and hidden.status_code == 200, hidden.text
    assert shown.headers["x-skin-detail-drawn"] == "1"
    assert hidden.headers["x-skin-detail-drawn"] == "0"
    _, bgr = S.picture_bgr(env.server, env.picture)
    ok, untouched = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
    assert ok and hidden.content == untouched.tobytes()
    assert shown.content != hidden.content
    r = _preview(env, env.Alder, {"set_id": mine["id"], "hidden": ["999999"]})
    assert r.status_code == 422, r.text


def test_the_picture_is_read_again_when_its_file_changes(env):
    """The preview keeps the picture it read, until the file's size or time changes."""
    _, first = S.picture_bgr(env.server, env.picture)
    _, again = S.picture_bgr(env.server, env.picture)
    assert again is first
    path = os.path.join(env.image_root, "skin_test", "picture.png")
    original = first.copy()
    changed = original.copy()
    changed[0, 0] = 255 - changed[0, 0]
    try:
        cv2.imwrite(path, changed)
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        _, after = S.picture_bgr(env.server, env.picture)
        assert np.array_equal(after, changed)
    finally:
        cv2.imwrite(path, original)
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2 * 10**9))
    _, restored = S.picture_bgr(env.server, env.picture)
    assert np.array_equal(restored, original)


def test_a_picture_stored_outside_the_library_is_not_read(env, tmp_path):
    outside = str(tmp_path / "outside.png")
    cv2.imwrite(outside, np.zeros((8, 8, 3), np.uint8))

    def add(session):
        pic = Picture(file_path=outside, deleted=False)
        session.add(pic)
        session.commit()
        return pic.id

    def remove(session):
        session.delete(session.get(Picture, pid))
        session.commit()

    pid = env.server.vault.db.run_task(add)
    try:
        r = env.client.post(f"{API_PREFIX}/pictures/{pid}/skin-detail/preview", json={})
        assert r.status_code == 422, r.headers["content-type"]
    finally:
        env.server.vault.db.run_task(remove)
    r = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/preview", json={}
    )
    assert r.status_code == 200, r.text


def test_an_empty_mole_layer_is_made_for_its_editor_and_previews(env):
    # Add layer opens a new mole layer's editor at once, so the layer starts with no moles and no picture.
    mine = _make_set(env, env.Alder, "Empty moles")
    r = env.client.post(
        _url(env.Alder, "/layers"),
        json={"kind": "moles", "moles": [], "set_id": mine["id"]},
    )
    assert r.status_code == 201, r.text
    assert r.json()["moles"] == [] and r.json()["set_ids"] == [mine["id"]]
    assert _preview(env, env.Alder, {"set_id": mine["id"]}).status_code == 200


def test_a_previewed_blemish_count_is_placed_as_a_save_places_it(env, monkeypatch):
    moles = _make_moles(env, env.Alder, env.picture)["moles"]
    r = env.client.post(
        _url(env.Alder, "/layers"), json={"kind": "blemishes", "count": 2, "seed": 41}
    )
    assert r.status_code == 201, r.text
    blem = r.json()
    mine = _make_set(env, env.Alder, "Blemish drafts")
    env.client.patch(
        _url(env.Alder, f"/sets/{mine['id']}"),
        json={"layers": [{"layer_id": blem["id"], "strength": 1.0}]},
    )
    seen = []
    real = B.place_blemishes

    def place(seed, count, avoid):
        seen.append((seed, count, avoid))
        return real(seed, count, avoid)

    monkeypatch.setattr(B, "place_blemishes", place)
    r = _preview(
        env,
        env.Alder,
        {"set_id": mine["id"], "layers": {str(blem["id"]): {"count": 5}}},
    )
    assert r.status_code == 200, r.text
    seed, count, avoid = seen[-1]
    assert (seed, count) == (41, 5)
    assert {(m["u"], m["v"]) for m in moles} <= {(m["u"], m["v"]) for m in avoid}


def test_blemish_size_previews_and_saves_without_moving_marks(env, monkeypatch):
    # Put the fake marks on visible cheek skin, clear of the eye.
    place = B.place_blemishes

    def on_cheek(seed, count, avoid):
        marks = place(seed, count, avoid)
        marks[0].update(u=float(G.UV_PX[205, 0]), v=float(G.UV_PX[205, 1]), d_mm=3.4)
        return marks

    monkeypatch.setattr(B, "place_blemishes", on_cheek)
    mine = _make_set(env, env.Birch, "Large blemishes")
    layer = env.client.post(
        _url(env.Birch, "/layers"),
        json={"kind": "blemishes", "set_id": mine["id"], "count": 40, "seed": 7},
    ).json()
    assert layer["size_scale"] == 1 and len(layer["blemishes"]) == 40

    def unexpected_placement(*args, **kwargs):
        pytest.fail("Resizing a layer must keep its saved placements")

    monkeypatch.setattr(B, "place_blemishes", unexpected_placement)
    lid = layer["id"]
    choice = {"set_id": mine["id"]}
    before = _preview(env, env.Birch, choice)
    draft = {"size_scale": 1.75, "count": 40}
    preview = _preview(env, env.Birch, dict(choice, layers={str(lid): draft}))
    assert before.status_code == preview.status_code == 200
    assert preview.content != before.content
    url = _url(env.Birch, f"/layers/{lid}")
    assert env.client.patch(url, json={"size_scale": 2}).status_code == 422
    saved = env.client.patch(url, json=draft).json()
    assert saved["size_scale"] == 1.75 and saved["blemishes"] == layer["blemishes"]
    assert _preview(env, env.Birch, choice).content == preview.content


def test_the_blemish_light_angle_is_served_saved_and_previewed(env):
    """A new blemish layer has the light rule at the default angle; one stored before the rule shows none and
    takes today's rule when its angle is saved. Angles past the limits and on other kinds are refused."""
    assert env.client.get(_url(env.Birch)).json()["limits"]["blemishes"] == {
        "light_angle": [0.0, 40.0, 20.0],
        "size_scale": [1.0, 1.75, 1.0],
    }
    r = env.client.post(
        _url(env.Birch, "/layers"), json={"kind": "blemishes", "count": 2, "seed": 7}
    )
    assert r.status_code == 201, r.text
    lid = r.json()["id"]
    assert r.json()["light_angle"] == 20.0

    def stored(session):
        return json.loads(session.get(SkinDetailLayer, lid).layer_json)

    def make_old(session):
        row = session.get(SkinDetailLayer, lid)
        layer = json.loads(row.layer_json)
        del layer["draw"]["light"]
        row.layer_json = json.dumps(layer)
        session.add(row)
        session.commit()

    env.server.vault.db.run_task(make_old)
    view = next(
        x for x in env.client.get(_url(env.Birch)).json()["layers"] if x["id"] == lid
    )
    assert view["light_angle"] is None
    r = env.client.patch(
        _url(env.Birch, f"/layers/{lid}"), json={"light_angle": 8, "count": 2}
    )
    assert r.status_code == 200, r.text
    assert r.json()["light_angle"] == 8.0
    assert env.server.vault.db.run_task(stored)["draw"]["light"] == dict(
        default_rule("blemishes")["light"], lift_deg=8.0
    )
    for bad in (-1, 40.5):
        r = env.client.patch(
            _url(env.Birch, f"/layers/{lid}"), json={"light_angle": bad}
        )
        assert r.status_code == 422, (bad, r.text)
    moles = _make_moles(env, env.Birch, env.picture)
    r = env.client.patch(
        _url(env.Birch, f"/layers/{moles['id']}"), json={"light_angle": 10}
    )
    assert r.status_code == 422, r.text
    mine = _make_set(env, env.Birch, "Lit blemishes")
    env.client.patch(
        _url(env.Birch, f"/sets/{mine['id']}"),
        json={"layers": [{"layer_id": lid, "strength": 1.0}]},
    )
    ok = _preview(
        env,
        env.Birch,
        {"set_id": mine["id"], "layers": {str(lid): {"light_angle": 30}}},
    )
    assert ok.status_code == 200, ok.text
    far = _preview(
        env,
        env.Birch,
        {"set_id": mine["id"], "layers": {str(lid): {"light_angle": 50}}},
    )
    assert far.status_code == 422, far.text
    assert env.server.vault.db.run_task(stored)["draw"]["light"]["lift_deg"] == 8.0


def test_unusable_mole_numbers_names_and_colours_are_refused_in_plain_words(env):
    r = env.client.post(
        _url(env.Alder, "/layers"),
        json={
            "kind": "moles",
            "picture_id": env.picture,
            "moles": [{"x": None, "y": 200, "d_px": 8}],
        },
    )
    assert r.status_code == 422, r.text
    assert "not usable" in r.text
    r = env.client.post(
        _url(env.Alder, "/sets"), json={"name": "Big", "colour": 10**30}
    )
    assert r.status_code == 422, r.text
    mine = _make_set(env, env.Alder, "Named")
    r = env.client.patch(_url(env.Alder, f"/sets/{mine['id']}"), json={"name": "   "})
    assert r.status_code == 422, r.text
    layer = _make_moles(env, env.Alder, env.picture)
    r = env.client.patch(_url(env.Alder, f"/layers/{layer['id']}"), json={"name": "  "})
    assert r.status_code == 422, r.text
    # In range, they still save.
    r = env.client.patch(
        _url(env.Alder, f"/sets/{mine['id']}"), json={"name": " Renamed ", "colour": 7}
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Renamed" and r.json()["colour"] == 7


def test_the_face_map_round_trips_a_point(env):
    r = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/face-map",
        json={"character_id": env.Alder, "to_map": [{"x": 250, "y": 200, "d_px": 8}]},
    )
    assert r.status_code == 200, r.text
    uv = r.json()["to_map"][0]
    back = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/face-map",
        json={
            "character_id": env.Alder,
            "to_picture": [{"u": uv["u"], "v": uv["v"], "d_mm": uv["d_mm"]}],
        },
    )
    assert back.status_code == 200, back.text
    point = back.json()["to_picture"][0]
    assert abs(point["x"] - 250) < 3 and abs(point["y"] - 200) < 3


def test_a_read_token_reads_only_its_own_person(env):
    token = mint_read_token(
        env.client, "alder only", resource_type="character", resource_id=env.Alder
    )
    scoped = bearer_client(env.server, token)
    assert scoped.get(_url(env.Alder)).status_code == 200
    assert scoped.get(_url(env.Birch)).status_code == 403


def test_a_read_token_cannot_write_skin_detail(env):
    token = mint_read_token(
        env.client, "alder read", resource_type="character", resource_id=env.Alder
    )
    scoped = bearer_client(env.server, token)
    assert (
        scoped.post(_url(env.Alder, "/sets"), json={"name": "Nope"}).status_code == 403
    )


def test_the_snapshot_copies_and_removes_the_map_folder(env, tmp_path):
    from pixlstash.services import snapshot_service as SN

    src_root = tmp_path / "vault"
    (src_root / "skin_detail" / "3").mkdir(parents=True)
    (src_root / "skin_detail" / "3" / "a.npz").write_bytes(b"map")
    dest_rel = os.path.join("snapshots", "x", "one.skin_detail")
    SN._copy_skin_detail_maps(str(src_root), dest_rel)
    assert (src_root / dest_rel / "3" / "a.npz").read_bytes() == b"map"
    # A map is never rewritten, so the snapshot links it rather than paying for a second copy.
    assert os.path.samefile(
        src_root / "skin_detail" / "3" / "a.npz", src_root / dest_rel / "3" / "a.npz"
    )
    SN._remove_snapshot_maps(str(src_root), dest_rel)
    assert not (src_root / dest_rel).exists()
    # A vault with no maps copies nothing and does not fail.
    SN._copy_skin_detail_maps(str(tmp_path / "empty"), dest_rel)
    assert not (tmp_path / "empty" / dest_rel).exists()


def test_the_derived_map_folder_of_a_snapshot_is_next_to_its_manifest():
    from pixlstash.services.snapshot_service import SnapshotService

    assert (
        SnapshotService._skin_detail_relative_path(
            "snapshots/2026/12/07/u.manifest.json"
        )
        == "snapshots/2026/12/07/u.skin_detail"
    )


def test_a_full_restore_brings_back_maps_deleted_after_the_snapshot(tmp_path):
    from pixlstash.services.snapshot_service import restore_skin_detail_maps

    root = tmp_path / "vault"
    manifest = "snapshots/u.manifest.json"
    kept = root / "snapshots" / "u.skin_detail" / "3"
    kept.mkdir(parents=True)
    (kept / "gone.npz").write_bytes(b"old map")
    (kept / "live.npz").write_bytes(b"snapshot copy")
    live = root / "skin_detail" / "3"
    live.mkdir(parents=True)
    (live / "live.npz").write_bytes(b"live map")
    (live / "newer.npz").write_bytes(b"made after")

    assert restore_skin_detail_maps(str(root), manifest) == 1
    # The deleted map is back; a live file is never overwritten or removed.
    assert (live / "gone.npz").read_bytes() == b"old map"
    assert (live / "live.npz").read_bytes() == b"live map"
    assert (live / "newer.npz").read_bytes() == b"made after"
    # A snapshot taken before any map existed restores nothing.
    assert restore_skin_detail_maps(str(root), "snapshots/none.manifest.json") == 0


def test_a_restore_never_writes_through_a_link_in_the_live_folder(tmp_path):
    from pixlstash.services.snapshot_service import restore_skin_detail_maps

    root = tmp_path / "vault"
    kept = root / "snapshots" / "u.skin_detail" / "3"
    kept.mkdir(parents=True)
    (kept / "gone.npz").write_bytes(b"old map")
    live = root / "skin_detail" / "3"
    live.mkdir(parents=True)
    outside = tmp_path / "outside.npz"
    (live / "gone.npz").symlink_to(outside)  # dangling, and pointing out of the vault

    assert restore_skin_detail_maps(str(root), "snapshots/u.manifest.json") == 0
    assert not outside.exists()


def test_a_new_blemish_layer_keeps_away_from_the_persons_moles(env, monkeypatch):
    moles = _make_moles(env, env.Alder, env.picture)["moles"]
    seen = []

    def place(seed, count, avoid):
        seen.append(avoid)
        return []

    monkeypatch.setattr(B, "place_blemishes", place)
    r = env.client.post(
        _url(env.Alder, "/layers"), json={"kind": "blemishes", "count": 0}
    )
    assert r.status_code == 201, r.text
    # Asserted on these moles, not a count: other tests add moles to the shared person.
    placed_away_from = {(m["u"], m["v"]) for m in seen[-1]}
    assert {(m["u"], m["v"]) for m in moles} <= placed_away_from


def test_a_map_path_outside_the_vault_is_never_deleted_or_copied(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    outside = tmp_path / "outside.npz"
    outside.write_bytes(b"not ours")
    S.remove_map_file(str(root), "../outside.npz")
    assert outside.read_bytes() == b"not ours"
    with pytest.raises(ValueError):
        S.copy_map_file(str(root), "../outside.npz", 3)
    assert not (root / "skin_detail").exists() or not any(
        (root / "skin_detail").rglob("*.npz")
    )


def test_a_mole_with_only_some_map_numbers_is_refused_not_a_server_error(env):
    body = {"kind": "moles", "moles": [{"u": 500.0}]}
    r = env.client.post(_url(env.Alder, "/layers"), json=body)
    assert r.status_code == 422, r.text


def test_a_snapshot_whose_maps_cannot_be_copied_leaves_no_files(env, monkeypatch):
    from pixlstash.services import snapshot_service as SN

    root = env.server.vault.image_root
    before = {os.path.join(d, f) for d, _s, files in os.walk(root) for f in files}

    def refuse(vault_root, dest_rel):
        raise OSError("disk full")

    monkeypatch.setattr(SN, "_copy_skin_detail_maps", refuse)
    with pytest.raises(OSError):
        env.server.vault.snapshot_service.create_snapshot("MANUAL")
    after = {os.path.join(d, f) for d, _s, files in os.walk(root) for f in files}
    # The archive, manifest and hashes written before the failure are gone again.
    assert not {p for p in after - before if "snapshot" in p.lower()}


def test_the_face_map_reaches_only_people_on_the_picture(env):
    # A person with no face on this picture gets a refusal and no landmarks,
    # whatever id the body names.
    r = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/face-map",
        json={"character_id": 987654, "to_map": [{"x": 250, "y": 200, "d_px": 8}]},
    )
    assert r.status_code == 422, r.text
    assert "no face on this picture" in r.json()["detail"]
    assert "to_map" not in r.json()


def _applied(env, picture_id):
    def fetch(session):
        return sorted(
            session.exec(
                select(SkinDetailApplied.layer_id).where(
                    SkinDetailApplied.picture_id == picture_id
                )
            ).all()
        )

    return env.server.vault.db.run_task(fetch)


def test_a_layer_already_on_a_picture_is_drawn_again_only_when_asked(env):
    layer = _make_moles(env, env.Alder, env.picture)
    mine = _make_set(env, env.Alder, "Once")
    env.client.patch(
        _url(env.Alder, f"/sets/{mine['id']}"),
        json={"layers": [{"layer_id": layer["id"], "strength": 0.6}]},
    )
    people = {str(env.Alder): {"set_id": mine["id"]}}
    r = env.client.post(
        f"{API_PREFIX}/pictures/plugins/skin_detail",
        json={
            "picture_ids": [env.picture],
            "parameters": {"people": json.dumps(people)},
            "stack": False,
        },
    )
    assert r.status_code == 200, r.text
    [out] = r.json()["output_picture_ids"]
    assert out != env.picture
    assert layer["id"] in _applied(env, out)
    assert layer["id"] not in _applied(env, env.picture)

    # The output has its original's faces already (the plugin keeps faces). It is made a picture with the record
    # that is not a result (as a filtered copy of a result is): a run on a result draws on its original instead.
    def not_a_result(session):
        session.delete(session.get(SkinDetailRender, out))
        session.commit()

    env.server.vault.db.run_task(not_a_result)

    def preview(choice):
        return env.client.post(
            f"{API_PREFIX}/pictures/{out}/skin-detail/preview",
            json={"people": {str(env.Alder): choice}},
        )

    left_out = preview({"set_id": mine["id"]})
    again = preview({"set_id": mine["id"], "reapply": True})
    assert left_out.status_code == 200 and again.status_code == 200, again.text
    assert left_out.headers["x-skin-detail-drawn"] == "0"
    assert again.headers["x-skin-detail-drawn"] == "1"
    assert str(layer["id"]) in left_out.headers["x-skin-detail-applied"].split(",")

    # Run again without asking: nothing is drawn, so no new picture is made.
    r = env.client.post(
        f"{API_PREFIX}/pictures/plugins/skin_detail",
        json={
            "picture_ids": [out],
            "parameters": {"people": json.dumps(people)},
            "stack": False,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["output_picture_ids"] == [out]
    assert r.json()["created_picture_ids"] == []

    # Asked to, it draws the layer a second time on a new picture, which keeps the record.
    people[str(env.Alder)]["reapply"] = True
    r = env.client.post(
        f"{API_PREFIX}/pictures/plugins/skin_detail",
        json={
            "picture_ids": [out],
            "parameters": {"people": json.dumps(people)},
            "stack": False,
        },
    )
    assert r.status_code == 200, r.text
    [twice] = r.json()["output_picture_ids"]
    assert twice != out
    assert layer["id"] in _applied(env, twice)


def test_a_picture_made_from_one_with_skin_detail_keeps_the_record(env):
    layer = _make_moles(env, env.Alder, env.picture)
    _pic, bgr = S.picture_bgr(env.server, env.picture)

    def mark(session):
        session.add(SkinDetailApplied(picture_id=env.picture, layer_id=layer["id"]))
        session.commit()
        return session.get(Picture, env.picture)

    source = env.server.vault.db.run_task(mark)
    edited = bgr.copy()
    edited[:8, :8] = 255 - edited[:8, :8]
    ok, png = cv2.imencode(".png", edited)
    assert ok
    generated = edited.copy()
    generated[-8:, -8:] = 255 - generated[-8:, -8:]
    ok, generated_png = cv2.imencode(".png", generated)
    assert ok
    try:
        # The third value is the output id for each source.
        [out] = import_derived_outputs(
            env.server,
            [source],
            [(png.tobytes(), ".png")],
            stack=False,
            keep_skin_detail=True,
        )[2]
        # A generated picture (a character sheet, a location shot) does not carry the marks.
        [fresh] = import_derived_outputs(
            env.server, [source], [(generated_png.tobytes(), ".png")], stack=False
        )[2]
    finally:
        # The shared picture goes back to having no skin detail on it.
        env.server.vault.db.run_task(
            lambda session: (
                session.delete(
                    session.get(SkinDetailApplied, (env.picture, layer["id"]))
                ),
                session.commit(),
            )
        )
    assert out != env.picture
    assert layer["id"] in _applied(env, out)
    assert fresh not in (out, env.picture)
    assert _applied(env, fresh) == []


def _apply(env, picture_id, people):
    r = env.client.post(
        f"{API_PREFIX}/pictures/plugins/skin_detail",
        json={
            "picture_ids": [picture_id],
            "parameters": {"people": json.dumps(people)},
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _deleted(env, picture_id):
    return env.server.vault.db.run_task(
        lambda session: session.get(Picture, picture_id).deleted
    )


@pytest.fixture(scope="module")
def renders(env):
    """An original with a two-layer set applied once (``first``), then applied again from that result with one
    layer hidden (``second``)."""
    moles = _make_moles(env, env.Alder, env.picture)
    mine = _make_set(env, env.Alder, "Redrawn")
    other = _make_moles(env, env.Alder, env.picture, points=((180, 230),))
    r = env.client.patch(
        _url(env.Alder, f"/sets/{mine['id']}"),
        json={
            "layers": [
                {"layer_id": moles["id"], "strength": 0.5},
                {"layer_id": other["id"], "strength": 0.5},
            ]
        },
    )
    assert r.status_code == 200, r.text
    both = {str(env.Alder): {"set_id": mine["id"]}}
    hidden = {str(env.Alder): {"set_id": mine["id"], "hidden": [str(other["id"])]}}
    first_run = _apply(env, env.picture, both)
    [first] = first_run["created_picture_ids"]
    second_run = _apply(env, first, hidden)
    return SimpleNamespace(
        first=first,
        first_run=first_run,
        second_run=second_run,
        hidden=hidden,
    )


def test_applying_from_a_result_draws_on_the_original_and_keeps_the_result(
    env, renders
):
    run = renders.second_run
    assert run["picture_ids"] == [env.picture]
    [second] = run["created_picture_ids"]
    assert not _deleted(env, renders.first)
    assert not _deleted(env, second)
    assert not _deleted(env, env.picture)
    # Drawn on the original: the same choice applied to the original gives the same pixels, so the same picture.
    again = _apply(env, env.picture, renders.hidden)
    assert again["created_picture_ids"] == []
    assert again["output_picture_ids"] == [second]
    assert not _deleted(env, second)


def test_a_result_has_its_originals_people_as_soon_as_it_is_made(env, renders):
    # Waiting for face detection left a person's grid showing the old stack leader for seconds.
    [second] = renders.second_run["created_picture_ids"]

    def faces(session, picture_id):
        return sorted(
            (f.face_index, f.character_id, f.bbox_)
            for f in session.exec(select(Face).where(Face.picture_id == picture_id))
        )

    got = env.server.vault.db.run_task(faces, second)
    assert got == env.server.vault.db.run_task(faces, env.picture)
    assert {env.Alder, env.Birch} <= {c for _, c, _ in got}


def test_a_result_names_its_original_and_the_original_names_none(env, renders):
    [second] = renders.second_run["created_picture_ids"]
    r = env.client.get(f"{API_PREFIX}/pictures/{second}/skin-detail/original")
    assert r.status_code == 200, r.text
    assert r.json()["original_id"] == env.picture
    assert r.json()["format"]
    r = env.client.get(f"{API_PREFIX}/pictures/{env.picture}/skin-detail/original")
    assert r.json() == {"original_id": None, "format": None, "people": None}


def test_a_scoped_token_sees_the_original_only_when_it_is_in_its_scope(env, renders):
    [second] = renders.second_run["created_picture_ids"]
    set_id = env.client.post(
        f"{API_PREFIX}/picture_sets", json={"name": "Result only"}
    ).json()["picture_set"]["id"]

    # The set holds the result alone, as after it was taken out of its stack (adding a picture adds its stack).
    def hold_result(session):
        session.add(PictureSetMember(set_id=set_id, picture_id=second))
        session.commit()

    url = f"{API_PREFIX}/pictures/{second}/skin-detail/original"

    def as_token():
        token = mint_read_token(
            env.client, "result link", resource_type="picture_set", resource_id=set_id
        )
        return bearer_client(env.server, token).get(url)

    try:
        env.server.vault.db.run_task(hold_result)
        r = as_token()
        assert r.status_code == 200, r.text
        assert r.json() == {"original_id": None, "format": None, "people": None}
        r = env.client.post(f"{API_PREFIX}/picture_sets/{set_id}/members/{env.picture}")
        assert r.status_code == 200, r.text
        r = as_token()
        assert r.status_code == 200, r.text
        assert r.json()["original_id"] == env.picture
        # The spec it was drawn with names people, sets and layers: never to a scoped token, always to the owner.
        assert r.json()["people"] is None
        assert env.client.get(url).json()["people"] == renders.hidden
    finally:
        env.client.delete(f"{API_PREFIX}/picture_sets/{set_id}")


def test_a_result_and_its_original_applied_together_make_one_result(env, renders):
    [second] = renders.second_run["created_picture_ids"]
    redrawn = next(
        s
        for s in env.client.get(_url(env.Alder)).json()["sets"]
        if s["name"] == "Redrawn"
    )
    layer_id = redrawn["layers"][0]["layer_id"]
    # A strength not drawn before, so the run makes a new picture; both entries draw on the original.
    choice = dict(renders.hidden[str(env.Alder)], strengths={str(layer_id): 0.6})
    r = env.client.post(
        f"{API_PREFIX}/pictures/plugins/skin_detail",
        json={
            "picture_ids": [second, env.picture],
            "parameters": {"people": json.dumps({str(env.Alder): choice})},
        },
    )
    assert r.status_code == 200, r.text
    run = r.json()
    assert run["picture_ids"] == [env.picture, env.picture]
    [made] = run["created_picture_ids"]
    assert run["output_picture_ids"] == [made, made]
    assert not _deleted(env, made)
    assert not _deleted(env, second)


def test_character_hairline_prefers_frontal_views_and_survives_a_new_context(
    tmp_path, monkeypatch
):
    readings = [(80, 150), (2, -60), (15, -55), (25, 100), (0, None)]
    sources = []
    for i in range(len(readings)):
        source = tmp_path / f"{i}.png"
        source.touch()
        sources.append((i, "[]", str(source)))
    monkeypatch.setattr(S, "_reference_hairline", lambda p, t, s, i, box: readings[i])
    saved = str(tmp_path / "character" / "hairline.txt")
    assert S._character_hairline(saved, sources[-1:]) is None
    assert not os.path.exists(saved)
    assert S._character_hairline(saved, sources) == -55
    assert S._character_hairline(saved, []) == -55


def test_preview_and_plugin_share_a_character_hairline(env, monkeypatch):
    mine = _make_set(env, env.Alder, "Shared hairline")
    lid = _freckle(env, env.Alder, set_id=mine["id"])
    calls = []

    def reference(path, mtime, size, fid, bbox):
        calls.append(path)
        return 10, -45.0

    monkeypatch.setattr(S, "_reference_hairline", reference)
    choice = {"set_id": mine["id"], "layers": {str(lid): {"amount": 1.5}}}
    assert _preview(env, env.Alder, choice).status_code == 200
    assert 1 <= len(calls) <= 8
    calls.clear()
    _, img = S.picture_bgr(env.server, env.picture)
    person = S.picture_context(env.server, env.picture, img)["people"][str(env.Alder)]
    assert person["references"] == []
    stack = S._stack(person, {"set_id": mine["id"]})
    assert stack[0][1].layer["character_hairline"] == -45.0
    assert not calls


# ---- body freckles and live results -------------------------------------------------------------------------------

# The bottom of the synthetic picture, under the chin: plain skin.
BODY_BOX = [0.05, 0.9, 0.9, 0.09]


def _selection(box=BODY_BOX):
    return {
        "version": 1,
        "steps": [{"tool": "rect", "mode": "add", "box": box}],
        "refine": {},
    }


def _paint_url(picture_id, cid=None):
    tail = "" if cid is None else f"/{cid}"
    return f"{API_PREFIX}/pictures/{picture_id}/skin-detail/paint{tail}"


@pytest.fixture(scope="module")
def body(env):
    """A set of Alder's with one freckle layer, for the body freckles to take their look from."""
    mine = _make_set(env, env.Alder, "Body")
    layer_id = _freckle(env, env.Alder, mine["id"])
    full = env.client.get(_url(env.Alder)).json()["limits"]["freckle_presets"]["full"]
    r = env.client.patch(_url(env.Alder, f"/layers/{layer_id}"), json=full)
    assert r.status_code == 200, r.text
    return SimpleNamespace(set_id=mine["id"], layer_id=layer_id)


def _people(body, paint=True):
    entry = {"set_id": body.set_id}
    if paint:
        entry["paint"] = {"layer_id": body.layer_id, "selection": _selection()}
    return {str(env_alder[0]): entry}


env_alder = []


@pytest.fixture(autouse=True)
def _alder(env):
    env_alder[:] = [env.Alder]


def _file_path(env, picture_id):
    return env.server.vault.db.run_task(
        lambda session: session.get(Picture, picture_id).file_path
    )


def _pixels(env, picture_id):
    rel = env.server.vault.db.run_task(
        lambda session: session.get(Picture, picture_id).file_path
    )
    return cv2.imread(os.path.join(env.image_root, rel))


def test_body_freckles_are_kept_per_picture_and_person(env, body):
    put = env.client.put(
        _paint_url(env.picture, env.Alder),
        json={"layer_id": body.layer_id, "selection": _selection()},
    )
    assert put.status_code == 200, put.text
    assert put.json()["selection"]["steps"][0]["box"] == BODY_BOX
    listed = env.client.get(_paint_url(env.picture)).json()["paint"]
    assert {
        "character_id": env.Alder,
        "layer_id": body.layer_id,
        "selection": put.json()["selection"],
        "hidden": False,
    } in listed
    # Another person's layer, a layer that is not freckles, and a selection without its geometry are refused.
    birch_layer = _freckle(env, env.Birch)
    r = env.client.put(
        _paint_url(env.picture, env.Alder),
        json={"layer_id": birch_layer, "selection": _selection()},
    )
    assert r.status_code == 404, r.text
    moles = _make_moles(env, env.Alder, env.picture)
    r = env.client.put(
        _paint_url(env.picture, env.Alder),
        json={"layer_id": moles["id"], "selection": _selection()},
    )
    assert r.status_code == 422, r.text
    bad = {"version": 1, "steps": [{"tool": "rect", "mode": "add"}], "refine": {}}
    r = env.client.put(
        _paint_url(env.picture, env.Alder),
        json={"layer_id": body.layer_id, "selection": bad},
    )
    assert r.status_code == 422, r.text
    assert env.client.delete(_paint_url(env.picture, env.Alder)).status_code == 204
    listed = env.client.get(_paint_url(env.picture)).json()["paint"]
    assert env.Alder not in [p["character_id"] for p in listed]
    assert env.client.delete(_paint_url(env.picture, env.Alder)).status_code == 404


def test_body_freckles_on_a_picture_in_a_locked_set_are_refused(env, body):
    set_id = env.client.post(
        f"{API_PREFIX}/picture_sets", json={"name": "Locked body"}
    ).json()["picture_set"]["id"]

    def hold_picture(session):
        session.add(PictureSetMember(set_id=set_id, picture_id=env.picture))
        session.commit()

    env.server.vault.db.run_task(hold_picture)
    paint = {"layer_id": body.layer_id, "selection": _selection()}
    url = _paint_url(env.picture, env.Alder)
    lock = f"{API_PREFIX}/picture_sets/{set_id}"
    try:
        assert env.client.put(url, json=paint).status_code == 200
        assert env.client.patch(lock, json={"locked": True}).status_code == 200
        r = env.client.put(url, json=paint)
        assert r.status_code == 423, r.text
        assert r.json()["detail"]["code"] == "pictures_locked"
        r = env.client.delete(url)
        assert r.status_code == 423, r.text
        assert env.client.patch(lock, json={"locked": False}).status_code == 200
        assert env.client.delete(url).status_code == 204
    finally:
        env.client.patch(lock, json={"locked": False})
        env.client.delete(url)
        env.client.delete(lock)


def test_a_preview_fills_the_marked_area_with_body_freckles(env, body):
    def preview(people):
        r = env.client.post(
            f"{API_PREFIX}/pictures/{env.picture}/skin-detail/preview",
            json={"people": people},
        )
        assert r.status_code == 200, r.text
        return cv2.imdecode(
            np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR
        ).astype(int)

    face_only = preview(_people(body, paint=False))
    hidden = _people(body)
    hidden[str(env.Alder)]["paint"]["hidden"] = True
    # A hidden area is kept in the spec and not drawn.
    assert np.array_equal(preview(hidden), face_only)
    diff = np.abs(preview(_people(body)) - face_only).max(-1)
    H, W = diff.shape
    inside = diff[int(0.9 * H) + 4 :, int(0.05 * W) + 4 : int(0.95 * W) - 4]
    above = diff[: int(0.9 * H) - 16]
    assert (inside > 8).sum() > 20
    assert (above > 8).sum() == 0


def test_body_freckles_take_their_look_from_a_layer_in_no_set(env, body):
    """Taken out of its set, the freckle layer leaves the face and still fills the marked body."""
    mine = _make_set(env, env.Alder, "Body only")
    moles = _make_moles(env, env.Alder, env.picture)
    layer_id = _freckle(env, env.Alder, mine["id"])
    full = env.client.get(_url(env.Alder)).json()["limits"]["freckle_presets"]["full"]
    r = env.client.patch(_url(env.Alder, f"/layers/{layer_id}"), json=full)
    assert r.status_code == 200, r.text
    r = env.client.patch(
        _url(env.Alder, f"/sets/{mine['id']}"),
        json={"layers": [{"layer_id": moles["id"], "strength": 0.5}]},
    )
    assert r.status_code == 200, r.text
    bare = {str(env.Alder): {"set_id": mine["id"]}}
    filled = {
        str(env.Alder): {
            "set_id": mine["id"],
            "paint": {"layer_id": layer_id, "selection": _selection()},
        }
    }
    shots = []
    for people in (bare, filled):
        r = env.client.post(
            f"{API_PREFIX}/pictures/{env.picture}/skin-detail/preview",
            json={"people": people},
        )
        assert r.status_code == 200, r.text
        shots.append(cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR))
    H = shots[0].shape[0]
    changed = cv2.absdiff(*shots).max(-1) > 8
    assert changed[int(0.9 * H) + 4 :].sum() > 20
    assert changed[: int(0.9 * H) - 16].sum() == 0


def test_a_result_is_read_without_what_was_removed_since(env, body):
    """A layer taken out of the set and a body look deleted since would each refuse the next preview and the
    redraw after Detail face."""
    mine = _make_set(env, env.Alder, "Changed later")
    stays = _make_moles(env, env.Alder, env.picture)
    goes = _make_moles(env, env.Alder, env.picture, points=((180, 230),))
    look = _freckle(env, env.Alder)
    set_url = _url(env.Alder, f"/sets/{mine['id']}")

    def members(*ids):
        layers = [{"layer_id": i, "strength": 0.5} for i in ids]
        r = env.client.patch(set_url, json={"layers": layers})
        assert r.status_code == 200, r.text

    members(stays["id"], goes["id"], look)
    strengths = {str(stays["id"]): 0.4, str(goes["id"]): 0.3}
    spec = {
        str(env.Alder): {
            "set_id": mine["id"],
            "strengths": strengths,
            "hidden": [str(goes["id"]), str(look)],
            "paint": {"layer_id": look, "selection": _selection()},
        }
    }
    [result] = _apply(env, env.picture, spec)["created_picture_ids"]
    members(stays["id"])
    r = env.client.delete(_url(env.Alder, f"/layers/{look}"))
    assert r.status_code in (200, 204), r.text

    url = f"{API_PREFIX}/pictures/{result}/skin-detail/original"
    kept = env.client.get(url).json()["people"]
    assert kept == {
        str(env.Alder): {
            "set_id": mine["id"],
            "strengths": {str(stays["id"]): 0.4},
            "hidden": [],
            "paint": {"layer_id": None, "selection": _selection()},
        }
    }
    r = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/preview",
        json={"people": kept},
    )
    assert r.status_code == 200, r.text

    # Detail face's Then was handed the spec as it was before the change.
    rel = "skin_test/detailed_changed.png"
    cv2.imwrite(
        os.path.join(env.image_root, rel),
        cv2.GaussianBlur(_pixels(env, env.picture), (0, 0), 0.8),
    )

    def add(session):
        pic = Picture(file_path=rel, deleted=False, score=3)
        session.add(pic)
        session.commit()
        return pic.id

    detailed = env.server.vault.db.run_task(add)
    made = S.then_on_outputs(env.server, env.server, env.picture, [detailed], spec)
    assert len(made) == 1
    assert _applied(env, made[0]) == [stays["id"]]

    # The whole set gone: the person is left out, not refused.
    assert env.client.delete(set_url).status_code in (200, 204)
    assert env.client.get(url).json()["people"] == {}


def test_body_freckles_on_a_face_that_cannot_be_fitted_are_left_out(
    env, body, monkeypatch
):
    """A face the body freckles cannot fit leaves them out and says so, as the face's layers do, rather than
    failing the whole picture."""

    def fail(*_args):
        raise ValueError(f"{ERROR_PATH} is bad")

    monkeypatch.setattr(G, "fit_face", fail)
    r = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/preview",
        json={"people": _people(body)},
    )
    assert r.status_code == 200, r.text
    # One message for the face's layers, one for the body freckles.
    assert r.headers["X-Skin-Detail-Drawn"] == "0"
    assert r.headers["X-Skin-Detail-Skipped"] == "2"


def test_a_result_keeps_the_people_it_was_drawn_with(env, body):
    spec = _people(body)
    [result] = _apply(env, env.picture, spec)["created_picture_ids"]
    url = f"{API_PREFIX}/pictures/{result}/skin-detail/original"
    assert env.client.get(url).json()["people"] == spec


NO_VERSIONS = {"original_id": None, "stack_id": None, "versions": []}


def _versions(client, picture_id):
    r = client.get(f"{API_PREFIX}/pictures/{picture_id}/skin-detail/versions")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_second_apply_keeps_the_first_result_and_lists_both_as_versions(env, body):
    """The old look and the new one are two pictures with their own pixels, so a comparison can tell them apart."""
    lid = str(body.layer_id)

    def at(strength, **extra):
        # Strengths no other test draws at, so each result is a new picture.
        entry = {"set_id": body.set_id, "strengths": {lid: strength}, **extra}
        return {str(env.Alder): entry}

    [old] = _apply(env, env.picture, at(0.31))["created_picture_ids"]
    old_file, old_pixels = _file_path(env, old), _pixels(env, old)
    [new] = _apply(env, old, at(0.83))["created_picture_ids"]
    assert not _deleted(env, old) and _file_path(env, old) == old_file
    assert np.array_equal(_pixels(env, old), old_pixels)
    assert not np.array_equal(_pixels(env, new), old_pixels)
    [off] = _apply(
        env, new, at(0.5, hidden=[lid], paint=_people(body)[str(env.Alder)]["paint"])
    )["created_picture_ids"]

    listed = _versions(env.client, new)
    assert listed["original_id"] == env.picture
    ids = [v["picture_id"] for v in listed["versions"]]
    assert ids[0] == env.picture and ids[1:] == sorted(ids[1:])
    assert {old, new, off} <= set(ids)

    # The same list from the original and from any result.
    assert _versions(env.client, env.picture) == listed
    assert _versions(env.client, old) == listed

    # One in the Scrapheap is no version, and one taken out of the stack is listed with nobody.
    r = env.client.request(
        "DELETE", f"{API_PREFIX}/pictures", json={"picture_ids": [off]}
    )
    assert r.status_code == 200, r.text
    assert off not in [v["picture_id"] for v in _versions(env.client, new)["versions"]]

    def unstack(session):
        pic = session.get(Picture, old)
        stack_id, pic.stack_id = pic.stack_id, None
        session.add(pic)
        session.commit()
        return stack_id

    stack_id = env.server.vault.db.run_task(unstack)
    try:
        assert _versions(env.client, old) == NO_VERSIONS
        assert old not in [
            v["picture_id"] for v in _versions(env.client, new)["versions"]
        ]
    finally:

        def restack(session):
            pic = session.get(Picture, old)
            pic.stack_id = stack_id
            session.add(pic)
            session.commit()

        env.server.vault.db.run_task(restack)


def test_a_token_scoped_to_a_picture_is_told_of_no_versions(env, renders):
    [second] = renders.second_run["created_picture_ids"]
    set_id = env.client.post(
        f"{API_PREFIX}/picture_sets", json={"name": "Versions link"}
    ).json()["picture_set"]["id"]

    def hold_result(session):
        session.add(PictureSetMember(set_id=set_id, picture_id=second))
        session.commit()

    try:
        env.server.vault.db.run_task(hold_result)
        token = mint_read_token(
            env.client, "versions link", resource_type="picture_set", resource_id=set_id
        )
        scoped = bearer_client(env.server, token)
        assert _versions(scoped, second) == NO_VERSIONS
        # A picture outside the set is refused, and the owner is told of them all.
        r = scoped.get(f"{API_PREFIX}/pictures/{env.picture}/skin-detail/versions")
        assert r.status_code == 403, r.text
        ids = [v["picture_id"] for v in _versions(env.client, second)["versions"]]
        assert {env.picture, renders.first, second} <= set(ids)
    finally:
        env.client.delete(f"{API_PREFIX}/picture_sets/{set_id}")


# A server path an error may name and a client must never get.
ERROR_PATH = "/home/me/models/parser.pth"


@pytest.mark.parametrize(
    "error, reason",
    [
        (HairFinderError(f"{ERROR_PATH} has SHA-256 0"), "the hair finder"),
        (NoSkinLightError(ERROR_PATH), "too little of its skin"),
        (ValueError(f"{ERROR_PATH} is bad"), "it could not be measured"),
        (cv2.error(f"{ERROR_PATH}:12: (-215)"), "it could not be measured"),
    ],
)
def test_a_run_never_returns_the_text_of_the_error_that_stopped_it(
    env, body, monkeypatch, error, reason
):
    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(A, "draw_face_cropped", fail)
    r = env.client.post(
        f"{API_PREFIX}/pictures/plugins/skin_detail",
        json={
            "picture_ids": [env.picture],
            "parameters": {"people": json.dumps(_people(body, paint=False))},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["created_picture_ids"] == []
    assert f"A face of Alder was left as it was: {reason}" in r.text
    assert ERROR_PATH not in r.text


def test_a_picture_with_too_little_skin_raises_the_error_that_has_its_own_sentence():
    lm = synthetic_face_landmarks()
    face = G.fit_face(lm.lm68, lm.lm106, None)
    with pytest.raises(NoSkinLightError):
        L._skin_light(np.zeros((4, 4, 3), np.uint8), face, {})


def test_a_changed_freckle_map_is_refused_without_its_path(env):
    mine = _make_set(env, env.Alder, "Changed map")
    layer_id = _freckle(env, env.Alder, mine["id"])
    rel = _map_file(env, layer_id)
    with open(os.path.join(env.image_root, rel), "ab") as fh:
        fh.write(b"\0")
    r = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/preview",
        json={"people": {str(env.Alder): {"set_id": mine["id"]}}},
    )
    assert r.status_code == 422, r.text
    assert "changed on disk" in r.text
    assert os.path.basename(rel) not in r.text and env.image_root not in r.text


def test_a_face_that_cannot_be_fitted_is_refused_without_the_errors_text(
    env, monkeypatch
):
    def fail(*_args):
        raise ValueError(f"{ERROR_PATH} is bad")

    monkeypatch.setattr(G, "fit_face", fail)
    r = env.client.post(
        f"{API_PREFIX}/pictures/{env.picture}/skin-detail/face-map",
        json={"character_id": env.Alder, "to_picture": [], "to_map": []},
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "This face cannot be fitted."


def test_detail_face_outputs_get_the_skin_detail_drawn_again(env, body, monkeypatch):
    """Detail face's Then: each output of the source's size gets the source's faces and a skin-detail result over
    it, kept live; an output of another size is left alone."""
    img = _pixels(env, env.picture)

    def add(rel, pixels):
        cv2.imwrite(os.path.join(env.image_root, rel), pixels)

        def write(session):
            pic = Picture(file_path=rel, deleted=False, score=3)
            session.add(pic)
            session.commit()
            return pic.id

        return env.server.vault.db.run_task(write)

    same = add("skin_test/detailed.png", cv2.GaussianBlur(img, (0, 0), 0.6))
    other = add("skin_test/detailed_small.png", cv2.resize(img, (200, 200)))
    spec = _people(body)
    made = S.then_on_outputs(env.server, env.server, env.picture, [same, other], spec)
    assert len(made) == 1
    [result] = made

    def render(session):
        row = session.get(SkinDetailRender, result)
        faces = session.exec(
            select(Face.character_id).where(Face.picture_id == same)
        ).all()
        other_faces = session.exec(
            select(Face.id).where(Face.picture_id == other)
        ).all()
        return row.original_id, json.loads(row.people_json), set(faces), other_faces

    original_id, people, faces, other_faces = env.server.vault.db.run_task(render)
    assert original_id == same and people == spec
    assert env.Alder in faces and other_faces == []
    assert body.layer_id in _applied(env, result)

    # A spec that cannot be kept draws nothing: the plugin would read none as each person's first set.
    bare = add("skin_test/detailed_bare.png", cv2.GaussianBlur(img, (0, 0), 0.7))
    with monkeypatch.context() as limit:
        limit.setattr(S, "MAX_PEOPLE_TEXT", 10)
        assert (
            S.then_on_outputs(env.server, env.server, env.picture, [bare], spec) == []
        )


def test_body_freckles_are_the_owners_alone(env, body):
    """A token scoped to the picture lists none; no READ token saves or deletes; the owner does both."""
    r = env.client.put(
        _paint_url(env.picture, env.Alder),
        json={"layer_id": body.layer_id, "selection": _selection()},
    )
    assert r.status_code == 200, r.text
    set_id = env.client.post(
        f"{API_PREFIX}/picture_sets", json={"name": "Body link"}
    ).json()["picture_set"]["id"]
    try:
        r = env.client.post(f"{API_PREFIX}/picture_sets/{set_id}/members/{env.picture}")
        assert r.status_code == 200, r.text
        scoped = bearer_client(
            env.server,
            mint_read_token(
                env.client, "body link", resource_type="picture_set", resource_id=set_id
            ),
        )
        r = scoped.get(_paint_url(env.picture))
        assert r.status_code == 200, r.text
        assert r.json() == {"paint": []}
    finally:
        env.client.delete(f"{API_PREFIX}/picture_sets/{set_id}")
    owners = env.client.get(_paint_url(env.picture)).json()["paint"]
    assert env.Alder in [p["character_id"] for p in owners]

    reader = bearer_client(env.server, mint_read_token(env.client, "body reader"))
    body_json = {"layer_id": body.layer_id, "selection": _selection()}
    assert (
        reader.put(_paint_url(env.picture, env.Alder), json=body_json).status_code
        == 403
    )
    assert reader.delete(_paint_url(env.picture, env.Alder)).status_code == 403
    assert env.client.delete(_paint_url(env.picture, env.Alder)).status_code == 204


def test_only_a_readable_people_object_is_kept_with_a_result():
    assert S.people_text(None) is None and S.people_text("") is None
    # Compact, as the client sends it, so a spec at the limit does not outgrow it when kept.
    assert S.people_text({"1": {"set_id": 2}}) == '{"1":{"set_id":2}}'
    assert S.people_text('{"1":{"set_id":2}}') == '{"1":{"set_id":2}}'
    assert S.people_text("[1, 2]") is None
    assert S.people_text("{not json") is None
    assert S.people_text("[" * 1_000_000) is None
    assert S.people_text(json.dumps({"1": "x" * S.MAX_PEOPLE_TEXT})) is None


def test_an_overlong_people_setting_is_refused_as_text_or_object(env):
    huge = {str(env.Alder): {"set_id": 1, "hidden": ["x" * S.MAX_PEOPLE_TEXT]}}
    for people in (json.dumps(huge), huge):
        r = env.client.post(
            f"{API_PREFIX}/pictures/plugins/skin_detail",
            json={"picture_ids": [env.picture], "parameters": {"people": people}},
        )
        assert r.status_code == 422, r.text
