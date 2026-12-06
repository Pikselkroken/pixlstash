"""The grid's date filter: ``created_from`` (inclusive) and ``created_before``.

One module-scoped server; every assertion names its own pictures by id, so
the state other tests leave behind cannot change an answer.
"""

import tempfile
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import Session, delete, select

from pixlstash.db_models import Picture, PictureStack
from pixlstash.server import Server
from pixlstash.services.smart_sets import SmartFilterError, normalise_filter
from pixlstash.utils.query.predicate_filter import PredicateFilter, parse_instant

JAN = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
FEB = datetime(2026, 2, 15, 12, 0, tzinfo=timezone.utc)
MAR = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
FEB_START = "2026-02-01T00:00:00Z"
MAR_START = "2026-03-01T00:00:00Z"


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        with Server(f"{temp_dir}/server-config.json") as srv:
            yield srv


@pytest.fixture(scope="module")
def client(server):
    client = TestClient(server.api)
    response = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert response.status_code == 200, response.text
    return client


@pytest.fixture
def pictures(server):
    rows = {"jan": JAN, "feb": FEB, "mar": MAR, "undated": None}

    def create(session: Session):
        made = {
            name: Picture(file_path=f"dated/{name}.png", created_at=at)
            for name, at in rows.items()
        }
        session.add_all(made.values())
        session.commit()
        return {name: pic.id for name, pic in made.items()}

    ids = server.vault.db.run_task(create)
    yield ids

    def remove(session: Session):
        session.exec(delete(Picture).where(Picture.id.in_(ids.values())))
        session.commit()

    server.vault.db.run_task(remove)


def _names(ids, found):
    return {name for name, pid in ids.items() if pid in found}


def _matching(server, ids, **bounds):
    def query(session: Session):
        stmt = PredicateFilter(**bounds).apply(
            select(Picture.id).where(Picture.id.in_(ids.values()))
        )
        return set(session.exec(stmt).all())

    return _names(ids, server.vault.db.run_immediate_read_task(query))


def test_newer_than_is_inclusive_of_its_bound(server, pictures):
    assert _matching(server, pictures, created_from=FEB) == {"feb", "mar"}


def test_older_than_is_exclusive_of_its_bound(server, pictures):
    assert _matching(server, pictures, created_before=FEB) == {"jan"}


def test_between_is_both(server, pictures):
    found = _matching(
        server,
        pictures,
        created_from=parse_instant("f", FEB_START),
        created_before=parse_instant("b", MAR_START),
    )
    assert found == {"feb"}


def test_no_bounds_filters_nothing_and_undated_never_matches(server, pictures):
    assert _matching(server, pictures) == {"jan", "feb", "mar", "undated"}
    assert "undated" not in _matching(
        server, pictures, created_from=datetime(1970, 1, 1, tzinfo=timezone.utc)
    )


def test_parse_instant_reads_offsets_dates_and_naive_as_utc():
    assert parse_instant("x", "2026-02-01T01:00:00+01:00") == datetime(
        2026, 2, 1, tzinfo=timezone.utc
    )
    assert parse_instant("x", "2026-02-01") == datetime(2026, 2, 1, tzinfo=timezone.utc)
    assert parse_instant("x", "2026-02-01T00:00:00.000Z") == datetime(
        2026, 2, 1, tzinfo=timezone.utc
    )
    assert parse_instant("x", None) is None
    assert parse_instant("x", "") is None
    with pytest.raises(HTTPException) as exc:
        parse_instant("created_from", "last tuesday")
    assert exc.value.status_code == 422


def _count(client, ids, **params):
    response = client.get("/api/v1/pictures/count", params={"id": list(ids), **params})
    assert response.status_code == 200, response.text
    return response.json()["count"]


def test_the_listing_routes_apply_the_range(client, pictures):
    ids = pictures.values()
    assert _count(client, ids) == 4
    assert _count(client, ids, created_from=FEB_START) == 2
    assert _count(client, ids, created_before=FEB_START) == 1
    assert _count(client, ids, created_from=FEB_START, created_before=MAR_START) == 1
    response = client.get(
        "/api/v1/pictures",
        params={
            "id": list(ids),
            "created_from": FEB_START,
            "created_before": MAR_START,
        },
    )
    assert response.status_code == 200, response.text
    assert {row["id"] for row in response.json()} == {pictures["feb"]}


@pytest.mark.parametrize("param", ["created_from", "created_before"])
def test_the_route_rejects_a_bad_date_with_422(client, param):
    response = client.get("/api/v1/pictures", params={param: "soon"})
    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    "path", ["/api/v1/pictures", "/api/v1/pictures/count", "/api/v1/pictures/stream"]
)
@pytest.mark.parametrize(
    "param",
    [
        # #3034: a relationship reached ``Picture.find``'s column filter and
        # SQLAlchemy raised, an Internal Server Error.
        "tags",
        "faces",
        "find",
        # #3038: columns the rows do not show, or show narrowed to a link.
        "full_sha",
        "ocr_text",
        "library_id",
        "width",
        "stack_id",
        "stack_position",
        # ``find``'s own arguments, which the URL must not set.
        "include_deleted",
        "select_fields",
        "session",
        # The names the listing's parsing fills in, never the URL (``tag`` is).
        "tags_filter",
        "comfyui_loras_filter",
    ],
)
def test_an_undeclared_picture_filter_is_a_400(client, path, param):
    response = client.get(path, params={param: "1"})
    assert response.status_code == 400, response.text
    assert f"'{param}'" in response.json()["detail"]


@pytest.mark.parametrize(
    "path", ["/api/v1/pictures", "/api/v1/pictures/count", "/api/v1/pictures/stream"]
)
def test_the_declared_column_filters_still_filter(client, pictures, path):
    jan = pictures["jan"]

    def ids(**params):
        response = client.get(path, params={"id": list(pictures.values()), **params})
        assert response.status_code == 200, response.text
        body = response.json()
        if "count" in body:
            return body["count"]
        rows = body["pictures"] if isinstance(body, dict) else body
        return len(rows)

    assert ids() == 4
    assert ids(id=[jan]) == 1
    assert ids(reference_folder_id="999999") == 0
    assert ids(import_source_folder="/home/me/nowhere") == 0
    # A key ``find`` ignores stays ignored.
    assert ids(cb="1") == 4
    assert ids(search="1") == 4


def test_the_stats_sidebar_counts_the_range(client, pictures):
    # The sidebar's total is its own query (picture_stats), not the listing's.
    def total(**params):
        response = client.get(
            "/api/v1/pictures/stats", params={"file_path_prefix": "dated", **params}
        )
        assert response.status_code == 200, response.text
        return response.json()["total"]

    assert total() == 4
    assert total(created_from=FEB_START) == 2


def test_a_stack_shows_by_its_member_inside_the_range(server):
    # The cover was made in January, a variant in March: a March range must
    # still show the stack, represented by the variant.
    def create(session: Session):
        stack = PictureStack()
        session.add(stack)
        session.flush()
        cover = Picture(stack_id=stack.id, stack_position=0, created_at=JAN)
        variant = Picture(stack_id=stack.id, stack_position=1, created_at=MAR)
        session.add_all([cover, variant])
        session.commit()
        return stack.id, cover.id, variant.id

    stack_id, cover_id, variant_id = server.vault.db.run_task(create)
    try:

        def leaders(session: Session):
            return {
                p.id
                for p in Picture.find(
                    session,
                    stack_leaders_only=True,
                    created_from=FEB,
                    id=[cover_id, variant_id],
                )
            }

        assert server.vault.db.run_immediate_read_task(leaders) == {variant_id}
    finally:

        def remove(session: Session):
            session.exec(delete(Picture).where(Picture.stack_id == stack_id))
            session.exec(delete(PictureStack).where(PictureStack.id == stack_id))
            session.commit()

        server.vault.db.run_task(remove)


def test_a_smart_set_keeps_a_date_rule_and_refuses_a_bad_one():
    kept = normalise_filter(
        f"created_from={FEB_START}&created_before={MAR_START}&sort=DATE"
    )
    assert kept == (
        "created_from=2026-02-01T00%3A00%3A00Z&created_before=2026-03-01T00%3A00%3A00Z"
    )
    with pytest.raises(SmartFilterError):
        normalise_filter("created_before=soon")
