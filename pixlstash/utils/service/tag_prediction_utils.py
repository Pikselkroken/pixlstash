from collections import defaultdict
from collections.abc import Collection

from sqlmodel import Session, select

from pixlstash.db_models.picture import Picture
from pixlstash.db_models.tag import (
    DEFAULT_SMART_SCORE_PENALIZED_TAGS,
    TAG_SENTINEL_LIKE_PATTERN,
    TAG_SENTINEL_ESCAPE_CHAR,
    Tag,
)
from pixlstash.db_models.tag_prediction import (
    PLUGIN_VERSION_SEPARATOR,
    TagPrediction,
    is_plugin_model_version,
)

PENALISED_TAG_SET = {t.strip().lower() for t in DEFAULT_SMART_SCORE_PENALIZED_TAGS}


def tags_scored_by_model(
    session: Session, tags: Collection[str] | None = None
) -> dict[str | None, set[str]]:
    """Per model version, the tags it gave a real score on some picture.

    A stored score alone does not make a tag known. The tagger also stores a
    0.0 placeholder for every tag on a picture it gave no score, including
    trigger words and names it was never trained on.

    Args:
        session: Active session.
        tags: Only look for these tags. ``None`` looks for every tag.
    """
    query = (
        select(TagPrediction.model_version, TagPrediction.tag)
        .join(Picture, Picture.id == TagPrediction.picture_id)
        .where(Picture.deleted.is_(False), TagPrediction.confidence > 0)
        .distinct()
    )
    if tags is not None:
        query = query.where(TagPrediction.tag.in_(tags))
    scored: dict[str | None, set[str]] = defaultdict(set)
    for version, tag in session.exec(query):
        scored[version].add(tag)
    return scored


def model_knows_tag(
    version: str | None,
    tag: str,
    scored_by_model: dict[str | None, set[str]],
    tagger_labels: frozenset[str],
) -> bool:
    """Whether a score of 0.0 from this model is an opinion on the tag.

    The built-in tagger lists its labels; a real score covers plugin taggers,
    which do not.
    """
    return tag in scored_by_model[version] or (
        tag in tagger_labels and not is_plugin_model_version(version)
    )


def recompute_anomaly_tag_uncertainty(session: Session, picture_id: int) -> None:
    """Recompute and persist ``anomaly_tag_uncertainty`` on a Picture.

    The score is computed dynamically from the model's raw confidence scores and
    the *current* ``Tag`` rows - it does not rely on ``TagPrediction.status`` so
    it stays correct whether tags were changed via the prediction workflow or
    edited directly.

    For each anomaly tag the model has scored:

    - Tag currently applied: score = ``1 - confidence``
      (human says the defect is present; the model was less than fully confident)
    - Tag not currently applied: score = ``confidence``
      (model says the defect is probably there; human hasn't accepted it)

    A higher value means a stronger disagreement between the model score and the
    current human label on at least one anomaly tag.

    Call this **after** any ``session.flush()`` that modifies ``Tag`` rows, and
    **before** ``session.commit()``, so the read sees the latest state.
    """
    # Built-in tagger rows only (see
    # :func:`~pixlstash.db_models.tag_prediction.feeds_anomaly_score`): raw
    # confidences are not comparable across models, so letting a tagger
    # plugin's rows in here would move the smart score with no user action.
    predictions = session.exec(
        select(TagPrediction.tag, TagPrediction.confidence).where(
            TagPrediction.picture_id == picture_id,
            ~TagPrediction.model_version.contains(PLUGIN_VERSION_SEPARATOR),
        )
    ).all()

    applied_tags = {
        row
        for row in session.exec(
            select(Tag.tag).where(
                Tag.picture_id == picture_id,
                Tag.tag.is_not(None),
                ~Tag.tag.like(
                    TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
                ),
            )
        ).all()
        if row is not None
    }

    scores: list[float] = []
    for tag, confidence in predictions:
        if tag is None or tag.strip().lower() not in PENALISED_TAG_SET:
            continue
        if tag in applied_tags:
            scores.append(1.0 - float(confidence))
        else:
            scores.append(float(confidence))

    anomaly_uncertainty = max(scores) if scores else 0.0

    pic = session.get(Picture, picture_id)
    if pic is not None:
        pic.anomaly_tag_uncertainty = anomaly_uncertainty
