"""Bring saved freckle layers to the drawing rule without nose rules of its own.

A freckle layer stores the drawing rule it was saved with (``layer_json``'s ``draw``), and a rule that is not
shaped like today's is refused when it is drawn. The rule changed in four places:

- ``by_skin`` (how far freckles fade on bright skin) moved from ``nose_fit`` to the top of the rule;
- ``nose_fit`` (the nose's own sizes and density) and ``underside`` (its share under the nose) are gone;
- ``nose_scatter.part_share`` became ``nose_scatter.parts``, the same nose parts as a list, spread evenly;
- ``measured.density`` gained ``regular_mm`` and new coefficients, so the nose tip is no longer left bare.

This rewrites every freckle layer whose rule has no ``by_skin`` to that shape, keeping its own ``by_skin``, and
gives it today's density. The layer's stored map file stays as it was built: only the rule changes. A row that is
not JSON, or whose rule is not a dict, is logged and left alone.

Rewriting rows, rather than clearing them to NULL, is an exception to the rule for migrations in CLAUDE.md,
approved for this case. The freckle layer has never been in a release, so no older build draws these rules.

Data-only.

Revision ID: 0172_update_saved_freckle_rules
Revises: 0171_add_tagger_adds_to_captions
Create Date: 2026-12-21
"""

import copy
import json
import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0172_update_saved_freckle_rules"
down_revision: Union[str, None] = "0171_add_tagger_adds_to_captions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

logger = logging.getLogger(__name__)

# The rule's measured density at this revision (layers.FRECKLE_RULE["measured"]["density"]), written out so the
# migration does not change when the code does.
DENSITY = {
    "vertex": 4,
    "radii_mm": [0.0, 15.0, 30.0, 45.0, 60.0, 75.0, 90.0],
    "sigma_mm": 9.0,
    "harmonics": 5,
    "hold_mm": 75.0,
    "regular_mm": 6.0,
    "coef": [
        0.9197, 0.1218, -0.8278, -0.0751, 0.2799, 0.7377, -0.1296, 0.7547, 0.0605, -0.1795, 0.8663, 0.1526,
        -0.6834, -0.487, 0.0652, 0.678, 0.0245, -0.0151, 0.0363, 0.2545, 0.5401, -0.1731, -0.1957, 0.1964,
        0.1371, 0.7011, 0.3808, 0.1404, -0.0329, 0.1947, 0.3297, -0.7299, -0.2693, -0.1977, -0.4792,
    ],
}  # fmt: skip
BY_SKIN = 1.0  # the rule's by_skin, for a layer whose nose_fit carried none


def updated_rule(draw):
    """The rule in today's shape, or None when it already has ``by_skin`` (nothing to do)."""
    if "by_skin" in draw:
        return None
    out = copy.deepcopy(draw)
    nose_fit = out.pop("nose_fit", None)
    by_skin = nose_fit.get("by_skin") if isinstance(nose_fit, dict) else None
    out["by_skin"] = float(by_skin) if isinstance(by_skin, (int, float)) else BY_SKIN
    out.pop("underside", None)
    scatter = out.get("nose_scatter")
    if isinstance(scatter, dict) and "part_share" in scatter:
        scatter["parts"] = list(scatter.pop("part_share"))
    measured = out.get("measured")
    if isinstance(measured, dict) and "density" in measured:
        measured["density"] = copy.deepcopy(DENSITY)
    return out


def upgrade() -> None:
    bind = op.get_bind()
    if "skin_detail_layer" not in set(sa.inspect(bind).get_table_names()):
        logger.info("Freckle rules: no skin_detail_layer table, nothing to update")
        return
    rows = bind.execute(
        sa.text("SELECT id, layer_json FROM skin_detail_layer WHERE kind = 'freckles'")
    ).fetchall()
    changed = 0
    for layer_id, text in rows:
        try:
            layer = json.loads(text)
        except (TypeError, ValueError) as exc:
            logger.warning(
                "Freckle rules: layer %s is not JSON (%s); left as it is, and it will not draw",
                layer_id,
                exc,
            )
            continue
        draw = layer.get("draw") if isinstance(layer, dict) else None
        if not isinstance(draw, dict):
            logger.warning(
                "Freckle rules: layer %s has no drawing rule; left as it is, and it will not draw",
                layer_id,
            )
            continue
        new = updated_rule(draw)
        if new is None:
            continue
        layer["draw"] = new
        bind.execute(
            sa.text("UPDATE skin_detail_layer SET layer_json = :j WHERE id = :i"),
            {"j": json.dumps(layer), "i": layer_id},
        )
        changed += 1
    logger.info(
        "Freckle rules: %d of %d freckle layers brought to today's rule",
        changed,
        len(rows),
    )


def downgrade() -> None:
    # The old nose rules are not restored. An earlier build refuses the updated rules, as it refuses any freckle
    # layer this build saves, and the freckle layer has never been in a release.
    logger.info("Freckle rules: downgrade leaves the updated rules as they are")
