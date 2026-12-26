"""``GET /pictures?id=...`` with a view's filters returns only the ids the view holds.

The grid reads a picture another tab added through its own view's listing, the
filters plus ``id=``, and inserts what comes back (#3010). That is only right
while the listing intersects ``id`` with every filter the view sends, so each
view the grid can show is checked here: the ids of one picture that belongs
and one that does not go in, and only the first comes out.

One module-scoped server; every assertion names its own pictures by id.
"""

import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, delete

from pixlstash.db_models import (
    Character,
    Face,
    Picture,
    PictureSet,
    PictureSetMember,
)
from pixlstash.server import Server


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


NAMES = ("person", "in_set", "favourite", "loose", "deleted", "shared")


@pytest.fixture(scope="module")
def library(server, client):
    """A person, a set, a favourite, a loose, a scrapheaped and a shared picture.

    Each picture has a twin that every view holding it holds too, and no test
    asks for: a listing that dropped ``id=`` would return the twin as well.
    """

    def create(session: Session):
        person = Character(name="Someone")
        picture_set = PictureSet(name="Example set")
        session.add_all([person, picture_set])
        pics = {}
        for twin in ("", "_twin"):
            pics.update(
                {
                    f"person{twin}": Picture(
                        file_path=f"view/person{twin}.png", score=4
                    ),
                    f"in_set{twin}": Picture(file_path=f"view/sub/in_set{twin}.png"),
                    f"favourite{twin}": Picture(
                        file_path=f"view/favourite{twin}.png", favourite=True
                    ),
                    f"loose{twin}": Picture(file_path=f"view/loose{twin}.png"),
                    f"deleted{twin}": Picture(
                        file_path=f"view/deleted{twin}.png", deleted=True
                    ),
                    f"shared{twin}": Picture(file_path=f"view/shared{twin}.png"),
                }
            )
        session.add_all(pics.values())
        session.flush()
        for twin in ("", "_twin"):
            session.add(
                Face(
                    picture_id=pics[f"person{twin}"].id,
                    face_index=0,
                    character_id=person.id,
                )
            )
            session.add(
                PictureSetMember(
                    set_id=picture_set.id, picture_id=pics[f"in_set{twin}"].id
                )
            )
        session.commit()
        return {
            "person_id": person.id,
            "set_id": picture_set.id,
            **{name: pic.id for name, pic in pics.items()},
        }

    made = server.vault.db.run_task(create)
    token_ids = []
    for twin in ("", "_twin"):
        minted = client.post(
            "/api/v1/users/me/token",
            json={
                "description": f"Shared{twin}",
                "scope": "READ",
                "resource_type": "picture",
                "resource_id": made[f"shared{twin}"],
            },
        )
        assert minted.status_code == 200, minted.text
        token_ids.append(minted.json()["token_id"])
    yield made

    # A token outlives its picture's row: left, it would share the next picture
    # given that id.
    for token_id in token_ids:
        revoked = client.delete(f"/api/v1/users/me/token/{token_id}")
        assert revoked.status_code == 200, revoked.text

    def remove(session: Session):
        picture_ids = [made[name + twin] for name in NAMES for twin in ("", "_twin")]
        session.exec(delete(Face).where(Face.picture_id.in_(picture_ids)))
        session.exec(
            delete(PictureSetMember).where(PictureSetMember.set_id == made["set_id"])
        )
        session.exec(delete(Picture).where(Picture.id.in_(picture_ids)))
        session.exec(delete(PictureSet).where(PictureSet.id == made["set_id"]))
        session.exec(delete(Character).where(Character.id == made["person_id"]))
        session.commit()

    server.vault.db.run_task(remove)


# (view params, the picture the view holds, one it does not)
VIEWS = [
    pytest.param(
        lambda m: {"character_id": m["person_id"]}, "person", "loose", id="person"
    ),
    pytest.param(
        lambda m: {"character_ids": m["person_id"], "character_mode": "union"},
        "person",
        "loose",
        id="people",
    ),
    pytest.param(lambda m: {"set_id": m["set_id"]}, "in_set", "loose", id="set"),
    pytest.param(
        lambda m: {"set_ids": m["set_id"], "set_mode": "union"},
        "in_set",
        "loose",
        id="sets",
    ),
    pytest.param(
        lambda m: {"character_id": "UNASSIGNED"}, "loose", "person", id="unassigned"
    ),
    pytest.param(
        lambda m: {"only_deleted": "true"}, "deleted", "loose", id="scrapheap"
    ),
    pytest.param(lambda m: {"favourite": "1"}, "favourite", "loose", id="favourites"),
    pytest.param(lambda m: {"min_score": 3}, "person", "loose", id="rating"),
    pytest.param(
        lambda m: {"file_path_prefix": "view/sub"}, "in_set", "loose", id="folder"
    ),
    pytest.param(lambda m: {"shared_only": "true"}, "shared", "loose", id="shared"),
]


@pytest.mark.parametrize("view, holds, lacks", VIEWS)
def test_the_id_read_returns_only_what_the_view_holds(
    client, library, view, holds, lacks
):
    response = client.get(
        "/api/v1/pictures",
        params={
            **view(library),
            "id": [library[holds], library[lacks]],
            "fields": "grid",
            "sort": "DATE",
            "descending": "true",
        },
    )
    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()] == [library[holds]]


def test_without_a_filter_every_id_comes_back(client, library):
    """The positive control: "All pictures" holds every live picture asked for."""
    wanted = [library["person"], library["loose"]]
    response = client.get("/api/v1/pictures", params={"id": wanted, "fields": "grid"})
    assert response.status_code == 200, response.text
    assert sorted(row["id"] for row in response.json()) == sorted(wanted)


@pytest.mark.parametrize(
    "view, holds, lacks",
    [*VIEWS, pytest.param(lambda m: {}, "loose", "deleted", id="all")],
)
def test_an_id_with_an_odd_digit_names_no_picture(client, library, view, holds, lacks):
    """``?id=³`` passes ``isdigit()`` but not ``int()``: it matches nothing.

    Each view converted the id list with its own ``isdigit()`` and ``int()``,
    so the odd digit answered 500 instead of being left out.
    """
    response = client.get(
        "/api/v1/pictures",
        params={**view(library), "id": ["³", library[holds]], "fields": "grid"},
    )
    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()] == [library[holds]]
