"""Face clusters, on synthetic embeddings (no server)."""

import tracemalloc
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scipy.cluster.hierarchy import fcluster, linkage
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from pixlstash.db_models import Character, Face, Picture
from pixlstash.routes import character_face_clusters
from pixlstash.services import face_clusters
from pixlstash.services.face_clusters import (
    NotThePersonsFace,
    centrality,
    centroid,
    cluster_faces,
    probable_faces,
    ranked_by_likeness,
    reference_centre_id,
    reference_cluster,
    reference_cluster_faces,
    reference_cluster_ids,
    reference_shares,
    seeded_cluster,
    set_reference_cluster,
    vector,
)

RNG = np.random.default_rng(3)
DIM = 64


def _person():
    return RNG.standard_normal(DIM)


def _faces_of(person, ids, spread=0.5):
    return [(pid, person + RNG.standard_normal(DIM) * spread) for pid in ids]


def test_two_people_and_a_stranger_give_two_clusters_and_one_unclustered():
    a, b, stranger = _person(), _person(), _person()
    faces = _faces_of(a, range(1, 9)) + _faces_of(b, range(11, 16))
    faces.append((99, stranger))
    clusters, unclustered = cluster_faces(faces, 0.45)
    assert [sorted(pid for pid, _ in c.members) for c in clusters] == [
        list(range(1, 9)),
        list(range(11, 16)),
    ]
    assert unclustered == [99]
    assert all(c.cohesion > 0.45 for c in clusters)


def test_the_planted_centre_is_the_most_central_member():
    person = _person()
    faces = [(1, person)] + _faces_of(person, range(2, 12), spread=0.8)
    (cluster,), _ = cluster_faces(faces, 0.3)
    assert cluster.members[0][0] == 1
    scores = [c for _, c in cluster.members]
    assert scores == sorted(scores, reverse=True)
    assert np.allclose(centrality([person, person * 2]), [1.0, 1.0])


def test_past_the_bound_a_sample_is_linked_and_the_rest_join_their_group(
    monkeypatch,
):
    """Average linkage holds every pair of faces, so a person with more than
    ``_MOST_LINKED`` is linked on a sample; the others join the group they are
    most like, or stay unclustered as a stranger does."""
    rng = np.random.default_rng(41)
    looks = [rng.standard_normal(DIM) for _ in range(3)]
    faces = [
        (pid, looks[pid % 3] + rng.standard_normal(DIM) * 0.5) for pid in range(1, 301)
    ]
    faces += [(pid, rng.standard_normal(DIM)) for pid in range(1001, 1006)]
    exact_clusters, exact_unclustered = cluster_faces(faces)
    linked = []
    real_linkage = face_clusters.linkage

    def counted_linkage(units, **kwargs):
        linked.append(len(units))
        return real_linkage(units, **kwargs)

    monkeypatch.setattr(face_clusters, "linkage", counted_linkage)
    monkeypatch.setattr(face_clusters, "_MOST_LINKED", 60, raising=False)
    clusters, unclustered = cluster_faces(faces)
    assert linked == [60]
    assert unclustered == exact_unclustered == list(range(1001, 1006))
    assert [[pid for pid, _ in c.members] for c in clusters] == [
        [pid for pid, _ in c.members] for c in exact_clusters
    ]


@pytest.mark.parametrize("threshold", face_clusters.STRICTNESS.values())
@pytest.mark.parametrize("count", [2, 3, 5, 120])
def test_groups_are_those_of_the_cosine_distances(count, threshold):
    """The linkage takes squared distances, twice the cosine ones, so its cut is
    at twice the height."""
    rng = np.random.default_rng(count)
    looks = rng.standard_normal((4, 512))
    vectors = looks[np.arange(count) % 4 // 2] + rng.standard_normal((count, 512))
    vectors += rng.uniform(0, 0.9, (count, 1)) * rng.standard_normal((count, 512))
    tree = linkage(vectors, method="average", metric="cosine")
    groups = {}
    for pid, label in enumerate(fcluster(tree, 1 - threshold, "distance")):
        groups.setdefault(label, []).append(pid)
    clusters, unclustered = cluster_faces(list(enumerate(vectors)), threshold)
    found = [sorted(pid for pid, _ in c.members) for c in clusters]
    assert sorted([*found, *([pid] for pid in unclustered)]) == sorted(groups.values())


def test_equally_close_faces_come_in_the_order_of_their_exact_centrality():
    """Two faces are equally close to their centre but for the last bits, so a
    cluster has the very numbers of ``centrality`` and ``centroid``: rounded in
    another way, the pair would change places."""
    rng = np.random.default_rng(11)
    looks = rng.standard_normal((40, 512))
    faces = [
        (pid, (looks[pid % 40] + rng.standard_normal(512) * 0.6).astype(np.float32))
        for pid in range(1, 91)
    ]
    embeddings = dict(faces)
    clusters, _ = cluster_faces(faces)
    assert len(clusters) == 40
    for cluster in clusters:
        ids = sorted(pid for pid, _ in cluster.members)
        units = face_clusters._unit([embeddings[pid] for pid in ids])
        scores = zip(ids, centrality(units), strict=True)
        assert cluster.members == sorted(scores, key=lambda m: (-m[1], m[0]))
        assert np.array_equal(cluster.centroid, centroid(units))


def test_ranked_by_likeness_puts_the_centre_first_and_its_twin_above_others():
    a, b = _person(), _person()
    faces = _faces_of(a, range(1, 6)) + _faces_of(b, range(11, 16))
    centre = faces[7][1]
    faces.append((50, centre + RNG.standard_normal(DIM) * 0.05))
    ranked = ranked_by_likeness(faces, centre)
    assert ranked[0] == (13, pytest.approx(1.0))
    assert ranked[1][0] == 50
    values = [v for _, v in ranked]
    assert values == sorted(values, reverse=True)
    order = [pid for pid, _ in ranked]
    assert max(order.index(p) for p in range(11, 16)) < min(
        order.index(p) for p in range(1, 6)
    )
    assert ranked_by_likeness([], centre) == []


def test_a_seeded_cluster_ranks_every_face_by_the_picks_centre():
    a, b = _person(), _person()
    faces = _faces_of(a, range(1, 9)) + _faces_of(b, range(11, 16))
    cluster, ignored = seeded_cluster(faces, [1, 2, 3, 77])
    assert ignored == [77]
    assert sorted(pid for pid, _ in cluster.members) == sorted(p for p, _ in faces)
    values = [v for _, v in cluster.members]
    assert values == sorted(values, reverse=True)
    order = [pid for pid, _ in cluster.members]
    assert max(order.index(p) for p in range(1, 9)) < min(
        order.index(p) for p in range(11, 16)
    )
    by_id = dict(faces)
    expected = centroid([by_id[1], by_id[2], by_id[3]])
    assert cluster.centroid == pytest.approx(expected)
    assert 0 < cluster.cohesion < 1


def test_the_seeds_centroid_ranks_as_their_mean_likeness():
    """Why the seeded cluster ranks by one centre (#2738): mean likeness to each
    seed is the centroid likeness times a constant, so the order is the same."""
    a = _person()
    faces = _faces_of(a, range(1, 30), spread=1.2)
    seeds = [1, 5, 9, 14]
    cluster, _ = seeded_cluster(faces, seeds)
    units = {pid: vec / np.linalg.norm(vec) for pid, vec in faces}
    mean = {
        pid: float(np.mean([units[pid] @ units[s] for s in seeds])) for pid in units
    }
    assert [pid for pid, _ in cluster.members] == sorted(
        units, key=lambda pid: (-mean[pid], pid)
    )


def test_a_single_seed_holds_together_perfectly_and_no_seed_is_refused():
    faces = _faces_of(_person(), range(1, 5))
    cluster, ignored = seeded_cluster(faces, [2])
    assert cluster.cohesion == 1.0 and ignored == []
    assert cluster.members[0] == (2, pytest.approx(1.0))
    with pytest.raises(ValueError):
        seeded_cluster(faces, [98, 99])


def test_cohesion_is_the_mean_pair_likeness_without_a_pair_matrix():
    """Cohesion is the mean likeness of every two faces, but a likeness matrix
    of n faces is n * n floats: 128 MB at 4,000."""
    faces = _faces_of(_person(), range(1, 4001), spread=1.0)
    units = np.array([vec / np.linalg.norm(vec) for _, vec in faces])
    n = len(units)
    expected = ((units @ units.T).sum() - n) / (n * (n - 1))
    tracemalloc.start()
    try:
        cluster, _ = seeded_cluster(faces, range(1, n + 1))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert cluster.cohesion == pytest.approx(expected, abs=1e-12)
    assert peak < n * n * 8 // 4


def test_probable_faces_are_unassigned_look_alikes_on_other_pictures():
    """The best unassigned face a picture, never on a picture with the person's
    face, nor someone else's face, nor below the floor (an in-memory vault)."""
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    a, stranger = _person(), _person()
    with Session(engine) as session:
        person, other = Character(name="Wren"), Character(name="Ida")
        session.add_all([person, other])
        pictures = [Picture() for _ in range(6)]
        session.add_all(pictures)
        session.commit()
        hers, alike, twice, others, far, gone = (p.id for p in pictures)
        pictures[5].deleted = True

        def face(pid, index, vec, character=None):
            return Face(
                picture_id=pid,
                face_index=index,
                character_id=character,
                features=vec.astype(np.float32).tobytes(),
            )

        near = a + RNG.standard_normal(DIM) * 0.2
        session.add_all(
            [
                face(hers, 0, a, person.id),
                face(hers, 1, near),  # beside her own face: already ranked
                face(alike, 0, near),
                # Two look-alikes on one picture: the better one counts.
                face(twice, 0, a + RNG.standard_normal(DIM) * 0.1),
                face(twice, 1, near),
                face(others, 0, near, other.id),
                face(far, 0, stranger),
                face(gone, 0, near),
                face(alike, 1, a[: DIM // 2]),  # another width: not comparable
            ]
        )
        session.commit()
        vault = SimpleNamespace(
            db=SimpleNamespace(
                run_immediate_read_task=lambda fn, *args: fn(session, *args)
            )
        )
        found = probable_faces(vault, person.id, None, a)
        assert [f.picture_id for _, f, _ in found] == [twice, alike]
        twice_face = session.exec(
            select(Face).where(Face.picture_id == twice, Face.face_index == 0)
        ).one()
        assert found[0][0] == twice_face.id
        assert all(value >= 0.35 for *_, value in found)
        assert [
            f.picture_id
            for _, f, _ in probable_faces(vault, person.id, None, a, limit=1)
        ] == [twice]


def test_the_reference_ranks_against_the_face_it_was_picked_round():
    person = _person()
    faces = [(1, person)] + _faces_of(person, range(2, 8), spread=0.8)
    edge = max(faces[1:], key=lambda f: -float(np.dot(f[1], person)))[0]
    reference = [pid for pid, _ in faces]
    # Round its own centre, the planted face leads; round an edge face, that one.
    assert reference_cluster(faces, reference, None).members[0][0] == 1
    picked = reference_cluster(faces, reference, edge)
    assert picked.members[0] == (edge, pytest.approx(1.0))
    assert sorted(pid for pid, _ in picked.members) == reference
    # Only the saved faces are members; none left is no reference.
    assert [pid for pid, _ in reference_cluster(faces, [2, 3], None).members] in (
        [2, 3],
        [3, 2],
    )
    assert reference_cluster(faces, [99], None) is None


def test_picking_a_reference_never_reorders_the_clusters(monkeypatch):
    """ "Cluster N" stays the grid filter's numbering whatever the reference."""
    a, b = _person(), _person()
    faces = _faces_of(a, range(1, 9), 0.1) + _faces_of(b, range(11, 14), 0.1)
    clusters, _ = cluster_faces(faces, 0.45)
    best, shares = reference_shares(clusters, [11, 12])
    assert best == 1
    assert shares == [0.0, pytest.approx(2 / 3)]
    assert reference_shares(clusters, []) == (None, [0.0, 0.0])
    person = [face_clusters.PersonFace(pid, vec, None, None) for pid, vec in faces]
    monkeypatch.setattr(face_clusters, "read_person", lambda *_: (person, [11, 12], 11))
    numbered = face_clusters.person_cluster_ids(None, 98)
    assert [sorted(c) for c in numbered] == [list(range(1, 9)), [11, 12, 13]]


def test_a_single_face_is_unclustered():
    assert cluster_faces([(7, _person())]) == ([], [7])
    assert cluster_faces([]) == ([], [])


def test_a_stricter_threshold_splits_a_loose_cluster():
    a = _person()
    # A second person halfway to the first: one person loosely, two strictly.
    b = a + _person() * 0.9
    faces = _faces_of(a, range(1, 7), 0.3) + _faces_of(b, range(11, 17), 0.3)
    loose, _ = cluster_faces(faces, 0.35)
    strict, _ = cluster_faces(faces, 0.75)
    assert [len(c.members) for c in loose] == [12]
    assert len(strict) == 2


def test_an_embedding_without_a_direction_is_no_vector():
    assert vector(np.zeros(8, dtype=np.float32).tobytes()) is None
    assert vector(np.full(8, np.nan, dtype=np.float32).tobytes()) is None
    assert vector(b"") is None
    assert vector(np.ones(8, dtype=np.float32).tobytes()) is not None


def test_a_face_without_an_embedding_does_not_carry_the_person():
    """The reference cluster holds only faces that can steer (an in-memory vault)."""
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        person = Character(name="Ida")
        session.add(person)
        pictures = [Picture() for _ in range(3)]
        session.add_all(pictures)
        session.commit()
        first, second = _person(), _person()
        both, bare, plain = (p.id for p in pictures)
        # Picture `both` carries the person twice: its first face counts.
        session.add_all(
            [
                Face(
                    picture_id=both,
                    face_index=0,
                    character_id=person.id,
                    features=first.astype(np.float32).tobytes(),
                ),
                Face(
                    picture_id=both,
                    face_index=1,
                    character_id=person.id,
                    features=second.astype(np.float32).tobytes(),
                ),
                Face(picture_id=bare, face_index=0, character_id=person.id),
                Face(
                    picture_id=plain,
                    face_index=0,
                    character_id=person.id,
                    features=first.astype(np.float32).tobytes(),
                ),
            ]
        )
        session.commit()
        flat = Picture()
        session.add(flat)
        session.commit()
        session.add(
            Face(
                picture_id=flat.id,
                face_index=0,
                character_id=person.id,
                features=np.zeros(64, dtype=np.float32).tobytes(),
            )
        )
        session.commit()
        # No embedding, or one with no direction: neither carries the person.
        with pytest.raises(NotThePersonsFace) as refused:
            set_reference_cluster(session, person.id, [both, bare, flat.id])
        assert refused.value.picture_ids == [bare, flat.id]
        assert reference_cluster_ids(session, person.id) == []
        set_reference_cluster(session, person.id, [both, plain])
        assert reference_cluster_ids(session, person.id) == [both, plain]
        chosen = {
            f.picture_id: f.face_index
            for f in reference_cluster_faces(session, person.id, 10)
        }
        assert chosen == {both: 0, plain: 0}
        # A first face whose embedding has no direction gives way to the next.
        first_face = session.exec(
            select(Face).where(Face.picture_id == both, Face.face_index == 0)
        ).one()
        first_face.features = np.zeros(64, dtype=np.float32).tobytes()
        session.commit()
        chosen = {
            f.picture_id: f.face_index
            for f in reference_cluster_faces(session, person.id, 10)
        }
        assert chosen == {both: 1, plain: 0}
        # The face it was picked round is kept with it, and must be one of it.
        assert reference_centre_id(session, person.id) is None
        set_reference_cluster(session, person.id, [both, plain], centre=plain)
        assert reference_centre_id(session, person.id) == plain
        with pytest.raises(ValueError):
            set_reference_cluster(session, person.id, [both], centre=plain)
        assert reference_centre_id(session, person.id) == plain
        set_reference_cluster(session, person.id, [both, plain])
        assert reference_centre_id(session, person.id) is None


def test_person_clusters_are_recomputed_when_a_face_changes(monkeypatch):
    """The grid filter's cache never answers for faces it was not built from."""
    a, b = _person(), _person()
    faces = [
        face_clusters.PersonFace(pid, vec, None, None)
        for pid, vec in _faces_of(a, [1, 2, 3], 0.1) + _faces_of(b, [4, 5], 0.1)
    ]
    monkeypatch.setattr(face_clusters, "read_person", lambda *_: (faces, []))
    clusters = face_clusters.person_cluster_ids(None, 99)
    assert [sorted(c) for c in clusters] == [[1, 2, 3], [4, 5]]
    # Picture 3's face is re-read as the other person's.
    faces[2] = face_clusters.PersonFace(
        3, b + RNG.standard_normal(DIM) * 0.1, None, None
    )
    clusters = face_clusters.person_cluster_ids(None, 99)
    assert [sorted(c) for c in clusters] == [[3, 4, 5], [1, 2]]
    # The last face, its embedding the same, is on another picture now.
    faces[4] = face_clusters.PersonFace(6, faces[4].vector, None, None)
    clusters = face_clusters.person_cluster_ids(None, 99)
    assert [sorted(c) for c in clusters] == [[3, 4, 6], [1, 2]]


def _features(vec):
    return vec.astype(np.float32).tobytes()


@pytest.fixture
def view(monkeypatch):
    """The cluster view's route over one person: pictures 1-6 one look, 7-12 a
    second one, 13 a stranger. 14 is an unassigned face of the first look.

    ``grouped`` records how many faces each clustering linked.
    """
    rng = np.random.default_rng(5)
    first, stranger, other_pack = (rng.standard_normal(DIM) for _ in range(3))
    second = first + rng.standard_normal(DIM)

    def face(pid, look, **fields):
        fields = {"character_id": 1, "model_pack": "buffalo_l", **fields}
        features = _features(look + rng.standard_normal(DIM) * 0.3)
        return Face(picture_id=pid, features=features, **fields)

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Character(id=1, name="Person"))
        session.add_all([Picture(id=pid, score=pid % 5) for pid in range(1, 15)])
        session.commit()
        session.add_all([face(pid, first) for pid in range(1, 7)])
        session.add_all([face(pid, second) for pid in range(7, 13)])
        session.add(face(13, stranger))
        session.add(face(14, first, character_id=None))
        session.add_all(
            [
                face(pid, other_pack, face_index=1, model_pack="antelopev2")
                for pid in (6, 12)
            ]
        )
        session.commit()

    def read(func, *args):
        with Session(engine) as session:
            return func(session, *args)

    vault = SimpleNamespace(
        db=SimpleNamespace(run_immediate_read_task=read),
        _insightface_model_pack="buffalo_l",
    )
    app = FastAPI()
    # Under the server's prefix: the test client adds it to every path.
    app.include_router(
        character_face_clusters.create_router(SimpleNamespace(vault=vault)),
        prefix="/api/v1",
    )
    client = TestClient(app)

    def get(**params):
        answer = client.get("/face-clusters", params={"character_id": 1, **params})
        assert answer.status_code == 200, answer.text
        return answer.json()

    grouped = []
    real_linked = face_clusters._linked

    def counted_linked(vectors, threshold):
        grouped.append(len(vectors))
        return real_linked(vectors, threshold)

    monkeypatch.setattr(face_clusters, "_linked", counted_linked)
    monkeypatch.setattr(face_clusters, "_FEWEST_KEPT", 2)
    monkeypatch.setattr(face_clusters, "_PERSON_LABELS", {})
    monkeypatch.setattr(face_clusters, "_PERSON_CLUSTER_IDS", {})
    return SimpleNamespace(engine=engine, vault=vault, get=get, grouped=grouped)


# The strictness that tells the view fixture's two looks apart.
APART = 0.8


def _groups(answer):
    """The view's clusters and unclustered faces, as sorted picture ids."""
    return (
        [sorted(m["picture_id"] for m in c["members"]) for c in answer["clusters"]],
        [face["picture_id"] for face in answer["unclustered"]],
    )


def test_the_view_and_the_grid_filter_group_a_persons_faces_once(view):
    """A centre, picks and the grid filter change nothing about the groups, so
    none of them may pay for another clustering; a new strictness does."""
    opened = view.get()
    assert _groups(opened) == ([list(range(1, 13))], [13])
    assert view.get(centre=3)["centred"][0]["picture_id"] == 3
    assert view.get(seed=[2, 3])["seeded"]["size"] == 13
    assert face_clusters.person_cluster_ids(view.vault, 1) == [
        [m["picture_id"] for m in c["members"]] for c in opened["clusters"]
    ]
    assert view.grouped == [13]
    strict = view.get(threshold=APART)
    assert _groups(strict) == ([list(range(1, 7)), list(range(7, 13))], [13])
    assert view.get() == opened
    assert view.grouped == [13, 13]


@pytest.mark.parametrize("threshold", [face_clusters.SAME_PERSON, APART])
@pytest.mark.parametrize(
    "asked",
    [{}, {"centre": 9}, {"seed": [2, 8]}, {"centre": 13, "seed": [13, 14]}],
    ids=["open", "centre", "seed", "both"],
)
def test_kept_groups_answer_as_fresh_ones_whatever_the_reference(
    view, threshold, asked
):
    """The reference is read on every call: only the groups are kept."""
    view.get(threshold=threshold)
    for picked, centre in [([], None), ([8, 9, 10], None), ([1, 2, 13], 13)]:
        with Session(view.engine) as session:
            set_reference_cluster(session, 1, picked, centre)
        view.grouped.clear()
        kept = view.get(threshold=threshold, **asked)
        assert view.grouped == []
        face_clusters._PERSON_LABELS.clear()
        assert view.get(threshold=threshold, **asked) == kept
        assert view.grouped == [13]
        assert kept["reference_cluster"] == (picked or None)
        assert kept["reference_centre"] == centre


def _change_faces(session):
    """Pictures 1 and 2 are read again, as the second look."""
    for pid, like in ((1, 7), (2, 8)):
        changed, other = (
            session.exec(select(Face).where(Face.picture_id == picture)).one()
            for picture in (pid, like)
        )
        changed.features = other.features


def _unassign(session):
    for face in session.exec(select(Face).where(Face.picture_id == 6)):
        face.character_id = None


def _move_to_another_picture(session):
    """The stranger's face, its embedding the same, is on a picture 15 now."""
    session.add(Picture(id=15))
    session.flush()
    session.exec(select(Face).where(Face.picture_id == 13)).one().picture_id = 15


@pytest.mark.parametrize(
    ("change", "model_pack", "clusters", "unclustered"),
    [
        (_change_faces, "buffalo_l", [[1, 2, *range(7, 13)], [3, 4, 5, 6]], [13]),
        (_unassign, "buffalo_l", [[*range(7, 13)], [1, 2, 3, 4, 5]], [13]),
        (
            _move_to_another_picture,
            "buffalo_l",
            [[*range(1, 7)], [*range(7, 13)]],
            [15],
        ),
        (None, "antelopev2", [[6, 12]], []),
    ],
    ids=["face", "assignment", "picture", "model-pack"],
)
def test_a_changed_person_is_grouped_afresh(
    view, change, model_pack, clusters, unclustered
):
    before = [[*range(1, 7)], [*range(7, 13)]]
    assert _groups(view.get(threshold=APART)) == (before, [13])
    if change:
        with Session(view.engine) as session:
            change(session)
            session.commit()
    view.vault._insightface_model_pack = model_pack
    assert _groups(view.get(threshold=APART)) == (clusters, unclustered)


def test_only_a_few_bytes_per_face_are_kept(monkeypatch):
    """The scored groups of a few large people are megabytes. What is kept
    instead must still hold more groups than a byte counts, and large ids."""
    monkeypatch.setattr(face_clusters, "_PERSON_LABELS", {})
    monkeypatch.setattr(face_clusters, "_PERSON_CLUSTER_IDS", {})
    rng = np.random.default_rng(23)
    looks = rng.standard_normal((301, 512))
    vectors = (
        looks[index // 2] + rng.standard_normal(512) * 0.3 for index in range(601)
    )
    faces = [
        face_clusters.PersonFace(pid, vec.astype(np.float32), None, None)
        for pid, vec in enumerate(vectors, 70_000)
    ]
    monkeypatch.setattr(face_clusters, "read_person", lambda *_: (faces, [], None))
    fresh, alone = cluster_faces([(face.picture_id, face.vector) for face in faces])
    assert (len(fresh), alone) == (300, [70_600])
    members = [c.members for c in fresh]
    for _ in ("grouped", "from what is kept"):
        clusters, unclustered = face_clusters.person_clusters(faces)
        assert [c.members for c in clusters] == members
        assert unclustered == alone
        numbered = face_clusters.person_cluster_ids(None, 1)
        assert numbered == [[pid for pid, _ in group] for group in members]
    (labels,) = face_clusters._PERSON_LABELS.values()
    (listed,) = face_clusters._PERSON_CLUSTER_IDS.values()
    assert labels.nbytes <= 2 * len(faces)
    # An id a face, and a size for every two faces here.
    assert listed.nbytes <= 6 * len(faces)


def test_groups_are_kept_for_the_last_four_strictnesses(view):
    asked = [0.3, 0.4, 0.5, 0.6, 0.7]
    for threshold in [*asked, *asked[1:]]:
        view.get(threshold=threshold)
    assert len(view.grouped) == 5
    view.get(threshold=asked[0])
    assert len(view.grouped) == 6


def test_groups_in_use_stay_when_others_have_to_go(view):
    for threshold in [0.3, 0.4, 0.5, 0.6, 0.3, 0.7, 0.3]:
        view.get(threshold=threshold)
    assert len(view.grouped) == 5


def test_looking_at_other_groups_leaves_those_of_an_open_grid(view):
    """The grid asks again for every batch it scrolls to, however many people or
    strictnesses the cluster view was opened on meanwhile."""
    shown = face_clusters.person_cluster_ids(view.vault, 1, APART)
    for threshold in [0.3, 0.4, 0.5, 0.6]:
        view.get(threshold=threshold)
    assert face_clusters.person_cluster_ids(view.vault, 1, APART) == shown
    assert len(view.grouped) == 5


def test_an_open_grid_takes_no_place_of_the_view(view):
    asked = [0.3, 0.4, 0.5, 0.6]
    for threshold in asked:
        view.get(threshold=threshold)
    face_clusters.person_cluster_ids(view.vault, 1, APART)
    assert len(view.grouped) == 5
    for threshold in asked:
        view.get(threshold=threshold)
    assert len(view.grouped) == 5


def test_two_requests_for_the_same_new_groups_take_one_place(view, monkeypatch):
    for threshold in [0.3, 0.4, 0.5]:
        view.get(threshold=threshold)

    real_labels = face_clusters._labels
    faces, *_ = face_clusters.read_person(view.vault, 1, "buffalo_l")

    def grouped_meanwhile(units, picture_ids, threshold):
        monkeypatch.setattr(face_clusters, "_labels", real_labels)
        face_clusters.person_clusters(faces, threshold)
        return real_labels(units, picture_ids, threshold)

    monkeypatch.setattr(face_clusters, "_labels", grouped_meanwhile)
    view.get(threshold=0.6)
    assert len(view.grouped) == 5
    view.get(threshold=0.3)
    assert len(view.grouped) == 5


@pytest.mark.parametrize("pids", [[], [5]])
def test_fewer_than_two_faces_take_no_place(monkeypatch, pids):
    monkeypatch.setattr(face_clusters, "_PERSON_CLUSTER_IDS", {})
    faces = [face_clusters.PersonFace(pid, _person(), None, None) for pid in pids]
    monkeypatch.setattr(face_clusters, "read_person", lambda *_: (faces, [], None))
    assert face_clusters.person_clusters(faces) == ([], pids)
    assert face_clusters.person_cluster_ids(None, 1) == []
    assert not face_clusters._PERSON_CLUSTER_IDS


def test_the_view_keeps_nothing_for_a_person_with_few_faces(monkeypatch):
    """Making the key would only slow the first answer."""
    monkeypatch.setattr(face_clusters, "_PERSON_LABELS", {})
    look = _person()
    faces = [
        face_clusters.PersonFace(pid, vec, None, None)
        for pid, vec in _faces_of(look, range(1, face_clusters._FEWEST_KEPT + 1))
    ]
    for kept, some in enumerate([faces[:-1], faces]):
        clusters, unclustered = face_clusters.person_clusters(some)
        assert [len(c.members) for c in clusters] == [len(some)]
        assert unclustered == []
        assert len(face_clusters._PERSON_LABELS) == kept


def test_the_grids_first_page_reads_through_the_faces_once(view, monkeypatch):
    keys = []
    real_key = face_clusters._groups_key

    def counted_key(faces, threshold):
        keys.append(real_key(faces, threshold))
        return keys[-1]

    monkeypatch.setattr(face_clusters, "_groups_key", counted_key)
    shown = face_clusters.person_cluster_ids(view.vault, 1)
    assert len(keys) == 1
    assert face_clusters.person_cluster_ids(view.vault, 1) == shown
    assert view.grouped == [13]
