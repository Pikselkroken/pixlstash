"""Which workflows each operation's menu lists.

Some operations run a workflow the owner picks from a menu: Character sheet,
Object sheet, Image to Image, Inpaint, Outpaint and Face detailer. Each has a
page in the Workflows screen where the owner chooses what that menu lists. This
module only stores the choice, one hub ``workflow_operation_choice`` row per
operation:

- ``listed``: the owner's own workflows the menu lists, in menu order.
- ``off``: PixlStash's own workflows the owner switched off. They are listed
  by default, so only switching one off needs a row.
- ``default_id``: the workflow the menu starts on, or null for its first.

Which workflows fit an operation is the client's rule, the same one the
dialogs apply (``utils/workflowOperations.js``). Nothing here resolves an id:
an id that names nothing today is kept, as a favourite's key is, and the
client drops it from the menu.

Authorization: both routes are ``OWNER_ONLY``. They read and write the
owner's own hub rows, keyed by workflow ids no share token is ever scoped to.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Request
from pydantic import BaseModel, ConfigDict, Field

from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

OPERATIONS = (
    "character_sheet",
    "object_sheet",
    "img2img",
    "inpaint",
    "outpaint",
    "face_detailer",
)
Operation = Literal[
    "character_sheet", "object_sheet", "img2img", "inpaint", "outpaint", "face_detailer"
]

# A menu is what a person ticked by hand; the favourites cap bounds one write.
MAX_IDS = 500

# A workflow id is `auto:<digest>` or `manual:<hex>`; 512 bounds what one id
# may store, as a favourite's key is bounded.
WorkflowId = Annotated[str, Field(min_length=1, max_length=512)]


class OperationChoice(BaseModel):
    """One operation's menu, as the owner chose it."""

    model_config = ConfigDict(extra="forbid")

    listed: list[WorkflowId] = Field(
        default_factory=list,
        max_length=MAX_IDS,
        description="The owner's own workflows the menu lists, in menu order.",
    )
    off: list[WorkflowId] = Field(
        default_factory=list,
        max_length=MAX_IDS,
        description="PixlStash's own workflows the owner switched off.",
    )
    default_id: WorkflowId | None = Field(
        None,
        description="The workflow the menu starts on; null for its first.",
    )


class OperationChoices(BaseModel):
    """Every operation's menu. An operation with no row has the default."""

    operations: dict[str, OperationChoice]


def list_choices(hub) -> OperationChoices:
    """Read every operation's choice, the default for one with no row."""
    out = {operation: OperationChoice() for operation in OPERATIONS}
    rows = hub.fetchall(
        "SELECT operation, listed, off, default_id FROM workflow_operation_choice"
    )
    for row in rows:
        if row["operation"] not in out:
            logger.warning(
                "Skipping a stored choice for unknown operation %r.", row["operation"]
            )
            continue
        try:
            out[row["operation"]] = OperationChoice(
                listed=json.loads(row["listed"]),
                off=json.loads(row["off"]),
                default_id=row["default_id"],
            )
        except ValueError as exc:
            logger.error(
                "The stored workflow choice for %s could not be read, so its "
                "menu shows the default: %s",
                row["operation"],
                exc,
            )
    return OperationChoices(operations=out)


def set_choice(hub, operation: str, choice: OperationChoice) -> None:
    """Store one operation's choice, replacing what it had."""
    listed = list(dict.fromkeys(choice.listed))
    off = list(dict.fromkeys(choice.off))
    with hub.transaction() as conn:
        conn.execute(
            "INSERT INTO workflow_operation_choice "
            "(operation, listed, off, default_id, changed_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(operation) DO UPDATE SET listed = excluded.listed, "
            "off = excluded.off, default_id = excluded.default_id, "
            "changed_at = excluded.changed_at",
            (
                operation,
                json.dumps(listed),
                json.dumps(off),
                choice.default_id,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    logger.info(
        "Stored the %s menu: %d listed, %d switched off, default %s.",
        operation,
        len(listed),
        len(off),
        choice.default_id or "the first",
    )


def create_router(server) -> APIRouter:
    """Create the workflow operations router.

    Args:
        server: The Server instance, for ``hub`` and ``auth``.

    Returns:
        The configured router.
    """
    router = APIRouter()

    @router.get(
        "/workflow-operations",
        summary="Which workflows each operation lists",
        description=(
            "Every operation's menu as the owner chose it: their own workflows "
            "it lists in order, PixlStash's own workflows they switched off, "
            "and the one it starts on. An operation never chosen for has empty "
            "lists. Per hub, not per library."
        ),
        tags=["workflows"],
        response_model=OperationChoices,
    )
    def get_operations(request: Request):
        server.auth.ensure_secure_when_required(request)
        return list_choices(server.hub)

    @router.put(
        "/workflow-operations/{operation}",
        summary="Choose which workflows an operation lists",
        description=(
            "Replaces one operation's menu. Ids are stored as given, in order, "
            "repeats dropped; one that names no workflow today is kept. "
            "Returns every operation's menu after the call."
        ),
        tags=["workflows"],
        response_model=OperationChoices,
    )
    def put_operation(
        request: Request,
        operation: Operation,
        payload: OperationChoice = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        set_choice(server.hub, operation, payload)
        return list_choices(server.hub)

    return router
