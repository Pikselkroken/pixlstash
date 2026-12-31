"""Several faces of one picture in one ComfyUI prompt (Detail faces).

A face detailer redraws one face: the picture goes in with the face masked in
its alpha, and the whole picture comes out. Several faces are that graph once
per face, joined into one prompt by :func:`chain`: each pass takes its mask
from its own upload and its picture from the pass before it. So it is one run
everywhere (one task, one GPU lease, one stop) and one picture is saved.

Every pass but the last ends in a ``PreviewImage``, which ComfyUI writes to its
temp folder. Nothing collects it unless a later face fails: the newest one is
then the picture with the faces done so far.

Nodes of pass *k* (from the second) are named ``face<k>-<their own id>``, which
is how :func:`pass_of` reads the face a run is on from a node id.
"""

import json
import re

from pixlstash.services.comfyui_recipe_service import PICTURE_SAVE_CLASSES
from pixlstash.services.workflow_hash import is_link

# A detailer that describes the face itself names the input a typed expression
# takes the place of: `{"node": "<id>", "input": "<input>"}`.
EXPRESSION_INPUT_KEY = "pixlstash_expression_input"

_PASS_RE = re.compile(r"face(\d+)-")


class NotChainable(ValueError):
    """A workflow that cannot run once per face; the message says why."""


def expression_input(graph: dict) -> tuple[str, str] | None:
    """Where *graph* takes a typed expression, as ``(node, input)``, or None."""
    declared = graph.get(EXPRESSION_INPUT_KEY)
    if not isinstance(declared, dict):
        return None
    node_id, name = str(declared.get("node")), declared.get("input")
    node = graph.get(node_id)
    if not isinstance(node, dict) or name not in (node.get("inputs") or {}):
        return None
    return node_id, name


def pass_of(node_id) -> int:
    """Which face's pass a node of a chained graph belongs to, from 1."""
    match = _PASS_RE.match(str(node_id))
    return int(match.group(1)) if match else 1


def _saver(graph: dict) -> str:
    savers = [
        node_id
        for node_id, node in graph.items()
        if isinstance(node, dict) and node.get("class_type") in PICTURE_SAVE_CLASSES
    ]
    if len(savers) != 1 or not is_link(
        (graph[savers[0]].get("inputs") or {}).get("images")
    ):
        raise NotChainable(
            "This workflow cannot do several faces: it has to save exactly one "
            "picture, for the next face to start from. Pick one face, or "
            "another face detailer."
        )
    return savers[0]


def chain(passes: list[tuple[dict, set[str]]]) -> tuple[dict, list[str]]:
    """Join one graph per face into one prompt; ``(graph, node per face)``.

    *passes* is ``(graph, loaders)`` in run order, *loaders* the nodes that load
    the picture with that face's mask. The answered nodes are where each pass's
    picture is: a ``PreviewImage`` for every one but the last, whose own
    saver stays. A node the passes share word for word (the model
    loaders) is one node in the result. Only what a pass's saved picture is made
    from is taken: any other output (a preview, a second writer) would be
    written once per face.

    Raises:
        NotChainable: a graph does not save exactly one picture, does not read
            the picture it is fed, loops, or has a node named as a pass's is.
    """
    joined: dict = {}

    def add(name: str, node: dict) -> None:
        if name in joined:
            raise NotChainable(
                "This workflow cannot do several faces: it already has a node "
                f"named {name}. Pick one face, or another face detailer."
            )
        joined[name] = node

    known: dict[str, str] = {}
    ends: list[str] = []
    picture: list | None = None
    for number, (graph, loaders) in enumerate(passes, start=1):
        saver = _saver(graph)
        prefix = f"face{number}-" if number > 1 else ""
        placed: dict[str, str] = {}
        placing: set[str] = set()
        reads_picture = False

        def link(value):
            nonlocal reads_picture
            source = str(value[0])
            if source not in graph:
                return value
            # Output 0 of a picture loader is the picture; `LoadImageMask` has
            # only the mask there.
            if (
                source in loaders
                and value[1] == 0
                and graph[source].get("class_type") != "LoadImageMask"
            ):
                reads_picture = True
                if picture is not None:
                    return list(picture)
            return [place(source), value[1]]

        def place(node_id: str) -> str:
            if node_id in placed:
                return placed[node_id]
            if node_id in placing:
                raise NotChainable("This workflow's nodes are wired in a loop.")
            placing.add(node_id)
            node = graph[node_id]
            inputs = {
                name: link(value) if is_link(value) else value
                for name, value in (node.get("inputs") or {}).items()
            }
            same = json.dumps([node.get("class_type"), inputs], sort_keys=True)
            if number > 1 and same in known:
                placed[node_id] = known[same]
                return placed[node_id]
            placed[node_id] = known[same] = f"{prefix}{node_id}"
            add(placed[node_id], {**node, "inputs": inputs})
            return placed[node_id]

        result = link(graph[saver]["inputs"]["images"])
        if not reads_picture:
            raise NotChainable(
                "This workflow cannot do several faces: it does not start from "
                "the picture it is given. Pick one face, or another face detailer."
            )
        if number < len(passes):
            end = f"face{number}-done"
            add(end, {"class_type": "PreviewImage", "inputs": {"images": result}})
        else:
            end = place(saver)
        ends.append(end)
        picture = result
    return joined, ends
