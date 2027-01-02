"""Where a saved address goes when a workflow's graph changes.

A saved default, its name, a pin and the setup of a picture input are kept
beside the graph, at ``<label>/<input>``. The label names a node by the wiring
around it, so a LoRA loader taken out renames the sampler that nobody touched,
and a row left at the old label is read by nothing.
"""

from __future__ import annotations

from typing import Callable, Collection, Optional, TypeVar

from pixlstash.hub.workflow_cards import STRIP_LORAS_FOR_STACKS
from pixlstash.pixl_logging import get_logger
from pixlstash.services.comfyui_recipe_service import SWAPPED_CLASSES
from pixlstash.services.workflow_hash import WorkflowGraphError, structural_document
from pixlstash.services.workflow_identity import (
    CORE_ADDRESS_PREFIX,
    core_node_labels,
    node_addresses,
    topology_node_labels,
)
from pixlstash.services.workflow_inputs import picture_input_labels
from pixlstash.services.workflow_io import detect_workflow_io, picture_fields
from pixlstash.services.workflow_parameters import linked_size, size_inputs

logger = get_logger(__name__)

T = TypeVar("T")

# An address in one graph -> the same input's address in another, or `None`
# for a row that must go.
Follow = Callable[[str], Optional[str]]


def follow_addresses(
    was: Optional[dict], now: Optional[dict], *, pictures: bool = False
) -> Follow:
    """How an address read on the graph *was* reads on the graph *now*.

    A node is followed by its id, which an edit keeps. The answer is:

    * the address its node has in *now*, while *now* holds the node, of the
      same class or its ComfyUI-PixlStash twin, and a value in that input, or
      a wire a run cuts to set it (the size, :func:`_holds_value`);
    * the address as it is where *was* has no node for it, or where the node
      or its input is gone: going back to the graph that had it finds it again;
    * ``None`` where the input is gone and its address names another node
      that *was* had too: left there, the row would land on that one. A node
      that lost only the input keeps its address, and so the row.

    With *pictures* the addresses are those of picture inputs, which
    :func:`~pixlstash.services.workflow_inputs.picture_input_labels` labels.
    A graph that is missing or will not reduce moves nothing.
    """
    if was is None or now is None:
        return _stays
    try:
        named_was, named_now = _names(was, pictures), _names(now, pictures)
    except WorkflowGraphError as exc:
        logger.warning(
            "A workflow's graph will not reduce, so the defaults, pins and "
            "picture inputs saved for it stay at the addresses they have: %s",
            exc,
        )
        return _stays
    # Two picture inputs may share one address, which then speaks for both.
    nodes_at: dict[str, list[str]] = {}
    for node_id, names in named_was.items():
        for name in names:
            nodes_at.setdefault(name, []).append(node_id)
    same = {
        node_id for node_id in named_now if _class(was, node_id) == _class(now, node_id)
    }
    owners: dict[str, set[str]] = {}
    for node_id in same:
        for name in named_now[node_id]:
            owners.setdefault(name, set()).add(node_id)
    sized = size_inputs(now)

    def follow(address: str) -> Optional[str]:
        label, _, name = address.rpartition("/")
        if label not in nodes_at:
            return address
        for node_id in nodes_at[label]:
            if node_id not in same:
                continue
            if pictures:
                name = picture_fields(now[node_id]["class_type"])[0]
            elif not _holds_value(was, now, node_id, name, sized):
                continue
            names = named_now[node_id]
            if label in names:
                return f"{label}/{name}"
            core = label.startswith(CORE_ADDRESS_PREFIX)
            return f"{names[0 if core else -1]}/{name}"
        if owners.get(label, set()).difference(nodes_at[label]):
            logger.info(
                "[workflows] What was saved for %s is dropped: its input is "
                "gone from the graph, and that address names another node now.",
                address,
            )
            return None
        return address

    return follow


def followed(stored: dict[str, T], follow: Follow) -> dict[str, T]:
    """*stored*, by address, with each address followed.

    A row that moves wins over one already at that address, which named no
    node before the move.
    """
    stays, moves = {}, {}
    for address in sorted(stored):
        to = follow(address)
        if to == address:
            stays[address] = stored[address]
        elif to is not None:
            moves.setdefault(to, stored[address])
    return {**stays, **moves}


def values_held(
    graph: dict, skip: Collection[tuple[str, str]] = frozenset()
) -> dict[str, list]:
    """``{address: the values *graph* holds there}``, for its parameters.

    A wired input holds no value, except the size, which is the number its
    wire carries, as the recipe reads it. *skip* are ``(node id, input)`` to
    leave out.

    Raises:
        WorkflowGraphError: *graph* will not reduce, so nothing in it has an
            address.
    """
    held: dict[str, list] = {}
    addresses = _names(graph, False)
    sized = size_inputs(graph)
    for node_id, node in graph.items():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if not isinstance(inputs, dict):
            continue
        for name, value in inputs.items():
            if isinstance(value, list) and (str(node_id), name) in sized:
                value = linked_size(graph, value)
            if (
                isinstance(value, (bool, int, float, str))
                and (str(node_id), name) not in skip
            ):
                for label in addresses.get(str(node_id), []):
                    held.setdefault(f"{label}/{name}", []).append(value)
    return held


def follow_into_copy(was: dict, now: dict, *, pictures: bool = False) -> Follow:
    """How an address read on the graph *was* reads on its copy *now*.

    :func:`follow_addresses`, with two differences. A copy is a manual
    workflow, which is read by slot label, so a ``core:`` label becomes the
    slot label of its node. And a copy has no earlier graph to go back to, so
    an address that names nothing there goes. A LoRA's and a stage's row name
    no node and stay.

    Raises:
        WorkflowGraphError: *now* will not reduce.
    """
    follow = follow_addresses(was, now, pictures=pictures)
    slots: dict[str, str] = {}
    for names in _names(now, pictures).values():
        for label in names:
            slots.setdefault(label, names[-1])
    held = values_held(now)

    def into(address: str) -> Optional[str]:
        if "/" not in address:
            return address  # A LoRA's row or a stage's.
        label, _, name = (follow(address) or "").rpartition("/")
        if label not in slots:
            return None
        address = f"{slots[label]}/{name}"
        return address if pictures or address in held else None

    return into


def _stays(address: str) -> Optional[str]:
    return address


def _names(graph: dict, pictures: bool) -> dict[str, list[str]]:
    """Each node's address labels in *graph*, the core one first."""
    document = structural_document(graph)
    try:
        core = core_node_labels(document, strip_loras=STRIP_LORAS_FOR_STACKS)
    except WorkflowGraphError as exc:
        logger.info("This graph has no core, so no core: address names it: %s", exc)
        core = {}
    if not pictures:
        return node_addresses(topology_node_labels(document), core)
    loaders = detect_workflow_io(graph).picture_inputs
    labels = picture_input_labels(graph, loaders)
    return {
        node_id: [
            *([CORE_ADDRESS_PREFIX + core[node_id]] if node_id in core else []),
            labels[node_id],
        ]
        for node_id in loaders
        if node_id in labels
    }


def _class(graph: dict, node_id: str) -> Optional[str]:
    """The class of a node, a ComfyUI-PixlStash one read as the stock one."""
    class_type = (graph.get(node_id) or {}).get("class_type")
    return SWAPPED_CLASSES.get(class_type, class_type)


def _holds_value(
    was: dict, now: dict, node_id: str, name: str, sized: set[tuple[str, str]]
) -> bool:
    """Whether a value can be set for that input in *now*.

    Not where it is wired since: a run leaves the wire alone. Except the
    run's size (*sized*, ``size_inputs``) where the wire carries a number: that
    is offered as a parameter, and a run cuts the wire to set another.
    """
    before, value = (
        (graph[node_id].get("inputs") or {}).get(name) for graph in (was, now)
    )
    if not isinstance(value, list) or isinstance(before, list):
        return value is not None
    return (node_id, name) in sized and linked_size(now, value) is not None
