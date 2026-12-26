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

import json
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
# What of an editor document leaves: every key not named here stays behind.
# Names, which may hold a text, and the rest, which may not.
_DOCUMENT_KEYS = (
    ["id", "name"],
    ["revision", "version", "last_node_id", "last_link_id"],
)
_STATE_KEYS = (
    [],
    ["lastGroupId", "lastNodeId", "lastLinkId", "lastRerouteId"],
)
_NODE_KEYS = (
    ["id", "type", "title", "color", "bgcolor"],
    ["pos", "size", "order", "mode", "shape"],
)
_FLAG_KEYS = ([], ["collapsed", "pinned"])
_SLOT_KEYS = (
    ["id", "name", "type", "label", "localized_name"],
    ["link", "links", "linkIds", "slot_index", "shape", "pos", "dir"],
)
_GROUP_KEYS = (["title", "color"], ["id", "bounding", "font_size"])
_LINK_KEYS = (
    ["type"],
    [
        *("id", "origin_id", "origin_slot", "target_id", "target_slot"),
        *("parentId", "pos", "linkIds"),
    ],
)
_PROPERTY_KEYS = (["Node name for S&R", "cnr_id", "aux_id", "ver"], [])
_BOUNDARY_KEYS = ([], ["id", "bounding", "pinned"])
_CONTROLS = frozenset({"fixed", "increment", "decrement", "randomize", "image"})
# The node's id in the workflow, on one the editor had to number anew.
_OWN_ID = "pixlstash_id"
_MAX_TRIES = 200
_PROBE = "\x00pixlstash"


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
            "properties": {"Node name for S&R": node["class_type"]}
            | ({} if str(ids[node_id]) == node_id else {_OWN_ID: node_id}),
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


# ── What may leave for Comfy Cloud, and what comes back ──────────────────────


def _dicts(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _subgraphs(document: dict) -> list[dict]:
    definitions = document.get("definitions")
    return _dicts(
        definitions.get("subgraphs") if isinstance(definitions, dict) else None
    )


def _all_nodes(document: dict):
    """``(subgraph id or "", node)`` for every node of *document*."""
    for holder in [document, *_subgraphs(document)]:
        where = "" if holder is document else str(holder.get("id"))
        for node in _dicts(holder.get("nodes")):
            yield where, node


def _has_text(value) -> bool:
    if isinstance(value, dict):
        return bool(value)
    if isinstance(value, list):
        return any(map(_has_text, value))
    return isinstance(value, str)


def _picked(value, keys: tuple[list, list]) -> dict:
    """The entries of *value* that may leave: see :data:`_DOCUMENT_KEYS`."""
    if not isinstance(value, dict):
        return {}
    names, rest = keys
    return {
        k: v
        for k, v in value.items()
        if (k in names and not isinstance(v, (dict, list)))
        or (k in rest and not _has_text(v))
    }


def _same(value) -> str:
    return json.dumps(value, sort_keys=True)


def _vouched(nodes: list, is_secret) -> tuple[set[str], set[str]]:
    """``(may leave, must not)``: every value of *nodes*' inputs, by whether an
    input or a key named as a credential holds it."""
    fine, held = set(), set()

    def walk(value, secret: bool) -> bool:
        """Whether no credential is in *value*."""
        clean = not secret
        if isinstance(value, dict):
            for key, inner in value.items():
                clean &= walk(inner, secret or bool(is_secret(str(key))))
        elif isinstance(value, list):
            for inner in value:
                clean &= walk(inner, secret)
        clean = clean or not value
        (fine if clean else held).add(_same(value))
        return clean

    for node in nodes:
        for name, value in (node.get("inputs") or {}).items():
            walk(value, bool(is_secret(str(name))))
    return fine - held, held


def _is(kind, what: str) -> bool:
    """Whether *kind* is a Set or Get node, of whichever pack."""
    return str(kind).lower().endswith(what)


def _feeding_secrets(layout: dict, is_secret) -> set[tuple[str, str]]:
    """``(subgraph id or "", node id)`` of each node a credential may be typed in.

    That is every node upstream of an input named as one, through reroutes and
    in and out of subgraphs. A subgraph counts as a whole.
    """
    holders = {"": layout} | {str(d.get("id")): d for d in _subgraphs(layout)}
    origins, inner, instances = {}, {}, {}
    for where, holder in holders.items():
        boundary = holder.get("inputNode")
        boundary = str(boundary.get("id")) if isinstance(boundary, dict) else "-10"
        for link in (
            holder.get("links") if isinstance(holder.get("links"), list) else []
        ):
            if isinstance(link, dict):
                origins[where, str(link.get("id"))] = str(link.get("origin_id"))
            elif isinstance(link, list) and len(link) > 1:
                origins[where, str(link[0])] = str(link[1])
        for node in _dicts(holder.get("nodes")):
            inner.setdefault(where, []).append(node)
            instances.setdefault(str(node.get("type")), []).append((where, node))
            for entry in _dicts(node.get("outputs")):
                for link in (
                    entry["links"] if isinstance(entry.get("links"), list) else []
                ):
                    origins[where, str(link)] = str(node.get("id"))
        for entry in _dicts(holder.get("inputs")):
            ids = entry.get("linkIds")
            for link in ids if isinstance(ids, list) else []:
                origins[where, str(link)] = boundary
        inner.setdefault(where, [])
        holders[where] = boundary

    def links_into(where: str, node: dict, named=lambda _name: True) -> list:
        return [
            (where, str(entry.get("link")))
            for entry in _dicts(node.get("inputs"))
            if entry.get("link") is not None and named(str(entry.get("name")))
        ]

    by_id = {(w, str(n.get("id"))): n for w, nodes in inner.items() for n in nodes}
    left = [
        link
        for where, nodes in inner.items()
        for node in nodes
        for link in links_into(where, node, is_secret)
    ]
    found, entered = set(), set()
    while left:
        where, link = left.pop()
        origin = origins.get((where, link))
        if where and origin == holders[where]:
            if where not in entered:
                entered.add(where)
                for outer, node in instances.get(where, []):
                    left += links_into(outer, node)
            continue
        reached = [(where, origin)]
        while reached:
            key = reached.pop()
            node = by_id.get(key)
            if node is None or key in found:
                continue
            found.add(key)
            left += links_into(key[0], node)
            kind = str(node.get("type"))
            if _is(kind, "getnode"):
                # Joined by a name, not a wire: whichever it is, it is one of these.
                reached += [
                    k for k, n in by_id.items() if _is(n.get("type"), "setnode")
                ]
            if kind and kind in inner:
                reached += [(kind, str(n.get("id"))) for n in inner[kind]]
    return found


def _left_out(was, now, path: list, out: list) -> None:
    """Note in *out* what *was* holds and *now* does not, as ``[path, value]``."""
    if isinstance(was, dict) and isinstance(now, dict):
        for key, value in was.items():
            if key in now:
                _left_out(value, now[key], [*path, key], out)
            else:
                out.append([[*path, key], value])
    elif isinstance(was, list) and isinstance(now, list) and len(was) == len(now):
        names = [v.get("name") if isinstance(v, dict) else None for v in was]
        for i, value in enumerate(was):
            # By a name of its own: slots move when others come and go.
            step = names[i]
            step = step if isinstance(step, str) and names.count(step) == 1 else i
            _left_out(value, now[i], [*path, step], out)
    elif was != now:
        out.append([path, was])


def _read_alone(node: dict, object_info: dict) -> list[dict]:
    """The API node of *node* with no wires, in a list that is empty where
    ComfyUI's description of its class does not read it."""
    if not isinstance(object_info.get(node.get("type")), dict):
        return []
    alone = _picked(node, _NODE_KEYS) | {"id": 1, "mode": 0}
    alone["inputs"] = [entry | {"link": None} for entry in _dicts(node.get("inputs"))]
    alone["widgets_values"] = deepcopy(node.get("widgets_values"))
    read, _why = convert_ui_graph_to_api({"nodes": [alone], "links": []}, object_info)
    return list((read or {}).values())


def _ends(document: dict, where: str, node: dict, object_info: dict) -> list:
    """The inputs what is typed in *node* reaches, by class and name.

    Through every node ComfyUI does not describe, and in and out of subgraphs,
    each taken as a whole. The two editor nodes with values of their own, a
    primitive and a subgraph, are told from another by this alone.
    """
    holders = {"": document} | {str(d.get("id")): d for d in _subgraphs(document)}
    everywhere = list(_all_nodes(document))
    found, seen, left = set(), set(), [(where, node)]
    while left:
        at, node = left.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        kind = str(node.get("type"))
        properties = node.get("properties")
        if isinstance(properties, dict) and properties.get("proxyWidgets"):
            found.add(("", _same(properties["proxyWidgets"])))
        links = {
            (at, str(link))
            for entry in _dicts(node.get("outputs"))
            for link in (entry["links"] if isinstance(entry.get("links"), list) else [])
        }
        if _is(kind, "setnode"):
            left += [(w, n) for w, n in everywhere if _is(n.get("type"), "getnode")]
        if kind and kind in holders:
            for entry in _dicts(holders[kind].get("inputs")):
                found.add((kind, str(entry.get("name"))))
            # What no node inside gives comes from the subgraph's own inputs.
            inside = _dicts(holders[kind].get("nodes"))
            given = {
                str(link)
                for n in inside
                for entry in _dicts(n.get("outputs"))
                for link in (
                    entry["links"] if isinstance(entry.get("links"), list) else []
                )
            }
            links |= {
                (kind, str(entry.get("link")))
                for n in inside
                for entry in _dicts(n.get("inputs"))
                if entry.get("link") is not None and str(entry["link"]) not in given
            }
        reached = set()
        for w, n in everywhere:
            for entry in _dicts(n.get("inputs")):
                if (w, str(entry.get("link"))) in links:
                    found.add((str(n.get("type")), str(entry.get("name"))))
                    reached.add((w, str(entry.get("link"))))
                    if not isinstance(object_info.get(n.get("type")), dict):
                        left.append((w, n))
        # What no node takes leaves the subgraph.
        for outside in {w for w, _link in links - reached if w}:
            left += [(w, n) for w, n in everywhere if str(n.get("type")) == outside]
    return sorted([list(end) for end in found])


def _widget_at(
    document: dict, where: str, node: dict, position: int, object_info: dict
) -> list:
    """What tells the widget at *position* of *node* from another one: its name,
    or for a class that cannot be read, those before it and where they all go."""
    values = node.get("widgets_values")
    if not isinstance(values, list) or position >= len(values):
        return []
    probe = [*values[:position], _PROBE, *values[position + 1 :]]
    for read in _read_alone(node | {"widgets_values": probe}, object_info):
        for name, value in read["inputs"].items():
            if value == _PROBE:
                return ["name", name]
    names = [
        str(entry["widget"].get("name"))
        if isinstance(entry.get("widget"), dict)
        else ""
        for side in ("inputs", "outputs")
        for entry in _dicts(node.get(side))
    ]
    ends = _ends(document, where, node, object_info)
    return ["position", len(values), values[:position], names, ends]


def _is_widget_of(path: list) -> bool:
    return path[0] == "widgets_values" and len(path) == 2


def _shareable(
    layout: dict, graph: dict | None, object_info: dict, is_secret
) -> tuple[dict, dict]:
    """``(document, removed)``: *layout* with only what may leave this computer.

    An editor document names its widgets by position, so a value with text in it
    goes along only where something says it is no credential: the graph holds it
    (whose own are blanked), or its node could be read and names it. Everything
    else is emptied, and *removed* is what :func:`put_back` needs to undo that.
    """
    layout = deepcopy(layout)
    draft = graph is None
    if draft:
        graph, _why = convert_ui_graph_to_api(layout, object_info)
    in_graph, in_secrets = _vouched(list((graph or {}).values()), is_secret)
    feeding = _feeding_secrets(layout, is_secret)
    if draft:
        # No one blanked this one: what is typed in those nodes vouches for nothing.
        typed = [
            {"inputs": {"": node.get("widgets_values")}}
            for where, node in _all_nodes(layout)
            if (where, str(node.get("id"))) in feeding
        ]
        in_graph -= _vouched(typed, lambda _name: True)[1]
    left, odd, ids, places = [], [], [], []

    def cleaned(node: dict, where: str) -> dict:
        kind = node["type"]
        slots = {
            side: [
                _picked(entry, _SLOT_KEYS)
                | (
                    {"widget": _picked(entry["widget"], (["name"], []))}
                    if isinstance(entry.get("widget"), dict)
                    else {}
                )
                for entry in _dicts(node.get(side))
            ]
            for side in ("inputs", "outputs")
        }
        fine, own_names = in_graph, set()
        info = object_info.get(kind)
        if (where, str(node.get("id"))) in feeding:
            fine = in_graph - in_secrets
        elif isinstance(info, dict):
            read = _read_alone(node, object_info)
            own, held = _vouched(read, is_secret)
            fine = (in_graph | own) - held
            wanted = info.get("input")
            wanted = wanted if isinstance(wanted, dict) else {}
            own_names = own_names.union(
                *(v for v in wanted.values() if isinstance(v, dict))
            )

        def may_leave(value) -> bool:
            return (
                not _has_text(value)
                or kind in _NOTES
                or value in ("", *_CONTROLS)
                or _same(value) in fine
            )

        def emptied(value):
            return value if may_leave(value) else type(value)()

        values = node.get("widgets_values")
        if isinstance(values, list):
            values = [emptied(v) for v in values]
        elif isinstance(values, dict):
            values = {
                k: v
                if isinstance(v, str) and k in own_names and not is_secret(k)
                else emptied(v)
                for k, v in values.items()
                if k in own_names
            }
        elif _has_text(values):
            values = None
        properties = node.get("properties")
        sent = _picked(properties, _PROPERTY_KEYS)
        proxies = properties.get("proxyWidgets") if isinstance(properties, dict) else 0
        if isinstance(proxies, list) and all(
            isinstance(p, list) and len(p) == 2 and all(isinstance(t, str) for t in p)
            for p in proxies
        ):
            sent["proxyWidgets"] = proxies
        kept = (
            _picked(node, _NODE_KEYS)
            | slots
            | {"flags": _picked(node.get("flags"), _FLAG_KEYS), "properties": sent}
            | ({"widgets_values": values} if "widgets_values" in node else {})
        )
        out: list = []
        _left_out(node, kept, [], out)
        # Told apart once the whole document is there.
        left.extend(
            [where, node.get("id"), kind, path, value, None] for path, value in out
        )
        typed = [
            entry for entry in left[-len(out) :] if out and _is_widget_of(entry[3])
        ]
        if typed:
            read = _read_alone(node, object_info)
            named = set(read[0]["inputs"]) if read else set()
            places.extend((entry, kept, named) for entry in typed)
        ids.append([where, str(node.get("id"))])
        return kept

    def held_by(holder: dict, where: str) -> dict:
        def several(key: str, keys) -> dict:
            return (
                {key: [_picked(v, keys) for v in _dicts(holder[key])]}
                if key in holder
                else {}
            )

        sent = _picked(holder, _DOCUMENT_KEYS)
        if "state" in holder:
            sent["state"] = _picked(holder["state"], _STATE_KEYS)
        sent |= several("groups", _GROUP_KEYS)
        sent |= several("reroutes", _LINK_KEYS)
        sent |= several("floatingLinks", _LINK_KEYS)
        links = holder.get("links")
        sent["links"] = [
            _picked(link, _LINK_KEYS)
            if isinstance(link, dict)
            else [v for i, v in enumerate(link) if i == 5 or not _has_text(v)]
            for link in (links if isinstance(links, list) else [])
            if isinstance(link, (dict, list))
        ]
        if where:
            sent |= several("inputs", _SLOT_KEYS) | several("outputs", _SLOT_KEYS)
            sent |= several("widgets", (["id", "name"], []))
            for key in ("inputNode", "outputNode"):
                if key in holder:
                    sent[key] = _picked(holder[key], _BOUNDARY_KEYS)
        else:
            sent |= {"config": {}, "extra": {}}
        out: list = []
        others = holder.get("definitions")
        if isinstance(others, dict) and not where:
            others = {k: v for k, v in others.items() if k != "subgraphs"}
        _left_out(
            {k: v for k, v in holder.items() if k not in ("nodes", "definitions")}
            | ({"definitions": others} if others else {}),
            sent | ({"definitions": {}} if isinstance(others, dict) else {}),
            [],
            out,
        )
        left.extend([where, None, None, *entry, None] for entry in out)
        nodes = holder.get("nodes")
        for node in nodes if isinstance(nodes, list) else []:
            if not (isinstance(node, dict) and isinstance(node.get("type"), str)):
                odd.append([where, node])
        return sent | {
            "nodes": [
                cleaned(node, where)
                for node in _dicts(nodes)
                if isinstance(node.get("type"), str)
            ]
        }

    document = held_by(layout, "")
    if subgraphs := _subgraphs(layout):
        document["definitions"] = {
            "subgraphs": [held_by(d, str(d.get("id"))) for d in subgraphs]
        }
    for entry, node, named in places:
        step = entry[3][1]
        if isinstance(step, int):
            entry[5] = _widget_at(document, entry[0], node, step, object_info)
        elif step in named:
            entry[5] = ["name", step]
    return document, {
        "left": left,
        "odd": odd,
        "ids": ids,
        "subgraphs": {str(d.get("id")): d.get("name") for d in subgraphs},
    }


def _other_values(graph: dict, back: dict | None) -> list[tuple] | None:
    """``(node id, input, value)`` where *back* holds another value than
    *graph*, or ``None`` where they differ in more than values."""
    if not back or set(back) != set(graph):
        return None
    found = []
    for node_id, node in graph.items():
        now = back[node_id]
        if now["class_type"] != node["class_type"]:
            return None
        for name, value in (node.get("inputs") or {}).items():
            if name not in now["inputs"]:
                return None
            is_now = now["inputs"][name]
            if _plain(is_now) == _plain(value):
                continue
            if _wire(value, graph) or _wire(is_now, graph):
                return None
            found.append((node_id, name, value))
    return found


def _with_values(layout: dict, graph: dict, object_info: dict) -> dict | None:
    """*layout* with *graph*'s values in its widgets, or ``None``.

    A widget has no name in the document, so the one to write is the one that
    holds what is read now and, once written, makes one difference less.
    """
    layout = deepcopy(layout)
    subgraphs = {str(d.get("id")): d for d in _subgraphs(layout)}
    primitives = [n for _w, n in _all_nodes(layout) if n.get("type") == "PrimitiveNode"]
    back, _why = convert_ui_graph_to_api(layout, object_info)
    left = _other_values(graph, back)
    tries = 0
    while left:
        node_id, name, want = left[0]
        holder, path = layout, []
        for part in node_id.split(":"):
            here = [n for n in _dicts(holder.get("nodes")) if str(n.get("id")) == part]
            if not here:
                break
            path.append(here[0])
            holder = subgraphs.get(str(here[0].get("type")), {})
        is_now = _plain(back[node_id]["inputs"][name])
        better = None
        for node in [*reversed(path), *primitives]:
            values = node.get("widgets_values")
            spots = (
                range(len(values))
                if isinstance(values, list)
                else [name]
                if isinstance(values, dict) and name in values
                else []
            )
            for spot in spots:
                was = values[spot]
                if was != is_now or tries >= _MAX_TRIES:
                    continue
                tries += 1
                values[spot] = _plain(want)
                now, _why = convert_ui_graph_to_api(layout, object_info)
                better = _other_values(graph, now)
                if better is not None and len(better) < len(left):
                    back = now
                    break
                values[spot], better = was, None
            if better is not None:
                break
        if better is None:
            return None
        left = better
    return layout if left is not None else None


def cloud_document(
    graph: dict | None, object_info: dict, layout: dict | None, is_secret
) -> tuple[dict | None, str | None, dict]:
    """The document to save on Comfy Cloud: ``(document, why not, removed)``.

    Args:
        graph: The workflow's API graph, its credentials blanked; ``None`` for
            a draft, which only has *layout*.
        object_info: Comfy Cloud's ``GET /object_info`` map.
        layout: The editor document kept here, sent as :func:`_shareable`
            leaves it with *graph*'s values in it. Where that no longer says
            what *graph* says, the graph is laid out anew in its places.
        is_secret: Whether a widget of this name holds a credential.
    """
    layout = layout if is_ui_graph(layout) else None
    if layout is None and graph is None:
        return None, "it holds no workflow", {}
    if graph is None:
        document, removed = _shareable(layout, None, object_info, is_secret)
        return document, None, removed
    shared = None
    if layout is not None:
        known = _with_missing_classes(
            {k: v | {"inputs": v.get("inputs") or {}} for k, v in graph.items()},
            object_info,
        )
        valued = _with_values(layout, graph, known)
        shared, removed = _shareable(valued or layout, graph, object_info, is_secret)
        back, _why = convert_ui_graph_to_api(shared, known)
        if valued is not None and _other_values(graph, back) == []:
            return shared, None, removed
    document, why = editor_graph(graph, object_info, shared)
    if document is None:
        return None, why, {}
    numbered = any(_OWN_ID in n["properties"] for n in document["nodes"] if "mode" in n)
    # The layout kept here holds more than this document does.
    return document, None, {"rebuilt": layout is not None or numbered}


class TextUnplaced(ValueError):
    """A text kept here belongs to one of several nodes, and which is not told."""


_NOTHING = (None, "", [], {})


def _holder_of(node: dict, path: list):
    """What the last step of *path* is taken in, or ``None``."""
    holder = node
    for step in path[:-1]:
        if isinstance(holder, dict) and isinstance(step, str):
            holder = holder.setdefault(step, {})
        else:
            holder = _at(holder, step)
    return holder


def put_back(document: dict, removed: dict, object_info: dict) -> dict:
    """*document*, back from Comfy Cloud, with what was *removed* in it again.

    Only where it is still empty, and still the same widget: what was put there
    meanwhile stands, and a credential never ends up in another field. A node
    that is gone while one new node of its type has room for its text was moved,
    and takes it; one that is just gone was deleted, and its text with it.

    Raises:
        TextUnplaced: It is not told where a text belongs now.
    """
    document = deepcopy(document)
    holders = {"": document} | {str(d.get("id")): d for d in _subgraphs(document)}
    nodes = {(w, str(n.get("id"))): n for w, n in _all_nodes(document)}

    # A subgraph the editor gave another id is told by its name.
    before = removed.get("subgraphs") or {}
    gone_names = [name for key, name in before.items() if key not in holders]
    now_at = {}
    for key, name in before.items():
        new = [
            k
            for k, d in holders.items()
            if k and k not in before and d.get("name") == name
        ]
        if key not in holders and len(new) == 1 and gone_names.count(name) == 1:
            now_at[key] = new[0]

    sent = {(now_at.get(w, w), node_id) for w, node_id in removed.get("ids") or []}
    fresh: dict[str, list] = {}
    for key, node in nodes.items():
        if key not in sent:
            fresh.setdefault(str(node.get("type")), []).append((key[0], node))
    left: dict[tuple, list] = {}
    for where, node_id, kind, *entry in removed.get("left") or []:
        key = now_at.get(where, where), node_id, now_at.get(kind, kind)
        left.setdefault(key, []).append(entry)

    def fill(where: str, target: dict, entries: list) -> None:
        """Put each of *entries* where *target* has nothing."""
        wanted = []
        # All of them before the first is in: they were told apart while empty.
        for entry in entries:
            path = entry[0]
            there = _still_there(document, where, target, entry, object_info)
            if there is False or (there and not _is_empty_at(target, path)):
                continue
            if there is None:
                if _is_empty_at(target, path) or not _exists_at(target, path):
                    raise _unplaced(target.get("type"), document)
                continue
            wanted.append((path, entry[1]))
        for path, value in wanted:
            holder = _holder_of(target, path)
            if isinstance(holder, dict) and isinstance(path[-1], str):
                holder[path[-1]] = value
            elif isinstance(holder, list) and isinstance(path[-1], int):
                if path[-1] < len(holder):
                    holder[path[-1]] = value

    moved: dict[str, list] = {}
    for (where, node_id, kind), entries in left.items():
        if node_id is None:
            target = holders.get(where)
        else:
            target = nodes.get((where, str(node_id)))
            if target is not None and target.get("type") != kind:
                target = None
        if target is not None:
            fill(where, target, entries)
        elif node_id is not None:
            moved.setdefault(kind, []).append(entries)
    for kind, gone in moved.items():
        texts = [
            [e for e in entries if e[0][0] == "widgets_values"] for entries in gone
        ]
        with_text = [i for i, held in enumerate(texts) if held]
        if not with_text:
            if len(gone) == 1 and len(fresh.get(kind, [])) == 1:
                fill(*fresh[kind][0], gone[0])
            continue
        room = [
            (where, node)
            for where, node in fresh.get(kind, [])
            if any(
                _still_there(document, where, node, entry, object_info) is not False
                for i in with_text
                for entry in texts[i]
                if _is_empty_at(node, entry[0])
            )
        ]
        if len(room) == 1 and len(with_text) == 1:
            fill(*room[0], gone[with_text[0]])
        elif room:
            raise _unplaced(kind, document)
    for where, node in removed.get("odd") or []:
        holder = holders.get(now_at.get(where, where)) or {}
        if isinstance(holder.get("nodes"), list):
            holder["nodes"].append(node)
    return document


def _unplaced(kind, document: dict) -> TextUnplaced:
    # A subgraph's class is an id nobody sees.
    names = {str(d.get("id")): d.get("name") for d in _subgraphs(document)}
    return TextUnplaced(
        f"PixlStash kept text of a {names.get(str(kind), kind) or 'subgraph'} node here, and cannot tell where it "
        "belongs now. Put the node back as it was, delete it, or type any text in "
        "its empty fields there. Do not type a key there"
    )


def _exists_at(node: dict, path: list) -> bool:
    holder = _holder_of(node, path)
    if isinstance(holder, list) and isinstance(path[-1], int):
        return path[-1] < len(holder)
    return isinstance(holder, dict) and path[-1] in holder


def _is_empty_at(node: dict, path: list) -> bool:
    holder = _holder_of(node, path)
    if isinstance(holder, list) and isinstance(path[-1], int):
        return path[-1] < len(holder) and holder[path[-1]] in _NOTHING
    return _at(holder, path[-1]) in _NOTHING


def _still_there(
    document: dict, where: str, node: dict, entry: list, object_info: dict
) -> bool | None:
    """Whether the widget *entry* was taken from is still the one at its place;
    ``False`` where *node* no longer has it, ``None`` where that is not told."""
    path, _value, *rest = entry
    place = rest[0] if rest else None
    if not _is_widget_of(path):
        return True
    values = node.get("widgets_values")
    if isinstance(path[1], str):
        same = isinstance(values, dict)
    else:
        now = _widget_at(document, where, node, path[1], object_info)
        same = bool(place) and place == now
    if place and place[0] == "name":
        read = _read_alone(node, object_info)
        if read and place[1] not in read[0]["inputs"]:
            return False
    return True if same else None


def _at(holder, step):
    if isinstance(holder, dict):
        return holder.get(step)
    if isinstance(holder, list) and isinstance(step, int):
        return holder[step] if step < len(holder) else None
    if isinstance(holder, list):
        return next((v for v in _dicts(holder) if v.get("name") == step), None)
    return None


def with_own_ids(graph: dict, document: dict) -> dict:
    """*graph* with the ids its nodes have here, where *document*'s editor
    numbers stand for them."""
    own: dict[str, str] = {}
    for where, node in _all_nodes(document):
        properties = node.get("properties")
        was = properties.get(_OWN_ID) if isinstance(properties, dict) else None
        node_id = str(node.get("id"))
        # A copied node carries it too: the first keeps it.
        if (
            not where
            and isinstance(was, str)
            and node_id in graph
            and was not in graph
            and was not in own.values()
        ):
            own[node_id] = was
    if not own:
        return graph

    def value_of(value):
        wire = _wire(value, graph)
        return [own.get(wire[0], wire[0]), wire[1]] if wire else value

    return {
        own.get(node_id, node_id): node
        | {"inputs": {k: value_of(v) for k, v in (node.get("inputs") or {}).items()}}
        for node_id, node in graph.items()
    }
