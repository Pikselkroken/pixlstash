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
_DOCUMENT_KEYS = (
    "id revision version state last_node_id last_link_id nodes links groups"
).split()
_SUBGRAPH_KEYS = [
    *_DOCUMENT_KEYS,
    *"name inputNode outputNode inputs outputs widgets reroutes".split(),
]
_NODE_KEYS = (
    "id type pos size flags order mode inputs outputs title color bgcolor shape "
    "widgets_values"
).split()
_PROPERTIES = ("Node name for S&R", "cnr_id", "aux_id", "ver", "proxyWidgets")
_CONTROLS = frozenset({"fixed", "increment", "decrement", "randomize", "image"})
_PRIMITIVE = "PrimitiveNode"
# The node's id in the workflow, on one the editor had to number anew.
_OWN_ID = "pixlstash_id"
_MAX_TRIES = 200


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


def _texts(value) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        value = list(value.values())
    return set().union(*map(_texts, value)) if isinstance(value, list) else set()


def _emptied(value, may_leave, is_secret, removed: list, path: list):
    """*value* with each text *may_leave* does not pass emptied and noted."""
    if isinstance(value, str):
        if not value or may_leave(value):
            return value
        removed.append([path, value])
        return ""
    if isinstance(value, list):
        return [
            _emptied(v, may_leave, is_secret, removed, [*path, i])
            for i, v in enumerate(value)
        ]
    if isinstance(value, dict):
        return {
            k: _emptied(
                v,
                (lambda _text: False) if is_secret(str(k)) else may_leave,
                is_secret,
                removed,
                [*path, k],
            )
            for k, v in value.items()
        }
    return value


def _secret_links(holder: dict, is_secret) -> set:
    """The links of *holder* that end in an input named as a credential."""
    return {
        str(entry.get("link"))
        for node in _dicts(holder.get("nodes"))
        for entry in _dicts(node.get("inputs"))
        if entry.get("link") is not None and is_secret(str(entry.get("name")))
    }


def _shareable(
    layout: dict, graph: dict | None, object_info: dict, is_secret
) -> tuple[dict, dict]:
    """``(document, removed)``: *layout* with only what may leave this computer.

    An editor document names its widgets by position, so a text goes along
    only where something says it is no credential: the graph holds it (whose
    own are blanked), its node could be read and names it, or every widget of
    the node has a name. Everything else is emptied, and *removed* is what
    :func:`put_back` needs to undo that.
    """
    in_graph = _texts([node.get("inputs") for node in (graph or {}).values()])
    subgraphs = {str(d.get("id")): d for d in _subgraphs(layout)}
    texts, properties = [], []

    def cleaned(node: dict, where: str, secret_links: set) -> dict:
        kind = node["type"]
        inputs, outputs = _dicts(node.get("inputs")), _dicts(node.get("outputs"))
        inputs = [
            {k: v for k, v in entry.items() if k != "widget"}
            | (
                {"widget": {"name": entry["widget"].get("name")}}
                if isinstance(entry.get("widget"), dict)
                else {}
            )
            for entry in inputs
        ]
        own = node.get("properties")
        own = own if isinstance(own, dict) else {}
        sent = {k: own[k] for k in _PROPERTIES if k in own}
        proxies = sent.get("proxyWidgets")
        if not isinstance(proxies, list):
            sent.pop("proxyWidgets", None)
            proxies = []
        if own != sent:
            left = {k: v for k, v in own.items() if k not in sent}
            properties.append([where, node.get("id"), kind, left])
        values = node.get("widgets_values")
        links = {
            str(link)
            for entry in outputs
            for link in (entry["links"] if isinstance(entry.get("links"), list) else [])
        }

        def known(text: str) -> bool:
            return text in in_graph

        may_leave = known
        if kind in _NOTES:
            may_leave = lambda _text: True  # noqa: E731
        elif links & secret_links:
            pass
        elif isinstance(values, dict):
            may_leave = lambda _text: True  # noqa: E731
        elif kind in object_info:
            alone = {**node, "id": 1, "mode": 0}
            alone["inputs"] = [entry | {"link": None} for entry in inputs]
            read, _why = convert_ui_graph_to_api(
                {"nodes": [alone], "links": []}, object_info
            )
            if read:
                named = read["1"]["inputs"]
                held = _texts([v for k, v in named.items() if is_secret(k)])
                fine = _texts([v for k, v in named.items() if not is_secret(k)])
                fine |= _CONTROLS
                may_leave = lambda text: (  # noqa: E731
                    text in in_graph or (text in fine and text not in held)
                )
        else:
            names = [
                str(entry["widget"].get("name"))
                for entry in inputs
                if "widget" in entry
            ]
            count = len(values) if isinstance(values, list) else 0
            if kind == _PRIMITIVE:
                names = [
                    str(entry["widget"].get("name"))
                    for entry in outputs
                    if isinstance(entry.get("widget"), dict)
                ]
                count = 1
            elif kind in subgraphs:
                names += [
                    str(entry.get("name"))
                    for entry in _dicts(subgraphs[kind].get("inputs"))
                ]
                names += _texts(proxies)
            if len(names) >= max(count, 1) and not any(map(is_secret, names)):
                may_leave = lambda _text: True  # noqa: E731
        emptied: list = []
        values = _emptied(values, may_leave, is_secret, emptied, [])
        texts.extend(
            [where, node.get("id"), kind, path, value] for path, value in emptied
        )
        kept = {k: node[k] for k in _NODE_KEYS if k in node}
        kept |= {"inputs": inputs, "outputs": outputs, "properties": sent}
        return kept | ({"widgets_values": values} if "widgets_values" in node else {})

    def held_by(holder: dict, keys, where: str) -> dict:
        secret_links = _secret_links(holder, is_secret)
        return {k: holder[k] for k in keys if k in holder} | {
            "nodes": [
                cleaned(node, where, secret_links)
                for node in _dicts(holder.get("nodes"))
                if isinstance(node.get("type"), str)
            ]
        }

    layout = deepcopy(layout)
    document = held_by(layout, _DOCUMENT_KEYS, "") | {"config": {}, "extra": {}}
    if subgraphs:
        document["definitions"] = {
            "subgraphs": [
                held_by(d, _SUBGRAPH_KEYS, str(d.get("id"))) for d in _subgraphs(layout)
            ]
        }
    return document, {
        "texts": texts,
        "properties": properties,
        "extra": layout.get("extra") if isinstance(layout.get("extra"), dict) else {},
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
    primitives = [n for _w, n in _all_nodes(layout) if n.get("type") == _PRIMITIVE]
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


def put_back(document: dict, removed: dict) -> dict:
    """*document*, back from Comfy Cloud, with what was *removed* in it again.

    Only where it is still empty on the same node: a text typed there stands.
    """
    document = deepcopy(document)
    nodes = {
        (where, str(node.get("id")), str(node.get("type"))): node
        for where, node in _all_nodes(document)
    }
    for where, node_id, kind, path, value in removed.get("texts") or []:
        holder = nodes.get((where, str(node_id), kind))
        for step in ["widgets_values", *path[:-1]]:
            holder = _at(holder, step)
        if path and _at(holder, path[-1]) == "":
            holder[path[-1]] = value
    for where, node_id, kind, left in removed.get("properties") or []:
        node = nodes.get((where, str(node_id), kind))
        if node is not None:
            own = node.get("properties")
            node["properties"] = left | (own if isinstance(own, dict) else {})
    extra = document.get("extra")
    document["extra"] = (removed.get("extra") or {}) | (
        extra if isinstance(extra, dict) else {}
    )
    return document


def _at(holder, step):
    if isinstance(holder, dict):
        return holder.get(step)
    if isinstance(holder, list) and isinstance(step, int) and step < len(holder):
        return holder[step]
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
