"""The skin-detail routes: a person's layers and sets, the freckle build job, previews and the face map.

The face landmarks are the synthetic canonical face from ``test_skin_detail`` (InsightFace is not loaded), and the
freckle build replaces the ComfyUI redraw and the map builder's functions with fakes, so no GPU or ComfyUI is
needed. The fakes are set on the real modules: the service imports them from the package, which holds the real
modules once anything (``test_skin_detail_build``, say) has imported them.
"""

import gc
import json
import os
import tempfile
import time
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from pixlstash.db_models import Character, Face, Picture
from pixlstash.db_models.skin_detail import SkinDetailLayer
from pixlstash.server import Server
from pixlstash.services import skin_detail_service as S
from pixlstash.skin_detail import build as B
from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail import master as M
from pixlstash.skin_detail.master import MasterError
from tests.test_skin_detail import _freckle_maps, _landmarks, _picture
from tests.utils import API_PREFIX, bearer_client, mint_read_token

BOX = [60.0, 40.0, 360.0, 380.0]


def _fakes():
    """Fake functions standing in for the ComfyUI redraw and the map builder, keyed by (module, name)."""

    def redraw_face(server, picture_id, bbox, character_id, seed, progress=None):
        if progress is not None:
            progress("Redrawing the face")
        return np.zeros((420, 420, 3), np.uint8)

    lab, ext = _freckle_maps()

    def freckle_maps(original, master_img, faces, seed):
        fields = dict(
            amount=0.24,
            nose=0.3,
            seeds=dict(nose=1, face=2, face_thin=3, map_thin=4),
            map=dict(master_blur_map_px=1.4),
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
        (M, "redraw_face"): redraw_face,
        (B, "freckle_maps"): freckle_maps,
        (B, "place_blemishes"): place_blemishes,
    }


@pytest.fixture(scope="module")
def env():
    mp = pytest.MonkeyPatch()
    mp.setattr(S, "face_landmarks", lambda bgr, face_id, bbox: _landmarks())
    for (module, name), fake in _fakes().items():
        mp.setattr(module, name, fake)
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
            fitted = G.fit_face(_landmarks().lm68, _landmarks().lm106, None)
            img = _picture(fitted)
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


def _wait_build(env, cid, build_id, timeout_s=10.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = env.client.get(_url(cid, f"/builds/{build_id}"))
        assert r.status_code == 200, r.text
        body = r.json()
        if body["status"] != "running":
            return body
        time.sleep(0.05)
    raise AssertionError("the freckle build did not finish")


def _freckle(env, cid, picture_id, set_id=None):
    body = {"kind": "freckles", "picture_id": picture_id}
    if set_id is not None:
        body["set_id"] = set_id
    r = env.client.post(_url(cid, "/layers"), json=body)
    assert r.status_code == 202, r.text
    done = _wait_build(env, cid, r.json()["build_id"])
    assert done["status"] == "done", done
    return done["layer_id"]


def _map_file(env, layer_id):
    def fetch(session):
        return session.get(SkinDetailLayer, layer_id).map_file

    return env.server.vault.db.run_task(fetch)


def test_a_new_person_has_the_limits_and_nothing_saved(env):
    r = env.client.get(_url(env.Alder))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["layers"] == [] and body["sets"] == []
    assert body["limits"]["strength"]["moles"] == [0.4, 0.65, 0.5]
    assert body["limits"]["max_moles"] == 3 and body["limits"]["max_blemishes"] == 8
    assert body["limits"]["blemish_count"] == [0, 8, 6]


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


def test_a_freckle_build_runs_in_the_background_and_makes_a_layer(env):
    set_row = _make_set(env, env.Alder, "Freckled")
    lid = _freckle(env, env.Alder, env.picture, set_id=set_row["id"])
    rel = _map_file(env, lid)
    assert rel and os.path.isfile(os.path.join(env.image_root, rel))
    assert rel.startswith(os.path.join("skin_detail", str(env.Alder)))
    layers = env.client.get(_url(env.Alder)).json()["layers"]
    freckle = next(x for x in layers if x["id"] == lid)
    assert freckle["kind"] == "freckles" and freckle["set_ids"] == [set_row["id"]]


def test_a_failed_freckle_build_says_why_in_plain_words(env, monkeypatch):
    state_error = "ComfyUI is not reachable at the configured address."

    def unreachable(*args, **kwargs):
        raise MasterError(state_error)

    monkeypatch.setattr(M, "redraw_face", unreachable)
    r = env.client.post(
        _url(env.Alder, "/layers"), json={"kind": "freckles", "picture_id": env.picture}
    )
    assert r.status_code == 202, r.text
    done = _wait_build(env, env.Alder, r.json()["build_id"])
    assert done["status"] == "failed"
    assert done["message"] == state_error
    assert "layer_id" not in done


def test_a_build_is_only_readable_for_its_own_person(env):
    r = env.client.post(
        _url(env.Alder, "/layers"), json={"kind": "freckles", "picture_id": env.picture}
    )
    build_id = r.json()["build_id"]
    _wait_build(env, env.Alder, build_id)
    assert env.client.get(_url(env.Birch, f"/builds/{build_id}")).status_code == 404


def test_copying_a_freckle_layer_copies_its_file(env):
    lid = _freckle(env, env.Birch, env.picture)
    src = _map_file(env, lid)
    r = env.client.post(_url(env.Birch, f"/layers/{lid}/copy"), json={"name": "Copy"})
    assert r.status_code == 201, r.text
    new_id = r.json()["id"]
    dest = _map_file(env, new_id)
    assert dest != src
    assert os.path.isfile(os.path.join(env.image_root, src))
    assert os.path.isfile(os.path.join(env.image_root, dest))


def test_copy_into_a_set_moves_its_reference_at_the_same_strength(env):
    lid = _freckle(env, env.Birch, env.picture)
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
    lid = _freckle(env, env.Birch, env.picture)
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
    lid = _freckle(env, doomed, env.picture)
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
