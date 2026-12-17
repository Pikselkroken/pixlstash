"""Run-form rows a shipped workflow file declares for itself.

A built-in graph may carry, beside ``pixlstash_output_nodes``,

    "pixlstash_parameters": [
        {"node": "<node id>", "input": "<input>", "name": "<row name>", "ask": true}
    ]

When PixlStash first files the built-in (``store_builtin_workflow``),
:func:`seed_declared_parameters` writes what the owner would otherwise set by
hand, through the hub's own writers:

* each declared input as an exposed parameter with its name and the graph's
  value (what ``PUT /workflows/{id}/defaults`` writes), and
* the pins: the parameters the Run form asks for when nobody has pinned
  (:data:`DEFAULT_PINS`) plus every declared input with ``ask`` (what
  ``PUT /workflows/{id}/pins`` writes). Pins replace the client's defaults
  whole, so leaving those out would drop steps, cfg and the size off the form.

A workflow that already has pins is the owner's choice and is left alone. The
key starts with ``pixlstash_``, so a submission strips it like the output-node
key (``comfyui_service._submit_comfyui_prompt``).
"""

from pixlstash.hub.workflow_card_reads import group_pins
from pixlstash.hub.workflow_group_writes import (
    replace_group_pins,
    replace_parameter_defaults,
)
from pixlstash.services.workflow_hash import structural_document
from pixlstash.services.workflow_identity import topology_node_labels

DECLARATION_KEY = "pixlstash_parameters"
# Must equal `DEFAULT_PINS` in frontend/src/utils/workflowPins.js; a guardrail
# test reads both.
DEFAULT_PINS = ("steps", "cfg", "cfg_scale", "guidance", "width", "height")


def seed_declared_parameters(hub, workflow_id: str, graph: dict) -> list[str]:
    """Expose, name and pin what *graph* declares; return the pins written.

    Returns ``[]`` and writes nothing when the graph declares nothing or the
    workflow already has pins.

    Raises:
        ValueError: A declaration names a node or input the graph does not
            have. A shipped file is ours to fix; the built-in's callers log it.
    """
    # Local: routes.workflows imports routes.comfyui, which calls this.
    from pixlstash.routes.workflows import OVERRIDE_ADDRESS_SEPARATOR, _stored_value

    declared = graph.get(DECLARATION_KEY) or []
    if not declared or group_pins(hub, workflow_id) is not None:
        return []
    nodes = {k: v for k, v in graph.items() if not k.startswith("pixlstash_")}
    labels = topology_node_labels(structural_document(nodes))
    rows, names, asked = [], {}, []
    for entry in declared:
        try:
            value = nodes[entry["node"]]["inputs"][entry["input"]]
            label = labels[entry["node"]]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"{DECLARATION_KEY} names no input: {entry!r}") from exc
        address = f"{label}{OVERRIDE_ADDRESS_SEPARATOR}{entry['input']}"
        rows.append((address, _stored_value(value)))
        names[address] = entry["name"]
        if entry.get("ask"):
            asked.append(address)
    replace_parameter_defaults(hub, workflow_id, rows, names)
    # The rows the client pins by default, read off the graph as the Run form
    # reads a manual workflow's: a literal value, not a link.
    kept = [
        f"{labels[node_id]}{OVERRIDE_ADDRESS_SEPARATOR}{name}"
        for node_id, node in nodes.items()
        for name, value in (node.get("inputs") or {}).items()
        if name in DEFAULT_PINS and not isinstance(value, list)
    ]
    pins = kept + [a for a in asked if a not in kept]
    # Nothing to pin leaves the client's defaults: `[]` would say somebody
    # unpinned everything.
    if pins:
        replace_group_pins(hub, workflow_id, pins)
    return pins
