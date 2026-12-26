"""Lay an API graph out as a ComfyUI **editor** document.

The other way round from ``comfyui_ui_graph``. ComfyUI's own page can open an
API graph, but Comfy Cloud opens a workflow from the files saved on the
account, and those are editor documents. So the document is made here.

**It is checked, not trusted**: what is built is converted back with
``convert_ui_graph_to_api``, and a graph that does not come back the same is
refused with the reason. A node this ComfyUI does not have is laid out from the
graph alone, so its values and wires are there to be seen and replaced; the
page shows it as missing.
"""

from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy

from pixlstash.services.comfyui_ui_graph import (
    _DYNAMIC_COMBO,
    _NO_DEFAULT,
    _UNSAVED_WIDGETS,
    _declared_default,
    _declared_inputs,
    _dynamic_option_inputs,
    _extra_widget_slots,
    _has_upload_button,
    _is_widget,
    control_by_name,
    convert_ui_graph_to_api,
    is_ui_graph,
)

_COLUMN_PX = 420
_GAP_PX = 60
_WIDTH_PX = 340
_ROW_PX = 26
_NOTES = frozenset({"Note", "MarkdownNote"})
# A graph from elsewhere may name any number: a class laid out from its wires
# gets no more outputs than this, and a chain no more columns.
_MAX_OUTPUTS = 128
_MAX_COLUMNS = 200
_NOT_RUN = (2, 4)


def _wire(value, graph: dict) -> tuple[str, int] | None:
    if (
        isinstance(value, list)
        and len(value) == 2
        and str(value[0]) in graph
        and isinstance(value[1], int)
        and not isinstance(value[1], bool)
    ):
        return str(value[0]), value[1]
    return None


def _plain(value):
    """A widget's value without the wrapper a prompt puts round a list."""
    if isinstance(value, dict) and set(value) == {"__value__"}:
        return value["__value__"]
    return value


def _widget_type(value) -> str:
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "INT"
    if isinstance(value, float):
        return "FLOAT"
    return "STRING"


def _with_missing_classes(graph: dict, object_info: dict) -> dict:
    """*object_info* and, for each class it lacks, what *graph* shows of it."""
    known = dict(object_info)
    slots: dict[str, int] = {}
    for node in graph.values():
        for value in node["inputs"].values():
            wire = _wire(value, graph)
            if wire:
                source = graph[wire[0]]["class_type"]
                slots[source] = max(
                    slots.get(source, 0), min(wire[1] + 1, _MAX_OUTPUTS)
                )
    for node in graph.values():
        name = node["class_type"]
        if name in object_info:
            continue
        spec = known.setdefault(
            name, {"input": {"optional": {}}, "output": ["*"] * slots.get(name, 0)}
        )
        declared = spec["input"]["optional"]
        for field, value in node["inputs"].items():
            if _wire(value, graph):
                declared.setdefault(field, ["*", {}])
            elif declared.get(field, ["*"])[0] == "*":
                # The control a seed's name gives it is not this class's to say.
                declared[field] = [
                    _widget_type(value),
                    {"control_after_generate": False, "default": _plain(value)},
                ]
    return known


def _slots(node: dict, graph: dict, object_info: dict) -> tuple[list, list]:
    """``(sockets, widgets_values)`` of one node, in the editor's order.

    A socket is ``(name, type, wire or None, is a widget)``.
    """
    spec = object_info[node["class_type"]]
    declared = list(_declared_inputs(spec))
    upload = _has_upload_button(declared)
    given = node["inputs"]
    sockets, values = [], []
    index = 0
    while index < len(declared):
        name, type_field, options, _required = declared[index]
        index += 1
        wire = _wire(given.get(name), graph)
        shown = type_field if isinstance(type_field, str) else "COMBO"
        if isinstance(type_field, str) and type_field in _UNSAVED_WIDGETS:
            continue
        if not _is_widget(type_field, options):
            sockets.append((name, shown, wire, False))
            continue
        if wire:
            sockets.append((name, shown, wire, True))
        if name in given and not wire:
            value = _plain(given[name])
        else:
            value = _declared_default(type_field, options)
            value = None if value is _NO_DEFAULT else value
        values.append(value)
        if _extra_widget_slots(options) or control_by_name(name, type_field, options):
            values.append("fixed")
        if type_field == _DYNAMIC_COMBO and not wire:
            declared[index:index] = _dynamic_option_inputs(name, options, value) or []
    if upload:
        values.append("image")
    # Sockets a class grows as they are wired, which it does not declare.
    names = {name for name, *_rest in declared}
    for name, value in given.items():
        wire = _wire(value, graph)
        if wire and name not in names:
            sockets.append((name, "*", wire, False))
    return sockets, values


def _depths(graph: dict) -> dict[str, int]:
    """How many nodes stand before each one: its column."""
    sources = {
        node_id: {
            wire[0]
            for value in node["inputs"].values()
            if (wire := _wire(value, graph))
        }
        for node_id, node in graph.items()
    }
    depths = dict.fromkeys(graph, 0)
    # As many passes as the longest chain; a circle stops at the last one.
    for _ in range(min(len(graph), _MAX_COLUMNS)):
        moved = False
        for node_id, before in sources.items():
            depth = 1 + max((depths[s] for s in before), default=-1)
            if depth > depths[node_id]:
                depths[node_id], moved = depth, True
        if not moved:
            break
    return depths


def _place(node: dict) -> list | None:
    """Where the editor document put *node*, if it says so."""
    pos = node.get("pos")
    if (
        isinstance(pos, list)
        and len(pos) >= 2
        and all(type(at) in (int, float) and abs(at) < 1e9 for at in pos[:2])
    ):
        return pos
    return None


def without_credentials(
    layout: dict, nodes: Iterable[dict], object_info: dict, is_secret
) -> dict | None:
    """*layout* with each credential in it emptied in place, or ``None``.

    An editor document names its widgets by position, so each of *nodes* (all
    of *layout*'s, its subgraphs' too) is read alone, as if it ran. One of a
    class this ComfyUI lacks cannot be: bypassed, its texts all go; running,
    its values are the graph's, and *layout* is refused if a name says it may
    hold one.
    """
    for node in nodes:
        values = node.get("widgets_values")
        if isinstance(values, dict):
            for name, value in values.items():
                if isinstance(value, str) and is_secret(str(name)):
                    values[name] = ""
            continue
        if not isinstance(values, list):
            continue
        if not any(isinstance(value, str) and value for value in values):
            continue
        if node.get("type") in _NOTES:
            continue
        inputs = [i for i in node.get("inputs") or [] if isinstance(i, dict)]
        held = None
        if node.get("type") in object_info:
            alone = node | {
                "id": 1,
                "mode": 0,
                "inputs": [i | {"link": None} for i in inputs],
            }
            read, _why = convert_ui_graph_to_api(
                {"nodes": [alone], "links": []}, object_info
            )
            if read:
                held = {
                    value
                    for name, value in read["1"]["inputs"].items()
                    if isinstance(value, str) and value and is_secret(name)
                }
        if held is not None:
            node["widgets_values"] = ["" if _in(v, held) else v for v in values]
        elif node.get("mode") in _NOT_RUN:
            node["widgets_values"] = ["" if isinstance(v, str) else v for v in values]
        else:
            properties = node.get("properties")
            shown = (
                properties.get("proxyWidgets") if isinstance(properties, dict) else []
            )
            names = [str(i.get("name")) for i in inputs]
            names += [str(entry) for entry in shown or []]
            if any(is_secret(name) for name in names):
                return None
    return layout


def _in(value, texts: set[str]) -> bool:
    return isinstance(value, str) and value in texts


def _difference(graph: dict, back: dict, ids: dict[str, object]) -> str | None:
    """What of *graph* is not in *back*, in one sentence, or ``None``."""

    def value_of(value):
        wire = _wire(value, graph)
        return [str(ids[wire[0]]), wire[1]] if wire else _plain(value)

    if len(back) != len(graph):
        return f"{len(graph)} nodes became {len(back)}"
    for node_id, node in graph.items():
        now = back.get(str(ids[node_id]))
        where = f"{node['class_type']} (node {node_id})"
        if now is None or now["class_type"] != node["class_type"]:
            return f"{where} is not in it"
        for name, value in node["inputs"].items():
            if name not in now["inputs"]:
                return f"the {name!r} of {where} is not in it"
            if _plain(now["inputs"][name]) != value_of(value):
                return f"the {name!r} of {where} is not the same in it"
    return None


def editor_graph(
    graph: dict, object_info: dict, layout: dict | None = None
) -> tuple[dict | None, str | None]:
    """*graph* as an editor document: ``(document, None)`` or ``(None, why)``.

    Args:
        graph: An API graph.
        object_info: ComfyUI's ``GET /object_info`` map.
        layout: The editor document the workflow was last saved with. Used as
            it is while it still says what *graph* says; otherwise only its
            places, groups and notes are kept.
    """
    graph = {
        str(node_id): {
            "class_type": node["class_type"],
            "inputs": node.get("inputs") or {},
            "title": (node.get("_meta") or {}).get("title"),
        }
        for node_id, node in graph.items()
        if isinstance(node, dict) and isinstance(node.get("class_type"), str)
    }
    known = _with_missing_classes(graph, object_info)
    layout = layout if is_ui_graph(layout) else None
    if layout is not None:
        back, _problems = convert_ui_graph_to_api(layout, known)
        if back and _difference(graph, back, {i: i for i in graph}) is None:
            return deepcopy(layout), None

    placed = {
        str(node.get("id")): node
        for node in (layout or {}).get("nodes") or []
        if isinstance(node, dict)
    }
    # The editor numbers its nodes; a graph may name them ("12:3", "canvas").
    free = 1 + max(
        (int(i) for i in [*graph, *placed] if i.isascii() and i.isdigit()), default=0
    )
    ids: dict[str, object] = {}
    for node_id in graph:
        if node_id.isascii() and node_id.isdigit() and str(int(node_id)) == node_id:
            ids[node_id] = int(node_id)
        else:
            ids[node_id] = free
            free += 1

    nodes: dict[str, dict] = {}
    links: list[list] = []
    depths, heights = _depths(graph), {}
    # Beside what kept its place, not on top of it.
    left = max(
        (
            pos[0] + _COLUMN_PX
            for i, node in placed.items()
            if i in graph and (pos := _place(node))
        ),
        default=0,
    )
    for order, node_id in enumerate(sorted(graph, key=depths.get)):
        node = graph[node_id]
        spec = known[node["class_type"]]
        sockets, values = _slots(node, graph, known)
        types = spec.get("output") or []
        names = spec.get("output_name") or types
        rows = max(len(sockets), len(types)) + len(values)
        size = [_WIDTH_PX, 40 + rows * _ROW_PX]
        old = placed.get(node_id)
        if old and old.get("type") == node["class_type"] and _place(old):
            pos, size = _place(old), old.get("size") or size
        else:
            top = heights.get(depths[node_id], 0)
            pos = [left + depths[node_id] * _COLUMN_PX, top]
            heights[depths[node_id]] = top + size[1] + _GAP_PX
        nodes[node_id] = {
            "id": ids[node_id],
            "type": node["class_type"],
            "pos": pos,
            "size": size,
            "flags": {},
            "order": order,
            "mode": 0,
            "inputs": [
                {"name": name, "type": kind, "link": None}
                | ({"widget": {"name": name}} if widget else {})
                for name, kind, _wired, widget in sockets
            ],
            "outputs": [
                {
                    "name": str(names[i] if i < len(names) else kind),
                    "type": kind if isinstance(kind, str) else "COMBO",
                    "links": [],
                }
                for i, kind in enumerate(types)
            ],
            "properties": {"Node name for S&R": node["class_type"]},
            "widgets_values": values,
        } | ({"title": node["title"]} if isinstance(node["title"], str) else {})
        for slot, (_name, kind, wire, _widget) in enumerate(sockets):
            if wire:
                links.append([len(links) + 1, *wire, node_id, slot, kind])
    for link in links:
        number, source, out, target, slot, _kind = link
        outputs = nodes[source]["outputs"]
        if not 0 <= out < len(outputs):
            return None, (
                f"{graph[source]['class_type']} (node {source}) has no output "
                f"{out} on this ComfyUI"
            )
        outputs[out]["links"].append(number)
        nodes[target]["inputs"][slot]["link"] = number
        link[1], link[3] = ids[source], ids[target]

    notes = [deepcopy(n) for n in placed.values() if n.get("type") in _NOTES]
    everything = [*nodes.values(), *notes]
    document = {
        "last_node_id": max(
            (n["id"] for n in everything if isinstance(n["id"], int)), default=0
        ),
        "last_link_id": len(links),
        "nodes": everything,
        "links": links,
        "groups": deepcopy((layout or {}).get("groups") or []),
        "config": {},
        "extra": {},
        "version": 0.4,
    }
    back, problems = convert_ui_graph_to_api(document, known)
    if back is None:
        return None, "; ".join(problems)
    wrong = _difference(graph, back, ids)
    return (None, wrong) if wrong else (document, None)
