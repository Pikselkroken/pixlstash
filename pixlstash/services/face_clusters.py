"""Face clusters and a person's reference cluster.

A person's pictures can hold more than one individual: generated originals
drift from one picture to the next, and a character sheet drawn from text is
a new face altogether. This module groups a person's faces by identity, says
how typical each face is of its group, and keeps the one group the owner
picked as who the person *is*.

* :func:`cluster_faces` is average-linkage clustering on cosine distance, cut
  at ``1 - threshold``: two groups merge while the mean likeness between their
  faces clears *threshold*. Past ``_MOST_LINKED`` faces it clusters a sample
  and the rest join the group they are most like. Pure; no database.
* :func:`centrality` is each face's cosine similarity to its group's centroid
  (the mean of the unit embeddings). The cluster view sizes faces by it and
  the reference selectors take the most central first, so both agree on what
  "typical" means.
* :func:`ranked_by_likeness` ranks every face against one chosen face: the
  cluster view's centred ranking. Nothing is stored.
* :func:`reference_cluster` ranks the saved reference faces against the face
  they were picked round (or their centre): the cluster view's "Reference".
* :func:`seeded_cluster` ranks every face against the centre of picked
  pictures' faces, and :func:`probable_faces` finds unassigned faces near that
  centre: the cluster view's "From your picks". Nothing is stored.
* The person's **reference** is automatic until the owner picks one. Picked,
  it is a picture set linked to the person (``Character.reference_set_link_id``):
  any set the owner chose, which the reference then follows, or the set
  :func:`pick_cluster_in_session` keeps under the person for a picked face
  cluster. :func:`reference_cluster_ids` reads the link first, so every
  reader below, likeness, Edit person, sheets, Studio and training, agrees.
* The **reference cluster** is stored as picture ids at the moment of the pick
  (``CharacterReferenceMember``) and frozen: a picture added later never
  joins it. An id whose picture is deleted or no longer carries the person's
  face is dropped on read; a person with none left has no reference cluster.
  The face the owner centred on when picking is stored with it (``is_centre``)
  so the cluster view ranks the saved faces against that face, not against the
  centre of all of them.

With a reference cluster, both reference selectors take their faces from it,
most central first: ``select_reference_faces_for_character`` (sheet ranking,
the Sheets step's reference strip, grid likeness sort, face auto-assignment)
and ``dataset_picker.pick_references`` (the training-set picker).
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import islice

import numpy as np
import sqlalchemy as sa
from scipy.cluster.hierarchy import fcluster, linkage
from fastapi import HTTPException
from sqlmodel import Session, delete, select

from pixlstash.db_models import (
    Character,
    CharacterReferenceMember,
    Face,
    Picture,
    PictureSet,
    PictureSetMember,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services.picture_set_members import replace_members
from pixlstash.services.set_lock_service import enforce_set_not_locked

logger = get_logger(__name__)

# The default "same person" cut, the sheet ranking's SOME_AGREEMENT. The view's
# Loose / Normal / Strict steps sit either side of it. Placeholders until they
# are calibrated on real libraries (docs/backend_architecture.md §25.30).
SAME_PERSON = 0.45
STRICTNESS = {"loose": 0.35, "normal": SAME_PERSON, "strict": 0.55}

# Average linkage holds the distance of every pair of faces, so its memory grows
# with the square of their number and its time faster still. A person with more
# faces is clustered on a sample of this many.
_MOST_LINKED = 5000

# What person_clusters and person_cluster_ids rebuild their last answers from, in
# arrays of a few bytes per face, keyed on everything it is computed from. First
# each face's group, for the cluster view.
_PERSON_LABELS: dict[int, np.ndarray] = {}
# Then, for the grid, each cluster's size with its picture ids after it. Kept apart,
# so that looking at other people in the cluster view cannot push out the groups an
# open grid is filtered on.
_PERSON_CLUSTER_IDS: dict[int, np.ndarray] = {}
_PERSON_CLUSTERS_LOCK = threading.Lock()
# The cluster view keeps a person's groups from this many faces on. Fewer are
# grouped in a few milliseconds, and their first answer would be slower for the key.
_FEWEST_KEPT = 75

# A sheet cuts into six panels sharing one source picture; four of a person's
# pictures from one source is a sheet, not an edit or two.
_SHEET_PANELS = 4


@dataclass
class Cluster:
    """A group of a person's faces that look like one individual.

    Attributes:
        members: ``(picture_id, centrality)``, most central first.
        cohesion: The mean likeness between every two members.
        centroid: The unit mean of the members' unit embeddings.
    """

    members: list[tuple[int, float]]
    cohesion: float
    centroid: np.ndarray = field(repr=False)


def vector(features) -> np.ndarray | None:
    """A stored face embedding as a float vector.

    ``None`` when empty, zero or not finite: such a vector has no direction,
    and one of them would make the whole person's clustering fail.
    """
    if features is None:
        return None
    arr = np.frombuffer(bytes(features), dtype=np.float32)
    if not arr.size or not np.isfinite(arr).all() or not arr.any():
        return None
    return arr


def _unit(vectors) -> np.ndarray:
    arr = np.asarray(vectors, dtype=np.float64)
    return arr / np.maximum(np.linalg.norm(arr, axis=-1, keepdims=True), 1e-8)


def centroid(vectors) -> np.ndarray:
    """The unit mean of the unit *vectors*."""
    return _unit(_unit(vectors).mean(axis=0))


def centrality(vectors) -> list[float]:
    """Each vector's cosine similarity to the centroid of all of them."""
    if len(vectors) == 0:
        return []
    return [float(s) for s in _unit(vectors) @ centroid(vectors)]


def likeness(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine similarity of two centroids."""
    return float(np.clip(_unit(a) @ _unit(b), -1.0, 1.0))


def ranked_by_likeness(
    faces: list[tuple[int, np.ndarray]], centre: np.ndarray
) -> list[tuple[int, float]]:
    """``(picture_id, likeness to centre)``, most alike first."""
    if not faces:
        return []
    sims = np.clip(_unit([vec for _, vec in faces]) @ _unit(centre), -1.0, 1.0)
    return sorted(
        ((pid, float(s)) for (pid, _), s in zip(faces, sims, strict=True)),
        key=lambda m: (-m[1], m[0]),
    )


def cluster_faces(
    faces: list[tuple[int, np.ndarray]], threshold: float = SAME_PERSON
) -> tuple[list[Cluster], list[int]]:
    """Group *faces* by identity.

    Up to ``_MOST_LINKED`` faces are clustered exactly. Past it, a sample of
    that many is clustered and every other face joins the group whose faces it
    is most like on average, when that clears *threshold* as a merge must; one
    that clears it for no group is unclustered. A look with too few faces to
    land in the sample can therefore come out unclustered.

    Args:
        faces: ``(picture_id, embedding)``, one face per picture.
        threshold: The mean likeness two groups need to merge.

    Returns:
        ``(clusters, unclustered)``: clusters of two or more, largest first,
        and the picture ids of the faces that matched no one.
    """
    if len(faces) < 2:
        return [], [pid for pid, _ in faces]
    picture_ids = [pid for pid, _ in faces]
    units = _unit([vec for _, vec in faces])
    return _grouped(units, picture_ids, _labels(units, picture_ids, threshold))


def _grouped(
    units: np.ndarray, picture_ids: list[int], labels: np.ndarray
) -> tuple[list[Cluster], list[int]]:
    """:func:`cluster_faces`' answer from each face's group in *labels*."""
    groups: dict[int, list[int]] = {}
    for index, label in enumerate(labels.tolist()):
        groups.setdefault(label, []).append(index)
    clusters, unclustered = [], []
    for indices in groups.values():
        if len(indices) == 1:
            unclustered.append(picture_ids[indices[0]])
            continue
        vecs = units[indices]
        cohesion = _cohesion(vecs)
        # `centrality`, keeping the centre. The scaled copy comes first, as there:
        # both copies are then freed as one piece, large enough to go back to the
        # system. One after the other they would stay with the thread.
        likeness = (_unit(vecs) @ (centre := centroid(vecs))).tolist()
        members = sorted(
            zip((picture_ids[i] for i in indices), likeness, strict=True),
            key=lambda m: (-m[1], m[0]),
        )
        clusters.append(Cluster(members, cohesion, centre))
    clusters.sort(key=lambda c: (-len(c.members), c.members[0][0]))
    return clusters, sorted(unclustered)


def _labels(units: np.ndarray, picture_ids: list[int], threshold: float) -> np.ndarray:
    """Each face's group: average linkage cut at ``1 - threshold``, on a sample
    of ``_MOST_LINKED`` faces past that many (see :func:`cluster_faces`)."""
    if len(units) <= _MOST_LINKED:
        return _linked(units, threshold)
    # Golden-ratio hashing spreads the sample over the person's pictures, and a
    # face added later moves at most one other face out of it.
    keys = np.asarray(picture_ids, dtype=np.uint64) * np.uint64(0x9E3779B97F4A7C15)
    sample = np.sort(np.argsort(keys, kind="stable")[:_MOST_LINKED])
    _, sampled = np.unique(_linked(units[sample], threshold), return_inverse=True)
    # A face's mean likeness to a group's faces is its likeness to the mean of
    # their unit vectors: the measure two groups merge on.
    means = np.zeros((sampled.max() + 1, units.shape[1]))
    np.add.at(means, sampled, units[sample])
    means /= np.bincount(sampled)[:, None]
    labels = np.empty(len(units), dtype=np.int64)
    labels[sample] = sampled
    rest = np.setdiff1d(np.arange(len(units)), sample)
    alone = len(means)
    # In blocks: with every sampled face its own group, all at once would be
    # tens of thousands of faces by 5,000 groups.
    for start in range(0, len(rest), 1024):
        block = rest[start : start + 1024]
        likeness = units[block] @ means.T
        best = likeness.argmax(axis=1)
        joins = likeness[np.arange(len(block)), best] >= threshold
        labels[block[joins]] = best[joins]
        unmatched = block[~joins]
        labels[unmatched] = np.arange(alone, alone + len(unmatched))
        alone += len(unmatched)
    return labels


def _linked(units: np.ndarray, threshold: float) -> np.ndarray:
    return fcluster(
        linkage(units, method="average", metric="cosine"),
        t=1.0 - threshold,
        criterion="distance",
    )


def _cohesion(units: np.ndarray) -> float:
    """The mean likeness between every two of the unit *units*; 1.0 for one."""
    n = len(units)
    if n < 2:
        return 1.0
    # Every ordered pair's likeness, each face with itself included, sums to
    # the squared length of the summed vectors: no n-by-n matrix is built.
    summed = units.sum(axis=0)
    return float((summed @ summed - n) / (n * (n - 1)))


def seeded_cluster(
    faces: list[tuple[int, np.ndarray]], seed_ids
) -> tuple[Cluster, list[int]]:
    """Every one of *faces* ranked by likeness to the centre of the seeds' faces.

    The centroid of the seeds ranks faces in the same order as their mean
    likeness to each seed (that mean is ``|m|`` times the centroid likeness, ``m``
    the seeds' mean), so one centre serves both readings.

    Args:
        faces: ``(picture_id, embedding)``, one face per picture.
        seed_ids: The picked picture ids.

    Returns:
        ``(cluster, ignored)``: the cluster's members are all of *faces*, most
        alike first, its cohesion how well the seeds hold together; *ignored*
        the seed ids with no face in *faces*.

    Raises:
        ValueError: No seed has a face in *faces*.
    """
    wanted = set(seed_ids)
    seeds = [vec for pid, vec in faces if pid in wanted]
    if not seeds:
        raise ValueError(f"None of the seeds {sorted(wanted)} has a face here")
    ignored = sorted(wanted - {pid for pid, _ in faces})
    centre = centroid(seeds)
    cluster = Cluster(
        ranked_by_likeness(faces, centre), _cohesion(_unit(seeds)), centre
    )
    return cluster, ignored


def reference_cluster(
    faces: list[tuple[int, np.ndarray]], reference: list[int], centre: int | None
) -> Cluster | None:
    """The saved reference cluster as the cluster view shows it.

    Its members are the faces of *reference*, ranked by likeness to *centre*'s
    face (the face the owner picked them round), or to their own centroid when
    there is none. ``None`` when no face of *reference* is in *faces*.
    """
    chosen = set(reference)
    own = [(pid, vec) for pid, vec in faces if pid in chosen]
    if not own:
        return None
    middle = centroid([vec for _, vec in own])
    by_id = dict(own)
    target = by_id[centre] if centre in by_id else middle
    return Cluster(
        ranked_by_likeness(own, target),
        _cohesion(_unit([vec for _, vec in own])),
        middle,
    )


@dataclass
class PersonFace:
    """One face of a person, as the cluster view reads it."""

    picture_id: int
    vector: np.ndarray
    score: int | None
    source_picture_id: int | None
    format: str | None = None
    # The picture's shape, for the cluster view's tiles (`displayedAspectRatio`).
    width: int | None = None
    height: int | None = None
    thumbnail_width: int | None = None
    thumbnail_height: int | None = None
    orientation: int | None = None


def person_faces(
    session: Session, character_id: int, model_pack: str | None
) -> list[PersonFace]:
    """The person's faces: one a picture.

    Every picture counts, stacked or not, as it does for the reference
    selectors, so the view and what steers agree on what the cluster holds.
    Only embeddings from *model_pack* are compared, as the training-set picker
    does; a wholly legacy set (no pack recorded) is used as is. Where a picture
    carries the person twice, its first face counts.
    """
    rows = session.exec(
        select(
            Face.picture_id,
            Face.features,
            Face.model_pack,
            Picture.score,
            Picture.source_picture_id,
            Picture.format,
            Picture.width,
            Picture.height,
            Picture.thumbnail_width,
            Picture.thumbnail_height,
            Picture.orientation,
        )
        .join(Picture, Face.picture_id == Picture.id)
        .where(
            Face.character_id == character_id,
            Face.features.is_not(None),
            Picture.deleted.is_(False),
        )
        .order_by(Face.picture_id, Face.id)
    ).all()
    packs = {row[2] for row in rows}
    if model_pack and packs != {None}:
        rows = [row for row in rows if row[2] == model_pack]
    out, seen = [], set()
    for pid, features, _pack, score, source, fmt, *shape in rows:
        vec = vector(features)
        if pid in seen or vec is None:
            continue
        seen.add(pid)
        out.append(PersonFace(pid, vec, score, source, fmt, *shape))
    # Embeddings of another width (a pack change mid-refresh) cannot be compared.
    width = Counter(face.vector.size for face in out).most_common(1)
    return [face for face in out if width and face.vector.size == width[0][0]]


def _unassigned_rows(session: Session, character_id: int, model_pack: str | None):
    """Unassigned faces with an embedding, on live pictures with no face of the
    person; filtered by *model_pack* as :func:`person_faces` filters."""
    carrying = select(Face.picture_id).where(Face.character_id == character_id)
    rows = session.exec(
        select(
            Face.id,
            Face.picture_id,
            Face.features,
            Face.model_pack,
            Picture.score,
            Picture.source_picture_id,
            Picture.format,
            Picture.width,
            Picture.height,
            Picture.thumbnail_width,
            Picture.thumbnail_height,
            Picture.orientation,
        )
        .join(Picture, Face.picture_id == Picture.id)
        .where(
            Face.character_id.is_(None),
            Face.features.is_not(None),
            Picture.deleted.is_(False),
            Face.picture_id.not_in(carrying),
        )
    ).all()
    packs = {row[3] for row in rows}
    if model_pack and packs != {None}:
        rows = [row for row in rows if row[3] == model_pack]
    return rows


def probable_faces(
    vault,
    character_id: int,
    model_pack: str | None,
    centre: np.ndarray,
    floor: float = STRICTNESS["loose"],
    limit: int = 200,
) -> list[tuple[int, PersonFace, float]]:
    """Unassigned faces that look like *centre*: "probably" the person.

    The best face of each picture without one of the person's, at or above
    *floor*, most alike first, at most *limit*.

    Returns:
        ``(face_id, face, likeness)`` for each.
    """
    # ponytail: full scan of unassigned faces; a vector index if libraries pass ~100k faces
    rows = vault.db.run_immediate_read_task(_unassigned_rows, character_id, model_pack)
    best: dict[int, tuple[int, PersonFace, float]] = {}
    for face_id, pid, features, _pack, score, source, fmt, *shape in rows:
        vec = vector(features)
        # Embeddings of another width cannot be compared.
        if vec is None or vec.size != centre.size:
            continue
        value = likeness(vec, centre)
        if value >= floor and (pid not in best or value > best[pid][2]):
            best[pid] = (
                face_id,
                PersonFace(pid, vec, score, source, fmt, *shape),
                value,
            )
    return sorted(best.values(), key=lambda m: (-m[2], m[1].picture_id))[:limit]


def sheet_panels(faces: list[PersonFace]) -> set[int]:
    """The pictures cut from a character sheet: many share one source."""
    sources = Counter(f.source_picture_id for f in faces if f.source_picture_id)
    return {
        f.picture_id
        for f in faces
        if f.source_picture_id and sources[f.source_picture_id] >= _SHEET_PANELS
    }


def _carrying_face(
    session: Session, character_id: int, picture_ids, limit: int | None = None
) -> set[int]:
    """The live pictures among *picture_ids* (ids, or a select of them) with a
    face of the person that has an embedding: one without has nothing to steer
    with. With *limit*, the lowest ids up to it, read in pages so a large set
    costs only what the limit takes."""
    if not isinstance(picture_ids, sa.Select):
        picture_ids = list(picture_ids)
        if not picture_ids:
            return set()
    rows = session.exec(
        select(Face.picture_id, Face.features)
        .join(Picture, Face.picture_id == Picture.id)
        .where(
            Face.character_id == character_id,
            Face.picture_id.in_(picture_ids),
            Face.features.is_not(None),
            Picture.deleted.is_(False),
        )
        .order_by(Face.picture_id)
        .execution_options(yield_per=500)
    )
    live: set[int] = set()
    try:
        for pid, features in rows:
            # A zero or non-finite embedding has no direction to steer with either.
            if pid not in live and vector(features) is not None:
                live.add(pid)
                if limit is not None and len(live) >= limit:
                    break
    finally:
        rows.close()
    return live


# The most pictures of a linked set read as references: every reader puts them
# in one IN (...), which SQLite caps. Counted among the pictures with the face.
# shortcut: the lowest picture ids past it are taken, unranked; rank them if a
# real person needs a larger reference.
MAX_LINKED_REFERENCES = 5000


def linked_reference_set_id(session: Session, character_id: int) -> int | None:
    """The set linked as the person's reference, while both exist."""
    character = session.get(Character, character_id)
    set_id = character.reference_set_link_id if character is not None else None
    if set_id is None or session.get(PictureSet, set_id) is None:
        return None
    return int(set_id)


def reference_cluster_ids(session: Session, character_id: int) -> list[int]:
    """The person's picked reference as it stands: live pictures with their face.

    The linked set's (:func:`linked_reference_set_id`), else the reference
    cluster's; empty while the references are automatic.
    """
    set_id = linked_reference_set_id(session, character_id)
    if set_id is not None:
        # Filtered in SQL, so members without the face take no place.
        members = select(PictureSetMember.picture_id).where(
            PictureSetMember.set_id == set_id
        )
        return sorted(
            _carrying_face(session, character_id, members, MAX_LINKED_REFERENCES)
        )
    stored = session.exec(
        select(CharacterReferenceMember.picture_id).where(
            CharacterReferenceMember.character_id == character_id
        )
    ).all()
    live = _carrying_face(session, character_id, stored)
    return sorted(pid for pid in stored if pid in live)


def reference_centre_id(session: Session, character_id: int) -> int | None:
    """The face the reference cluster was picked round, while it is still in it."""
    pid = session.exec(
        select(CharacterReferenceMember.picture_id).where(
            CharacterReferenceMember.character_id == character_id,
            CharacterReferenceMember.is_centre.is_(True),
        )
    ).first()
    if pid is None or not _carrying_face(session, character_id, [pid]):
        return None
    return pid


class NotThePersonsFace(ValueError):
    """A picture asked for the reference cluster does not carry the person's face."""

    def __init__(self, picture_ids: list[int]):
        super().__init__(f"Pictures without this person's face: {picture_ids}")
        self.picture_ids = picture_ids


def set_reference_cluster(
    session: Session,
    character_id: int,
    picture_ids: list[int],
    centre: int | None = None,
) -> list[int]:
    """Replace the person's reference cluster with *picture_ids*; ``[]`` clears it.

    *centre*, one of *picture_ids*, is the face the owner picked them round;
    ``None`` when they were picked round a cluster's centre.

    Raises :class:`NotThePersonsFace` naming every id that does not carry the
    person's face, and stores nothing then; :class:`ValueError` for a *centre*
    outside *picture_ids*. Returns the stored ids. Commits nothing: it is
    part of the caller's transaction.
    """
    ids = sorted(set(picture_ids))
    if centre is not None and centre not in ids:
        raise ValueError(f"Centre {centre} is not one of the picked pictures")
    missing = sorted(set(ids) - _carrying_face(session, character_id, ids))
    if missing:
        raise NotThePersonsFace(missing)
    session.exec(
        delete(CharacterReferenceMember).where(
            CharacterReferenceMember.character_id == character_id
        )
    )
    for pid in ids:
        session.add(
            CharacterReferenceMember(
                character_id=character_id, picture_id=pid, is_centre=pid == centre
            )
        )
    logger.info(
        "Reference cluster of character %s set to %d pictures, centre %s",
        character_id,
        len(ids),
        centre,
    )
    return ids


def read_person_in_session(
    session: Session, character_id: int, model_pack: str | None
) -> (
    tuple[list[PersonFace], list[int], int | None, int | None, int | None, bool] | None
):
    """The person's faces, their reference, the face it was picked round, the
    set linked as it, the set a picked cluster is kept in, and whether the
    reference is a picked cluster; ``None`` for no person.

    A cluster pick keeps its rows and linking a set clears them, so rows mean
    the reference is the cluster, whichever set holds it (one made before
    ``reference_cluster_set_id`` was kept, too).
    """
    character = session.get(Character, character_id)
    if character is None:
        return None
    reference = reference_cluster_ids(session, character_id)
    # The set is the reference: a centre an undo or a set edit took out of it
    # is no centre.
    centre = reference_centre_id(session, character_id)
    return (
        person_faces(session, character_id, model_pack),
        reference,
        centre if centre in reference else None,
        linked_reference_set_id(session, character_id),
        character.reference_cluster_set_id,
        session.exec(
            select(CharacterReferenceMember.picture_id)
            .where(CharacterReferenceMember.character_id == character_id)
            .limit(1)
        ).first()
        is not None,
    )


def read_person(vault, character_id: int, model_pack: str | None):
    """:func:`read_person_in_session` on the vault's reader."""
    return vault.db.run_immediate_read_task(
        read_person_in_session, character_id, model_pack
    )


def model_pack_of(vault) -> str | None:
    """The InsightFace pack whose embeddings the person's faces are read in."""
    engine = getattr(vault, "_engine", None)
    return getattr(engine, "insightface_model_pack", None) or getattr(
        vault, "_insightface_model_pack", None
    )


def comparable_faces(faces: list, model_pack: str | None) -> list:
    """The faces among *faces* whose embeddings compare with *model_pack*'s.

    Embeddings of two InsightFace packs are not comparable. Faces without
    features never count (extraction sentinels and drawn faces record a pack
    too). The embedded faces of *model_pack* are kept; when no embedded face
    records a pack, all of them are kept as one pack, with a warning;
    otherwise none are.
    """
    embedded = [face for face in faces if face.features]
    same = [face for face in embedded if face.model_pack == model_pack]
    if same or any(face.model_pack is not None for face in embedded):
        return same
    if embedded:
        logger.warning(
            "%d face embedding(s) record no model pack; comparing them as one pack",
            len(embedded),
        )
    return embedded


def reference_shares(
    clusters: list[Cluster], reference: list[int]
) -> tuple[int | None, list[float]]:
    """How much of *reference* each cluster holds.

    The clusters keep their own order (largest first) whatever the reference:
    picking one never renumbers them.

    Returns:
        ``(best, shares)``: the index of the cluster holding most of
        *reference*, or ``None`` when none holds any; and each cluster's share
        of members in *reference*.
    """
    chosen = set(reference)
    shares = [
        sum(pid in chosen for pid, _ in c.members) / len(c.members) for c in clusters
    ]
    best = max(range(len(clusters)), key=lambda i: shares[i], default=None)
    if best is not None and shares[best] == 0:
        best = None
    return best, shares


def _groups_key(faces: list[PersonFace], threshold: float) -> int:
    """Everything the groups of *faces* are computed from."""
    # Not `hashlib`: it takes about four times as long, and from 2 KB on, a whole
    # vector, it gives up the interpreter lock. Beside a busy thread it can wait up
    # to 5 ms each time to have it back.
    key = hash(threshold)
    for face in faces:
        key = hash((key, face.picture_id, hash(face.vector.tobytes())))
    return key


def _kept(places: dict, key: int, make: Callable, store: bool = True) -> np.ndarray:
    """What *places* holds for *key*, else from *make*, and then kept if *store*."""
    with _PERSON_CLUSTERS_LOCK:
        kept = places.pop(key, None)
        if kept is not None:
            places[key] = kept
    if kept is None:
        kept = make()
        if not store:
            return kept
        # ponytail: keeps the four keys used last; more if five people's groups are
        # in use at once.
        with _PERSON_CLUSTERS_LOCK:
            while key not in places and len(places) >= 4:
                places.pop(next(iter(places)))
            places[key] = kept
    return kept


def _small(numbers: list[int]) -> np.ndarray:
    """*numbers*, none below zero, in the smallest type that holds them."""
    return np.array(numbers, np.min_scalar_type(max(numbers, default=0)))


def person_clusters(
    faces: list[PersonFace], threshold: float = SAME_PERSON, key: int | None = None
) -> tuple[list[Cluster], list[int]]:
    """:func:`cluster_faces` of a person's *faces*. From ``_FEWEST_KEPT`` faces on,
    the group of each face, the slow part, is kept for the next caller. *key* is
    their :func:`_groups_key`, from a caller that has it and keeps the answer
    itself: it is given what is kept here, and nothing more is kept for it."""
    picture_ids = [face.picture_id for face in faces]
    if len(faces) < 2:
        return [], picture_ids
    units = _unit([face.vector for face in faces])
    if len(faces) < _FEWEST_KEPT:
        labels = _labels(units, picture_ids, threshold)
    else:
        labels = _kept(
            _PERSON_LABELS,
            _groups_key(faces, threshold) if key is None else key,
            lambda: _small(_labels(units, picture_ids, threshold).tolist()),
            store=key is None,
        )
    return _grouped(units, picture_ids, labels)


def person_cluster_ids(
    vault, character_id: int, threshold: float = SAME_PERSON
) -> list[list[int]] | None:
    """The picture ids of each of the person's clusters, as the cluster view
    numbers them: "Cluster N" is entry ``N - 1``. ``None`` for no person.
    """
    found = read_person(vault, character_id, model_pack_of(vault))
    if found is None:
        return None
    faces = found[0]
    if len(faces) < 2:
        return []
    key = _groups_key(faces, threshold)

    def listed() -> np.ndarray:
        members = [c.members for c in person_clusters(faces, threshold, key)[0]]
        return _small([n for m in members for n in (len(m), *(pid for pid, _ in m))])

    # The grid asks once for its count and again for every stream batch.
    left = iter(_kept(_PERSON_CLUSTER_IDS, key, listed).tolist())
    return [list(islice(left, size)) for size in left]


def _cluster_set_in_session(session: Session, character_id: int) -> int | None:
    """The set under the person that holds their picked cluster, made the first
    time (in the caller's transaction) and found by id after; None for no such
    person.

    Raises:
        HTTPException: 423 when that set is locked.
    """
    character = session.get(Character, character_id)
    if character is None:
        return None
    kept = character.reference_cluster_set_id
    found = session.get(PictureSet, kept) if kept is not None else None
    if found is None:
        found = PictureSet(
            name=f"{character.name} reference",
            description="The face cluster picked as who this person is.",
            parent_character_id=character_id,
        )
        session.add(found)
        session.flush()
        character.reference_cluster_set_id = found.id
        session.add(character)
    enforce_set_not_locked(session, found, "replace the members of a locked set")
    return int(found.id)


def cluster_set_member_ids(session: Session, character_id: int) -> list[int]:
    """The pictures in the person's cluster set now; [] before the first pick."""
    character = session.get(Character, character_id)
    kept = character.reference_cluster_set_id if character is not None else None
    if kept is None:
        return []
    return list(
        session.exec(
            select(PictureSetMember.picture_id).where(PictureSetMember.set_id == kept)
        ).all()
    )


def pick_cluster_in_session(
    session: Session, character_id: int, picture_ids: list[int], centre: int | None
) -> tuple[list[int], int | None] | NotThePersonsFace | None:
    """Make *picture_ids* the person's reference cluster: the pick, the set under
    the person holding exactly it (made at the first pick) and the link, all in
    the caller's transaction, so a failure anywhere keeps none of it. ``[]``
    clears the pick and makes the reference automatic.

    Returns ``(the reference's ids, set id)``, the picked ids plus any stack
    siblings with the face the set keeps with them; None for no such person; a refusal
    (:class:`NotThePersonsFace`) is returned, not raised, since nothing is
    written before it and the writer should not log it as a failure.

    Raises:
        HTTPException: 423 when the person's cluster set is locked.
    """
    character = session.get(Character, character_id)
    if character is None:
        return None
    try:
        stored = set_reference_cluster(session, character_id, picture_ids, centre)
    except NotThePersonsFace as exc:
        return exc
    set_id = None
    if stored:
        set_id = _cluster_set_in_session(session, character_id)
        replace_members(session, set_id, stored)
    character.reference_set_link_id = set_id
    session.add(character)
    if stored:
        # Sets keep stacks whole, so a picked picture's stack siblings with
        # the face are in the reference too: answer what it holds.
        session.flush()
        stored = reference_cluster_ids(session, character_id)
    return stored, set_id


def _link_in_session(
    session: Session, character_id: int, set_id: int | None, keep_cluster: bool
) -> bool | None:
    character = session.get(Character, character_id)
    if character is None:
        return None
    if set_id is not None and session.get(PictureSet, set_id) is None:
        return False
    hidden = select(Character.id).where(Character.reference_picture_set_id == set_id)
    if set_id is not None and session.exec(hidden).first() is not None:
        # A person's hidden set holds their own pictures, not who they are.
        raise ValueError(f"Set {set_id} is a person's own hidden set")
    character.reference_set_link_id = set_id
    session.add(character)
    if not keep_cluster:
        session.exec(
            delete(CharacterReferenceMember).where(
                CharacterReferenceMember.character_id == character_id
            )
        )
    session.commit()
    logger.info("Reference of character %s linked to set %s", character_id, set_id)
    return True


def link_reference_set(
    vault, character_id: int, set_id: int | None, keep_cluster: bool = False
) -> bool | None:
    """Make *set_id* the person's reference; None makes it automatic.

    The reference cluster is cleared unless *keep_cluster* (a cluster pick,
    whose set this is). Answers None for no such person, False for no such
    set; raises ValueError for a person's hidden ``reference_picture_set``.
    On the vault's writer.
    """
    return vault.db.run_task(_link_in_session, character_id, set_id, keep_cluster)


def _link_picked_cluster_in_session(session: Session, character_id: int) -> int | None:
    linked = linked_reference_set_id(session, character_id)
    if linked is not None:
        return linked
    ids = reference_cluster_ids(session, character_id)
    if not ids:
        return None
    try:
        set_id = _cluster_set_in_session(session, character_id)
        replace_members(session, set_id, ids)
    except HTTPException as exc:
        logger.warning(
            "The reference cluster of character %s has no set to train on: %s",
            character_id,
            exc.detail,
        )
        return None
    character = session.get(Character, character_id)
    character.reference_set_link_id = set_id
    session.add(character)
    session.commit()
    logger.info(
        "Reference cluster of character %s kept in set %s, linked", character_id, set_id
    )
    return set_id


def _unlinked_picks(session: Session) -> list[int]:
    """The people with a picked cluster (rows) and no live linked reference set.

    A link to a deleted set counts as none: readers fall back to the cluster
    rows then, so training must get the set back too.
    """
    return list(
        session.exec(
            select(Character.id)
            .where(
                Character.reference_set_link_id.is_(None)
                | Character.reference_set_link_id.not_in(select(PictureSet.id))
            )
            .where(Character.id.in_(select(CharacterReferenceMember.character_id)))
            .order_by(Character.id)
        ).all()
    )


def link_picked_clusters(vault) -> int:
    """Give each cluster picked before picks were kept as sets its set: once.

    Called when a library opens, before background work starts, so the picked
    cluster is the reference without a new pick and every reader, training
    included, only reads. Returns how many people got their set.
    """
    linked = 0
    for character_id in vault.db.run_immediate_read_task(_unlinked_picks):
        try:
            if vault.db.run_task(_link_picked_cluster_in_session, character_id):
                linked += 1
        except Exception as exc:
            logger.error(
                "Could not keep the reference cluster of character %s in a set; "
                "it stays automatic for training until it is picked again: %s",
                character_id,
                exc,
                exc_info=True,
            )
    return linked


def reference_set_for_training(vault, character_id: int) -> int | None:
    """The set training uses as the person's reference; None while automatic.

    A read: an older cluster pick got its set when the library opened
    (:func:`link_picked_clusters`).
    """
    return vault.db.run_immediate_read_task(linked_reference_set_id, character_id)


def most_central(rows: list, vector_of) -> list:
    """*rows* ordered by how typical their face is of all of them, most first.

    Rows whose embedding is empty or of a minority width are left out.
    """
    vecs = [(row, vector_of(row)) for row in rows]
    vecs = [(row, vec) for row, vec in vecs if vec is not None]
    width = Counter(vec.size for _, vec in vecs).most_common(1)
    vecs = [(row, vec) for row, vec in vecs if width and vec.size == width[0][0]]
    scores = centrality([vec for _, vec in vecs])
    order = sorted(range(len(vecs)), key=lambda i: -scores[i])
    return [vecs[i][0] for i in order]


def reference_cluster_faces(
    session: Session, character_id: int, max_refs: int, model_pack: str | None = None
) -> list[Face]:
    """The person's faces on their reference cluster, most central first.

    With *model_pack*, only :func:`comparable_faces` are ranked and capped.
    Empty when the person has no reference cluster (or none of it is left).
    """
    ids = reference_cluster_ids(session, character_id)
    if not ids:
        return []
    faces = session.exec(
        select(Face)
        .where(
            Face.character_id == character_id,
            Face.picture_id.in_(ids),
            Face.features.is_not(None),
        )
        .order_by(Face.picture_id, Face.id)
    ).all()
    if model_pack:
        faces = comparable_faces(faces, model_pack)
    # The first usable face of each picture, as person_faces takes it.
    first = {}
    for face in faces:
        if vector(face.features) is not None:
            first.setdefault(face.picture_id, face)
    return most_central(list(first.values()), lambda face: vector(face.features))[
        :max_refs
    ]
