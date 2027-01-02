"""``similarity_character`` belongs to the library, not to the person.

It is a row id in one vault's character table, so a per-user copy silently names
a different person after a library switch: character 7 in Family Photos and
character 7 in Client Work are not the same face. This is the one setting from
the §5 candidate list that moved to the vault (decided 2026-08-02); hidden tags,
the tag filter and the penalised-tag weights stay in the hub as user preferences.

The API surface is unchanged, so the tests assert the seam is invisible from
outside: one flat config object, two databases behind it.
"""

import json
import os
from pathlib import Path
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from pixlstash.db_models import User
from pixlstash.db_models.library_settings import LibrarySettings
from pixlstash.server import Server
from pixlstash.services import library_settings_service
from tests.utils import reset_owner_auth

API = "/api/v1"


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        config_path = f"{temp_dir}/server-config.json"
        with open(config_path, "w") as handle:
            json.dump({}, handle)
        with Server(config_path) as srv:
            yield srv


@pytest.fixture(autouse=True)
def clean(server):
    reset_owner_auth(server)
    library_settings_service.set_similarity_character(server.vault.db, None)
    with server.hub.transaction() as conn:
        conn.execute("DELETE FROM user_tag_shortcut")
        conn.execute("DELETE FROM user_display_preference")
        conn.execute("DELETE FROM user_random_sort")
        conn.execute("DELETE FROM user_reduced_motion")
    yield


def _owner(server) -> TestClient:
    client = TestClient(server.api)
    response = client.post(
        "/login", json={"username": "libset", "password": "libsetpass1"}
    )
    assert response.status_code == 200, response.text
    return client


class TestStorage:
    def test_it_is_stored_in_the_vault(self, server):
        library_settings_service.set_similarity_character(server.vault.db, 7)

        stored = server.vault.db.run_immediate_read_task(
            lambda session: session.exec(select(LibrarySettings)).first()
        )
        assert stored.similarity_character == 7

    def test_it_is_not_stored_in_the_hub(self, server):
        """The hub keeps the column for model compatibility but must not own it."""
        library_settings_service.set_similarity_character(server.vault.db, 7)

        in_hub = server.hub_engine.run_immediate_read_task(
            lambda session: session.exec(select(User)).first().similarity_character
        )
        assert in_hub is None

    def test_clearing_it_works(self, server):
        library_settings_service.set_similarity_character(server.vault.db, 7)
        library_settings_service.set_similarity_character(server.vault.db, None)

        assert (
            library_settings_service.get_similarity_character(server.vault.db) is None
        )

    def test_there_is_exactly_one_row(self, server):
        library_settings_service.set_similarity_character(server.vault.db, 3)
        library_settings_service.set_similarity_character(server.vault.db, 4)

        rows = server.vault.db.run_immediate_read_task(
            lambda session: session.exec(select(LibrarySettings)).all()
        )
        assert len(rows) == 1


class TestTheApiSeamIsInvisible:
    def test_the_config_get_returns_it(self, server):
        library_settings_service.set_similarity_character(server.vault.db, 11)

        body = _owner(server).get(f"{API}/users/me/config").json()

        assert body["similarity_character"] == 11

    def test_the_config_patch_writes_it_to_the_vault(self, server):
        client = _owner(server)

        response = client.patch(
            f"{API}/users/me/config", json={"similarity_character": 5}
        )

        assert response.status_code == 200, response.text
        assert library_settings_service.get_similarity_character(server.vault.db) == 5

    def test_patching_it_does_not_touch_the_hub_copy(self, server):
        client = _owner(server)

        client.patch(f"{API}/users/me/config", json={"similarity_character": 5})

        in_hub = server.hub_engine.run_immediate_read_task(
            lambda session: session.exec(select(User)).first().similarity_character
        )
        assert in_hub is None, "the hub must not become a second, stale home for it"

    def test_it_can_be_cleared_through_the_api(self, server):
        client = _owner(server)
        client.patch(f"{API}/users/me/config", json={"similarity_character": 5})

        client.patch(f"{API}/users/me/config", json={"similarity_character": None})

        assert (
            library_settings_service.get_similarity_character(server.vault.db) is None
        )

    def test_patching_other_settings_still_works(self, server):
        """The split must not break the settings that stayed in the hub."""
        client = _owner(server)

        response = client.patch(
            f"{API}/users/me/config",
            json={"theme_mode": "dark", "similarity_character": 9},
        )

        assert response.status_code == 200, response.text
        body = client.get(f"{API}/users/me/config").json()
        assert body["theme_mode"] == "dark"
        assert body["similarity_character"] == 9


class TestItFollowsTheLibrary:
    def test_each_library_keeps_its_own_selection(self, server, tmp_path):
        """The bug this move exists to prevent, end to end.

        Two libraries, two selections. Before the move both would have read the
        same per-user number, so switching would have sorted against whoever
        happened to hold that id in the new library.
        """
        client = _owner(server)
        original = server.library_registry.active_library()
        client.patch(f"{API}/users/me/config", json={"similarity_character": 4})

        other = server.library_registry.create(str(tmp_path / "other"), "Other")
        try:
            server.library_switch.switch_to(other.uuid)

            # A fresh library has made no selection, and must not inherit one.
            assert (
                client.get(f"{API}/users/me/config").json()["similarity_character"]
                is None
            )

            client.patch(f"{API}/users/me/config", json={"similarity_character": 12})
            assert (
                client.get(f"{API}/users/me/config").json()["similarity_character"]
                == 12
            )
        finally:
            server.library_switch.switch_to(original.uuid)

        # Back on the first library, its own selection is intact.
        assert client.get(f"{API}/users/me/config").json()["similarity_character"] == 4

    def test_a_user_preference_does_follow_the_switch(self, server, tmp_path):
        """The other direction: theme is the user's, so it must not be per-library."""
        client = _owner(server)
        original = server.library_registry.active_library()
        client.patch(f"{API}/users/me/config", json={"theme_mode": "dark"})

        other = server.library_registry.create(str(tmp_path / "theme-other"), "Theme")
        try:
            server.library_switch.switch_to(other.uuid)
            assert client.get(f"{API}/users/me/config").json()["theme_mode"] == "dark"
        finally:
            server.library_switch.switch_to(original.uuid)


class TestTheSettingsFingerprint:
    """The library records *that* the owner's weights changed, never what they are.

    Penalised and hidden tags say what someone collects and what they hide. A
    library folder is made to be copied, moved and handed to other people, so
    nothing derived from those settings may be recoverable from it.
    """

    def test_the_vault_stores_a_hash_and_not_the_tags(self, server):
        from pixlstash.services.library_settings_service import (
            reconcile_settings_fingerprint,
        )

        secret_tags = {"a-very-distinctive-tag": 0.5, "another-private-one": 0.9}
        library = server.library_registry.active_library()
        reconcile_settings_fingerprint(
            server.vault.db, library.settings_salt, secret_tags
        )

        stored = server.vault.db.run_immediate_read_task(
            lambda session: session.exec(select(LibrarySettings)).first()
        )
        assert stored.settings_fingerprint
        for tag in secret_tags:
            assert tag not in stored.settings_fingerprint

    def test_the_whole_vault_file_contains_no_tag_names(self, server, tmp_path):
        """The real test of the claim: grep the bytes a recipient would receive."""
        from pixlstash.services.library_settings_service import (
            reconcile_settings_fingerprint,
        )

        marker = "zzz-private-marker-tag"
        library = server.library_registry.active_library()
        reconcile_settings_fingerprint(
            server.vault.db, library.settings_salt, {marker: 0.7}
        )

        vault_bytes = Path(
            os.path.join(server.vault.image_root, "vault.db")
        ).read_bytes()
        assert marker.encode() not in vault_bytes

    def test_the_key_is_not_in_the_library(self, server):
        """Without the salt the hash is unguessable, so the salt must stay in the hub."""
        library = server.library_registry.active_library()
        vault_bytes = Path(
            os.path.join(server.vault.image_root, "vault.db")
        ).read_bytes()

        assert library.settings_salt
        assert library.settings_salt.encode() not in vault_bytes

    def test_identical_settings_hash_differently_per_library(self, server, tmp_path):
        """The salt is per library, so one fingerprint says nothing about another."""
        from pixlstash.services.library_settings_service import (
            compute_settings_fingerprint,
        )

        first = server.library_registry.active_library()
        second = server.library_registry.create(str(tmp_path / "salted"), "Salted")
        settings = {"blurry": 0.5}

        assert compute_settings_fingerprint(
            first.settings_salt, settings
        ) != compute_settings_fingerprint(second.settings_salt, settings)

    def test_the_same_settings_hash_the_same_way(self, server):
        from pixlstash.services.library_settings_service import (
            compute_settings_fingerprint,
        )

        salt = "a-salt"
        # Order must not matter: a reordered payload is not a change.
        assert compute_settings_fingerprint(salt, {"a": 1.0, "b": 2.0}) == (
            compute_settings_fingerprint(salt, {"b": 2.0, "a": 1.0})
        )

    def test_a_changed_weight_changes_the_hash(self, server):
        from pixlstash.services.library_settings_service import (
            compute_settings_fingerprint,
        )

        salt = "a-salt"
        assert compute_settings_fingerprint(salt, {"a": 1.0}) != (
            compute_settings_fingerprint(salt, {"a": 1.5})
        )


class TestCatchingUpADormantLibrary:
    def test_a_weights_change_while_closed_invalidates_on_open(self, server):
        """The gap this closes: a dormant library never hears about the change."""
        from pixlstash.db_models import Picture
        from pixlstash.services.library_settings_service import (
            reconcile_settings_fingerprint,
        )

        library = server.library_registry.active_library()
        reconcile_settings_fingerprint(
            server.vault.db, library.settings_salt, {"blurry": 0.5}
        )

        def _add_scored_picture(session: Session):
            picture = Picture(file_path="/tmp/dormant.png", smart_score=4.5)
            session.add(picture)
            session.commit()
            session.refresh(picture)
            return picture.id

        picture_id = server.vault.db.run_task(_add_scored_picture)

        # The owner re-weights while this library is closed; on reopening, the
        # fingerprint no longer matches.
        changed = reconcile_settings_fingerprint(
            server.vault.db, library.settings_salt, {"blurry": 0.9}
        )

        assert changed is True
        score = server.vault.db.run_immediate_read_task(
            lambda session: session.get(Picture, picture_id).smart_score
        )
        assert score is None, "the stale cached score should have been cleared"

    def test_no_change_leaves_scores_alone(self, server):
        """Over-invalidating would re-score the whole library on every open."""
        from pixlstash.db_models import Picture
        from pixlstash.services.library_settings_service import (
            reconcile_settings_fingerprint,
        )

        library = server.library_registry.active_library()
        reconcile_settings_fingerprint(
            server.vault.db, library.settings_salt, {"blurry": 0.5}
        )

        def _add(session: Session):
            picture = Picture(file_path="/tmp/unchanged.png", smart_score=3.3)
            session.add(picture)
            session.commit()
            session.refresh(picture)
            return picture.id

        picture_id = server.vault.db.run_task(_add)

        changed = reconcile_settings_fingerprint(
            server.vault.db, library.settings_salt, {"blurry": 0.5}
        )

        assert changed is False
        score = server.vault.db.run_immediate_read_task(
            lambda session: session.get(Picture, picture_id).smart_score
        )
        assert score == pytest.approx(3.3)

    def test_the_first_ever_reconcile_invalidates_nothing(self, server):
        """A library that has never recorded one has nothing to repair."""
        from pixlstash.services.library_settings_service import (
            reconcile_settings_fingerprint,
        )

        library = server.library_registry.active_library()

        def _clear(session: Session):
            row = session.exec(select(LibrarySettings)).first()
            row.settings_fingerprint = None
            session.add(row)
            session.commit()

        server.vault.db.run_task(_clear)

        assert (
            reconcile_settings_fingerprint(
                server.vault.db, library.settings_salt, {"blurry": 0.5}
            )
            is False
        )

    def test_a_missing_salt_is_skipped_rather_than_hashed_unkeyed(self, server):
        """An unkeyed hash in a portable folder is the thing being avoided."""
        from pixlstash.services.library_settings_service import (
            reconcile_settings_fingerprint,
        )

        assert (
            reconcile_settings_fingerprint(server.vault.db, None, {"blurry": 0.5})
            is False
        )


class TestRequestBody:
    """A config PATCH body that is not a JSON object answers 422."""

    @pytest.mark.parametrize(
        "body",
        [
            b"[1]",
            b"example-not-json",
            b"[" * 20000 + b"]" * 20000,
            b'{"a": ' + b"1" * 5000 + b"}",
        ],
    )
    def test_a_body_that_is_not_a_json_object_answers_422(self, server, body):
        response = _owner(server).patch(
            f"{API}/users/me/config",
            content=body,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422, response.text


class TestValueTypes:
    """A value a number setting cannot hold answers 400 and is not saved."""

    @staticmethod
    def _patch(client, key, raw):
        """PATCH ``{key: raw}``, *raw* being JSON text (1e999 reads as infinity)."""
        return client.patch(
            f"{API}/users/me/config",
            content=f'{{"{key}": {raw}}}',
            headers={"Content-Type": "application/json"},
        )

    @pytest.mark.parametrize(
        "key, raw, detail",
        [
            ("columns", "{}", "columns must be an integer"),
            ("columns", str(2**70), "columns must be an integer"),
            (
                "thumbnail_size_level",
                "1e999",
                "thumbnail_size_level must be an integer",
            ),
            ("stack_strictness", '"nan"', "stack_strictness must be a number"),
            ("max_vram_gb", "[1]", "max_vram_gb must be a number"),
            (
                "similarity_character",
                '"example-word"',
                "similarity_character must be an integer",
            ),
        ],
    )
    def test_a_value_the_setting_cannot_hold_is_refused(self, server, key, raw, detail):
        client = _owner(server)
        before = client.get(f"{API}/users/me/config").json()[key]
        response = self._patch(client, key, raw)
        assert response.status_code == 400, response.text
        assert response.json()["detail"] == detail
        assert client.get(f"{API}/users/me/config").json()[key] == before

    def test_an_infinite_sidebar_width_is_ignored(self, server):
        client = _owner(server)
        before = client.get(f"{API}/users/me/config").json()["sidebar_width"]
        response = self._patch(client, "sidebar_width", "1e999")
        assert response.status_code == 200, response.text
        assert client.get(f"{API}/users/me/config").json()["sidebar_width"] == before

    def test_the_library_keeps_the_character_as_an_integer(self, server):
        response = self._patch(_owner(server), "similarity_character", "5.5")
        assert response.status_code == 200, response.text
        assert library_settings_service.get_similarity_character(server.vault.db) == 5

    def test_a_number_sent_as_text_or_a_float_is_saved(self, server):
        client = _owner(server)
        response = client.patch(
            f"{API}/users/me/config", json={"columns": "5", "stack_strictness": 0.5}
        )
        assert response.status_code == 200, response.text
        body = client.get(f"{API}/users/me/config").json()
        assert (body["columns"], body["stack_strictness"]) == (5, 0.5)


class TestTagShortcuts:
    """The tags of the lightbox's Q and R keys, in their own hub table (#3898)."""

    def test_neither_key_has_a_tag_by_default(self, server):
        body = _owner(server).get(f"{API}/users/me/config").json()
        assert body["tag_shortcuts"] == ["", ""]

    def test_a_patch_round_trips_trimmed(self, server):
        client = _owner(server)
        url = f"{API}/users/me/config"
        response = client.patch(url, json={"tag_shortcuts": [" Portfolio ", "  "]})
        assert response.status_code == 200, response.text
        assert response.json()["updated"] is True
        assert client.get(url).json()["tag_shortcuts"] == ["Portfolio", ""]

        again = client.patch(url, json={"tag_shortcuts": ["Portfolio", ""]})
        assert again.json()["updated"] is False

        # A patch about something else leaves them alone; blanks clear them.
        client.patch(url, json={"font_size": "large"})
        assert client.get(url).json()["tag_shortcuts"] == ["Portfolio", ""]
        client.patch(url, json={"tag_shortcuts": ["", ""]})
        assert client.get(url).json()["tag_shortcuts"] == ["", ""]

    @pytest.mark.parametrize(
        "tags",
        [
            None,
            "portfolio",
            ["portfolio"],
            ["a", "b", "c"],
            ["a", 1],
            ["a", None],
            ["x" * 201, ""],
            ["__tag", ""],
            ["", " __tag:engine"],
        ],
    )
    def test_anything_else_is_refused_and_saves_nothing(self, server, tags):
        client = _owner(server)
        url = f"{API}/users/me/config"
        client.patch(url, json={"tag_shortcuts": ["kept", ""]})
        response = client.patch(url, json={"tag_shortcuts": tags, "font_size": "large"})
        assert response.status_code == 400, response.text
        body = client.get(url).json()
        assert body["tag_shortcuts"] == ["kept", ""]
        assert body["font_size"] == "medium"

    def test_a_patch_refused_elsewhere_saves_no_tags(self, server):
        client = _owner(server)
        url = f"{API}/users/me/config"
        response = client.patch(
            url, json={"tag_shortcuts": ["a", "b"], "no_such_setting": 1}
        )
        assert response.status_code == 400, response.text
        assert client.get(url).json()["tag_shortcuts"] == ["", ""]


class TestFontSize:
    """The font size is the owner's, kept in its own hub table."""

    def test_default_when_nothing_is_stored(self, server):
        body = _owner(server).get(f"{API}/users/me/config").json()
        assert body["font_size"] == "medium"

    def test_a_patch_round_trips(self, server):
        client = _owner(server)
        response = client.patch(f"{API}/users/me/config", json={"font_size": "large"})
        assert response.status_code == 200, response.text
        assert response.json()["updated"] is True
        assert client.get(f"{API}/users/me/config").json()["font_size"] == "large"

    def test_the_same_size_again_is_not_an_update(self, server):
        client = _owner(server)
        client.patch(f"{API}/users/me/config", json={"font_size": "large"})
        response = client.patch(f"{API}/users/me/config", json={"font_size": "large"})
        assert response.status_code == 200, response.text
        assert response.json()["updated"] is False

    def test_an_unknown_size_is_refused(self, server):
        client = _owner(server)
        response = client.patch(f"{API}/users/me/config", json={"font_size": "huge"})
        assert response.status_code == 400, response.text
        body = client.get(f"{API}/users/me/config").json()
        assert body["font_size"] == "medium"

    def test_a_patch_refused_elsewhere_saves_no_font_size(self, server):
        client = _owner(server)
        response = client.patch(
            f"{API}/users/me/config",
            json={"font_size": "large", "no_such_setting": 1},
        )
        assert response.status_code == 400, response.text
        body = client.get(f"{API}/users/me/config").json()
        assert body["font_size"] == "medium"


class TestRandomSortSeed:
    """The Random sort's seed outlives a restart, in its own hub table (#3822)."""

    def test_a_seed_round_trips_and_null_clears_it(self, server):
        client = _owner(server)
        url = f"{API}/users/me/config"
        assert client.get(url).json()["random_sort_seed"] is None

        sort = client.get(url).json()["sort"]
        response = client.patch(url, json={"random_sort_seed": 4242})
        assert response.status_code == 200, response.text
        assert response.json()["updated"] is True
        body = client.get(url).json()
        assert body["random_sort_seed"] == 4242
        # The stored sort never reads RANDOM, which an older build refuses.
        assert body["sort"] == sort

        # A patch about something else leaves the seed alone.
        client.patch(url, json={"descending": False})
        assert client.get(url).json()["random_sort_seed"] == 4242

        client.patch(url, json={"random_sort_seed": None})
        assert client.get(url).json()["random_sort_seed"] is None

    @pytest.mark.parametrize("seed", [-1, 2**31, True, 1.5, "7"])
    def test_a_bad_seed_is_refused(self, server, seed):
        client = _owner(server)
        url = f"{API}/users/me/config"
        client.patch(url, json={"random_sort_seed": 7})
        response = client.patch(url, json={"random_sort_seed": seed})
        assert response.status_code == 400, response.text
        assert client.get(url).json()["random_sort_seed"] == 7


class TestReducedMotion:
    """The Reduced motion switch, kept in its own hub table."""

    def test_it_is_off_and_a_patch_round_trips(self, server):
        client = _owner(server)
        url = f"{API}/users/me/config"
        assert client.get(url).json()["reduced_motion"] is False

        response = client.patch(url, json={"reduced_motion": True})
        assert response.status_code == 200, response.text
        assert response.json()["updated"] is True
        assert client.get(url).json()["reduced_motion"] is True

        # The same value again is not an update, and neither is another setting.
        assert (
            client.patch(url, json={"reduced_motion": True}).json()["updated"] is False
        )
        client.patch(url, json={"font_size": "large"})
        assert client.get(url).json()["reduced_motion"] is True

        client.patch(url, json={"reduced_motion": False})
        assert client.get(url).json()["reduced_motion"] is False

    @pytest.mark.parametrize("value", [None, 1, "true"])
    def test_a_value_that_is_not_a_boolean_is_refused(self, server, value):
        client = _owner(server)
        url = f"{API}/users/me/config"
        response = client.patch(url, json={"reduced_motion": value})
        assert response.status_code == 400, response.text
        assert client.get(url).json()["reduced_motion"] is False
