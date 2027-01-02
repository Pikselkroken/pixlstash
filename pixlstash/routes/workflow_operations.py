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
dialogs apply (``utils/workflowOperations.js``). An id that names nothing today
is kept, as a favourite's key is, and the client drops it from the menu. A
retired id (its base model became known, say) is answered as the workflow that
took its place.

``POST /workflow-operations/{operation}/steps`` answers what a graph still lacks
before the operation can use it (``services/operation_guide.py``): the guide the
ComfyUI-PixlStash pack shows beside the graph. It stores nothing.

Authorization: every route is ``OWNER_ONLY``. They read and write the owner's
own hub rows, keyed by workflow ids no share token is ever scoped to. The steps
are also on the ComfyUI link key's list (``auth.COMFYUI_SCOPE_ROUTES``).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from pixlstash.hub.workflow_card_reads import workflow_id_successors
from pixlstash.hub.workflow_cards import _family_of_name
from pixlstash.pixl_logging import get_logger
from pixlstash.services.comfyui_link_service import reached_on_the_windows_port
from pixlstash.services.operation_guide import (
    WorkflowGraphError,
    guide_path,
    operation_guide,
)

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

# The steps walk the graph once per sampler and mask node, and ComfyUI asks on
# every edit. Real graphs hold tens of nodes, the largest a few hundred.
MAX_GUIDE_NODES = 2000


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


class OperationGraph(BaseModel):
    """The canvas, as ComfyUI would submit it."""

    model_config = ConfigDict(extra="forbid")

    graph: dict[str, Any] = Field(description="The API-format graph.")


class OperationStep(BaseModel):
    """One thing to do in ComfyUI, and whether the graph has it."""

    id: str
    title: str
    text: str
    done: bool = Field(
        description="Never true of the `save` step, which ComfyUI answers itself."
    )
    node_id: str | None = Field(None, description="The node the step is about.")
    hint: str = Field("", description="The few words for a mark on that node.")
    wire_from: str = Field("", description="The output to wire, where it is a wire.")
    wire_to: str = Field("", description="The input it goes to.")


class OperationSteps(BaseModel):
    """The guide for one operation, over one graph."""

    label: str
    title: str
    steps: list[OperationStep]
    guide_path: str | None = Field(
        None,
        description=(
            "The Guide's entry, as a path on the address this was asked at. "
            "Null where that address is the desktop app's own port, which "
            "changes and is not to be linked to."
        ),
    )


def list_choices(hub) -> OperationChoices:
    """Read every operation's choice, the default for one with no row."""
    out = {operation: OperationChoice() for operation in OPERATIONS}
    rows = hub.fetchall(
        "SELECT operation, listed, off, default_id FROM workflow_operation_choice"
    )
    successors = workflow_id_successors(hub)
    for row in rows:
        if row["operation"] not in out:
            logger.warning(
                "Skipping a stored choice for unknown operation %r.", row["operation"]
            )
            continue
        try:
            choice = OperationChoice(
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
            continue
        choice.listed = list(
            dict.fromkeys(successors.get(key, key) for key in choice.listed)
        )
        choice.default_id = successors.get(choice.default_id, choice.default_id)
        out[row["operation"]] = choice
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

    @router.post(
        "/workflow-operations/{operation}/steps",
        summary="What a graph still lacks for an operation",
        description=(
            "The steps that make a ComfyUI graph a workflow the operation can "
            "use, each marked done or not by the rule its page applies. For "
            "the guide ComfyUI shows beside a workflow opened with Clone & "
            "edit. Stores nothing."
        ),
        tags=["workflows"],
        response_model=OperationSteps,
        responses={
            413: {"description": "The graph has too many nodes to check."},
            422: {"description": "The body is not a ComfyUI API-format graph."},
        },
    )
    def operation_steps(
        request: Request,
        operation: Operation,
        payload: OperationGraph = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        if len(payload.graph) > MAX_GUIDE_NODES:
            raise HTTPException(
                status_code=413,
                detail=f"A graph past {MAX_GUIDE_NODES} nodes is not checked.",
            )
        shelf: list = []
        try:
            guide = operation_guide(
                operation,
                payload.graph,
                lambda name: _family_of_name(server.hub, name, shelf),
            )
        # ValueError: a model "name" of more digits than Python reads as an id.
        except (WorkflowGraphError, ValueError, RecursionError) as exc:
            logger.info(
                "A graph sent for the %s steps cannot be read: %s", operation, exc
            )
            raise HTTPException(
                status_code=422, detail="PixlStash cannot read that graph."
            ) from exc
        return OperationSteps(
            label=guide.label,
            title=guide.title,
            steps=[OperationStep(**vars(step)) for step in guide.steps],
            guide_path=(
                None
                if reached_on_the_windows_port(server, request)
                else guide_path(operation)
            ),
        )

    return router
