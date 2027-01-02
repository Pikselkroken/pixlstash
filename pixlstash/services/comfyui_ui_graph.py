"""Convert a ComfyUI **editor** graph into the API prompt ComfyUI executes.

ComfyUI embeds two different things in a picture it generates: the ``prompt``
chunk, which is the resolved API graph the server ran, and the ``workflow``
chunk, which is the editor's own node graph. Only the first is submittable, and
for a long time PixlStash refused to look at the second at all - converting one
means re-resolving widget values, links and bypassed nodes exactly as the
ComfyUI frontend does, and a near-miss yields a graph that runs and silently
generates something else.

That refusal cost every picture whose ``prompt`` chunk is missing - a file
exported from the editor, re-saved by a node that only writes ``workflow``, or
put together by hand - its whole recipe, which is most of what the lightbox's
Recipe tab is for.

**So the conversion is done, and it is done with ComfyUI rather than guessed
at.** ``/object_info`` is the same map the frontend builds its widgets from: it
names every input of every installed class, in declaration order, and marks the
ones that carry an extra frontend-only widget (``control_after_generate`` after
a seed, the upload button on a file picker). With it in hand the positional
``widgets_values`` array maps onto named inputs the way the editor maps it. A
file from a current ComfyUI also keeps every value by name
(``widgets_values_named``), and then the names are read and the array is not,
which is what the editor does when it opens the file.

What the map does not say is read from the frontend's own source (ComfyUI
frontend 1.55.18) into small rules here: the widgets an extension adds to a
class by name (``_EDITOR_WIDGETS``), the control a seed gets by its name, the
custom widget types, and the deprecated ``PrimitiveNode``, which the editor
resolves into the widgets it feeds. Each rule carries a guard, so a file laid
out some other way is still refused rather than read shifted.

**The safety property is that this refuses rather than approximates.** Every
node must be a class this ComfyUI declares, and its widget values must be
accounted for exactly; one unexplained value means the model of the frontend is
off and every later value in that node is suspect, so the whole conversion is
abandoned and the caller is told why. Measured over the 15 editor/API workflow
pairs shipped by comfyui-multigpu: 8 rebuilt, all 8 byte-identical to the API
half, 0 wrong, 7 refused with a reason.
"""

from __future__ import annotations

import logging
import re
from typing import NamedTuple

from pixlstash.services.workflow_hash import (
    _MAX_INLINED_NODES,
    UI_PASSTHROUGH_CLASSES,
    _normalized_ui_links,
    _subgraph_definitions,
    bypass_input_slot,
)

logger = logging.getLogger(__name__)

# Input types whose value is a widget in the editor rather than a wire. A combo
# declares its options as a list in place of a type name, so anything that is
# not a string is a combo.
#
# Besides the built-in five, the custom widgets the editor draws for a type
# and queues as saved (frontend `scripts/widgets.ts`, no `serializeValue`): a
# colour's hex string, a box, a canvas's boxes, a curve. The frontend registers
# more; an input of a type not listed is read as a socket, so a file that saved
# a value for it is refused for carrying one more value than its inputs account
# for.
_WIDGET_TYPES = frozenset(
    {
        "INT",
        "FLOAT",
        "STRING",
        "BOOLEAN",
        "COMBO",
        "COLOR",
        "BOUNDING_BOX",
        "BOUNDING_BOXES",
        "CURVE",
    }
)

# One box. Its value holds all four numbers, and the editor saves each of them
# once more in a slot of its own (`useBoundingBoxWidget.ts`), which it never
# queues.
_BOUNDING_BOX = "BOUNDING_BOX"
_BOX_FIELDS = ("x", "y", "width", "height")

# A widget the editor still queues but no longer saves, with the value it is
# made with: ImageCompare's slider (`useImageCompareWidget.ts` sets
# `widget.serialize = false`). It takes no slot; a file saved before that has
# one, which `_EDITOR_WIDGETS` accounts for.
_UNSAVED_WIDGETS = {"IMAGECOMPARE": ("", "")}

# Widgets whose value the editor makes when the graph is queued, by rendering
# its 3D view (`load3d.ts`, `load3dPreviewExtensions.ts`) or taking a webcam
# frame (`webcamCapture.ts`). Nothing in the file is what would be sent.
_RENDERED_WIDGET_TYPES = frozenset({"LOAD_3D", "WEBCAM"})

# ComfyUI's CustomCombo keeps its options as string widgets after the choice
# and a hidden `index`, and the editor queues `index` as the choice's place
# among them, which the server returns as its INDEX output
# (`extensions/core/customWidgets.ts`, `comfy_extras/nodes_logic.py`).
_CUSTOM_COMBO = "CustomCombo"

# The INT inputs the editor gives a control widget by name, declared or not,
# and the values that control can hold (frontend `scripts/widgets.ts`).
_SEED_NAMES = ("seed", "noise_seed")
_CONTROL_VALUES = frozenset({"fixed", "increment", "decrement", "randomize"})

# The options that give a file picker the editor's upload button. **The button
# is not drawn after its picker.** The editor adds an `upload` input to the
# definition it builds, outside `input_order`, so the button comes after every
# declared widget: for the first REQUIRED combo with one of these (frontend
# `extensions/core/uploadImage.ts`, `isMediaUploadComboInput`), or a required
# `audio` with `audio_upload` (`uploadAudio.ts`). One `upload` key, so one
# button at most.
_MEDIA_UPLOAD_OPTIONS = ("image_upload", "video_upload", "animated_image_upload")


def said_of(value) -> str:
    """*value* as a problem names it: never a text, which may be a credential
    and is both shown and logged."""
    if isinstance(value, str):
        return f"a text of {len(value)} characters"
    if isinstance(value, (list, dict)):
        return "a list" if isinstance(value, list) else "an object"
    return repr(value)


def _empty(value) -> bool:
    """A button's slot."""
    return value is None


def _blank(value) -> bool:
    """A DOM widget's slot with no value of its own: ``None`` from older
    frontends, ``""`` from 1.55."""
    return value is None or value == ""


def _anything(value) -> bool:
    """A display's slot: a preview, a player, the text a run wrote."""
    return True


def _upload_value(value) -> bool:
    """The upload button's slot: the picture/video button is made with the
    value ``"image"`` (``useImageUploadWidget.ts``), the audio one with ``""``."""
    return value in (None, "", "image")


# Widgets the editor gives a class beyond what `/object_info` declares. An
# extension adds each when the node is made, after the declared widgets, so
# each takes a trailing slot of `widgets_values` that no API input reads, in
# this order, before the upload button. Each slot is OPTIONAL - a file saved
# before the widget existed, or since the editor stopped saving it, has fewer
# values - and CHECKED: an `_empty` or `_blank` slot holding a value means the
# file is laid out some other way, and the node is refused rather than shifted. A layout is
# only as good as the version it was read from, which each group names.
_EDITOR_WIDGETS = {
    # ComfyUI frontend 1.55.18, `extensions/core/`. A text preview and its
    # Markdown switch (`textPreviewWidgets.ts`); older frontends saved three.
    "PreviewAny": (_anything, _anything, _anything),
    "SaveText": (_anything, _anything, _anything),
    # The audio player (`uploadAudio.ts`).
    **dict.fromkeys(
        (
            "LoadAudio",
            "SaveAudio",
            "PreviewAudio",
            "SaveAudioMP3",
            "SaveAudioOpus",
            "SaveAudioAdvanced",
        ),
        (_anything,),
    ),
    # The 3D preview (`saveMesh.ts`).
    "SaveGLB": (_anything,),
    # The slider, from before the editor stopped saving it (`_UNSAVED_WIDGETS`).
    "ImageCompare": (_anything,),
    # The text a run sends back (`useNodeProgressText.ts`), on the classes
    # whose server code sends it (`send_progress_text` in ComfyUI 0.42).
    **dict.fromkeys(
        (
            "GetImageSize",
            "GetLatentSize",
            "GetAudioLatentSize",
            "GetMeshInfo",
            "DecimateMesh",
            "RemeshMesh",
            "UnwrapMesh",
            "GetSplatCount",
            "StartLoop",
            "LoopProgress",
        ),
        (_anything,),
    ),
    # KJNodes 1.4.0, `web/js/jsnodes.js`: the "Update inputs" button.
    **dict.fromkeys(
        (
            "ConditioningMultiCombine",
            "ImageBatchMulti",
            "ImageAddMulti",
            "CrossFadeImagesMulti",
            "TransitionImagesMulti",
            "ImageConcatMulti",
            "MaskBatchMulti",
            "JoinStringMulti",
        ),
        (_empty,),
    ),
    # ComfyUI-PixlStash 9aeb116, `web/js/combo_widgets.js`: the Browse
    # buttons, and the shelf rows and pictures beside them (DOM widgets).
    "PixlStashPictureLoader": (_empty,),
    "PixlStashAdapterLoader": (_empty, _blank),
    "PixlStashMultiAdapterLoader": (_blank,),
    "PixlStashVAELoader": (_blank,),
    "PixlStashCLIPLoader": (_blank, _blank),
    "PixlStashControlNetLoader": (_blank,),
    "PixlStashUpscaleModelLoader": (_blank,),
    "PixlStashCheckpointLoader": (_blank,),
}

# Editor furniture. These carry no class on the server and nothing a run needs,
# so they are dropped rather than refused.
_ANNOTATION_CLASSES = frozenset({"Note", "MarkdownNote"})

# Node packs' editor-only nodes (`isVirtualNode`, no server class): toggles,
# labels and bookmarks that act on the canvas, never on a run. Read from
# rgthree-comfy 1.0.2605082257 (`web/comfyui/`) and comfy-mtb 0.5.4
# (`web/note_plus.js`). Not rgthree's Random Unmuter, which unmutes a node when
# the graph is queued. Dropped only while ComfyUI has no class of the name, and
# a wire from one into a real node is still refused by `_resolve`.
_VIRTUAL_PACK_CLASSES = frozenset(
    {
        "Fast Groups Muter (rgthree)",
        "Fast Groups Bypasser (rgthree)",
        "Fast Muter (rgthree)",
        "Fast Bypasser (rgthree)",
        "Fast Actions Button (rgthree)",
        "Label (rgthree)",
        "Bookmark (rgthree)",
        "Node Collector (rgthree)",
        "Mute / Bypass Repeater (rgthree)",
        "Mute / Bypass Relay (rgthree)",
        "Note Plus (mtb)",
    }
)

# The editor's legacy group nodes, saved as `workflow>NAME` and expanded by the
# editor before it queues. PixlStash does not expand them.
_GROUP_NODE_PREFIX = "workflow>"

# Drawn links. `UI_PASSTHROUGH_CLASSES` is the repo's own list of what is
# "present in the UI graph, absent from the executed API graph" and is imported
# rather than restated: a second, smaller copy here read `Reroute` only, so a
# graph wired through a KJNodes `GetNode` converted with nothing feeding the
# node downstream of it.
#
# **Checked before `/object_info`, deliberately.** KJNodes registers `GetNode`
# and `SetNode` server-side, so they ARE in the map on a machine that has the
# pack - and the editor still resolves them away before submitting. Emitting
# one because ComfyUI declares it would put a node in the prompt that the
# editor never sends.
_SET_NODE = "SetNode"
_GET_NODE = "GetNode"

# Widget values that are a type the input cannot hold. The positional array
# carries no names, so this is the only thing that catches a node whose widget
# list has been re-ordered by a pack update: the COUNT still matches when one
# widget is dropped and another added, and the values land on the wrong inputs.
# A swap between two widgets of the SAME type is invisible to this and to any
# other check the array allows - the honest residual, not a claim of safety.
# A node that also saves its values by name does not have this problem.
_TYPE_HOLDS = {
    "INT": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "FLOAT": lambda value: (
        isinstance(value, (int, float)) and not isinstance(value, bool)
    ),
    "STRING": lambda value: isinstance(value, str),
    "BOOLEAN": lambda value: isinstance(value, bool),
    "COLOR": lambda value: isinstance(value, str),
    _BOUNDING_BOX: lambda value: (
        isinstance(value, dict)
        and all(_TYPE_HOLDS["FLOAT"](value.get(field)) for field in _BOX_FIELDS)
    ),
    "BOUNDING_BOXES": lambda value: isinstance(value, list),
    "CURVE": lambda value: isinstance(value, dict),
}

# Where a current ComfyUI keeps a node's widget values by widget name, beside the
# positional array. Its editor restores from this one and ignores the array.
_NAMED_VALUES = "widgets_values_named"

# Node.mode in the editor graph: 2 is muted, 4 is bypassed. Neither runs.
_MODE_MUTED = 2
_MODE_BYPASSED = 4

# A wire chased through reroutes and bypassed nodes cannot reasonably be this
# long; a cycle in a hand-edited file would otherwise not terminate.
_MAX_LINK_DEPTH = 64

# The one refusal that is about the MACHINE rather than about the graph, and
# the only one that goes away by itself. Named so a caller can rank it: "start
# ComfyUI" and "this workflow cannot be rebuilt" send a reader to different
# places, and reporting the second for the first reads as permanent.
NO_OBJECT_INFO = "PixlStash does not know which nodes ComfyUI has"


def is_ui_graph(workflow) -> bool:
    """Return True when *workflow* is an editor graph with nodes to convert."""
    return isinstance(workflow, dict) and isinstance(workflow.get("nodes"), list)


def _declared_inputs(node_spec: dict) -> list[tuple[str, object, dict, bool]]:
    """``[(name, type_field, options, required)]`` for a class, in order.

    ``input_order`` is ComfyUI's own answer to "which widget comes first",
    which is the only thing that makes a positional ``widgets_values`` array
    readable. Without it the dict's insertion order is the same answer for
    every ComfyUI this decade, so it is the fallback rather than a refusal.
    """
    inputs = node_spec.get("input")
    if not isinstance(inputs, dict):
        return []
    order = node_spec.get("input_order")
    order = order if isinstance(order, dict) else {}
    declared: list[tuple[str, object, dict, bool]] = []
    for group in ("required", "optional"):
        group_spec = inputs.get(group)
        if not isinstance(group_spec, dict):
            continue
        names = order.get(group)
        if not isinstance(names, list):
            names = list(group_spec.keys())
        for name in names:
            entry = group_spec.get(name)
            if not isinstance(entry, list) or not entry:
                continue
            options = entry[1] if len(entry) > 1 and isinstance(entry[1], dict) else {}
            # A V3 multi-type input (`"FLOAT,INT"`) names the widget it draws
            # in `widgetType`, and the editor reads `widgetType ?? type`. Only
            # a plain widget type is taken: a custom one (`PAINTER` on a
            # STRING) is still a widget, which the declared type already says.
            type_field = entry[0]
            if options.get("widgetType") in _WIDGET_TYPES:
                type_field = options["widgetType"]
            declared.append((str(name), type_field, options, group == "required"))
    return declared


# ComfyUI's V3 dynamic combo: the chosen option brings inputs of its own. The
# editor inserts their widgets straight after the combo's, required then
# optional, named `<combo>.<input>` (frontend `dynamicWidgets.ts`), and the
# server reads them under those names (`comfy_api/latest/_io.py`).
_DYNAMIC_COMBO = "COMFY_DYNAMICCOMBO_V3"


def _dynamic_option_inputs(
    name: str, options: dict, chosen
) -> list[tuple[str, object, dict, bool]] | None:
    """The chosen option's own inputs, prefixed, or None for an unknown key."""
    for option in options.get("options") or ():
        if isinstance(option, dict) and option.get("key") == chosen:
            nested = _declared_inputs({"input": option.get("inputs") or {}})
            return [(f"{name}.{n}", t, o, r) for n, t, o, r in nested]
    return None


# ComfyUI's V3 dynamic group: a number of rows that each hold the same inputs,
# such as the LoRAs of `LoadLoraModel`. The editor inserts the rows' widgets
# straight after the one that counts them, named `<group>.<row>.<input>`
# (frontend `dynamicGroupWidget.ts`), and never sends the count itself.
_DYNAMIC_GROUP = "COMFY_DYNAMICGROUP_V3"


def _dynamic_group_inputs(
    name: str, options: dict, rows
) -> list[tuple[str, object, dict, bool]] | None:
    """The inputs of a group's rows, or None for a count it cannot have."""
    if not _TYPE_HOLDS["INT"](rows) or rows > options.get("max", rows):
        return None
    row = _declared_inputs({"input": options.get("template") or {}})
    return [
        (f"{name}.{number}.{n}", t, o, r)
        for number in range(max(rows, options.get("min", 0)))
        for n, t, o, r in row
    ]


_NO_DEFAULT = object()


def _declared_default(type_field, options: dict):
    """The value ComfyUI gives a widget the file has no value for.

    The declared ``default``, else a combo's first choice (a list type, or the
    ``options`` of a ``COMBO``, or a dynamic combo's first key), or a dynamic
    group's fewest rows - what the editor shows on a fresh node.
    ``_NO_DEFAULT`` when there is none.
    """
    if type_field == _DYNAMIC_GROUP:
        return options.get("min", 0)
    if "default" in options:
        return options["default"]
    if isinstance(type_field, list) and type_field:
        return type_field[0]
    choices = options.get("options")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if type_field == _DYNAMIC_COMBO:
            return (
                first.get("key", _NO_DEFAULT)
                if isinstance(first, dict)
                else _NO_DEFAULT
            )
        return first
    return _NO_DEFAULT


def _is_widget(type_field, options: dict) -> bool:
    """Whether this input takes a value from ``widgets_values``.

    ``forceInput``/``defaultInput`` are the editor's "this one is a socket even
    though its type could be typed in", so they take no widget slot.
    """
    if options.get("forceInput") or options.get("defaultInput"):
        return False
    if not isinstance(type_field, str):
        return True
    return type_field in _WIDGET_TYPES or type_field in (
        _DYNAMIC_COMBO,
        _DYNAMIC_GROUP,
    )


def _extra_widget_slots(type_field, options: dict) -> int:
    """The slots the editor saves right after an input's own, besides a control
    it adds by name: a declared control widget, or the numbers of a box."""
    if type_field == _BOUNDING_BOX:
        return len(_BOX_FIELDS)
    return 1 if options.get("control_after_generate") else 0


def _leaves_controls(options: dict) -> bool:
    """Whether changing this choice left a control widget behind in the file.

    An option's seed comes with a control. Until 2026-12-17 the editor took the
    seed away with its option and forgot the control, once per change, so a file
    can hold any number of them. They come after the chosen option's widgets
    (frontend `dynamicWidgets.ts`).
    """
    return any(
        nested.get("control_after_generate")
        for option in options.get("options") or ()
        if isinstance(option, dict)
        for _name, _type, nested, _required in _declared_inputs(
            {"input": option.get("inputs") or {}}
        )
    )


def _can_hold_a_control(type_field, options: dict) -> bool:
    """Whether a control's word may be this widget's own value.

    A text can hold any word, and so may a list this ComfyUI does not spell out.
    The word is then read as the value, and the count of values decides.
    """
    if type_field in ("INT", "FLOAT", "BOOLEAN"):
        return False
    choices = options.get("options") if type_field == "COMBO" else type_field
    if isinstance(choices, list) and choices:
        return any(word in choices for word in _CONTROL_VALUES)
    return True


def _past_left_controls(positional: list, at: int) -> int:
    """The first slot from *at* on that does not hold a control's value."""
    while (
        at < len(positional)
        and isinstance(positional[at], str)
        and positional[at] in _CONTROL_VALUES
    ):
        at += 1
    return at


def _prompt_value(value):
    """A widget value as the editor queues it.

    A list is wrapped, because a bare list in a prompt is a wire; ComfyUI
    unwraps it before the node runs (frontend ``utils/executionUtil.ts``).
    """
    return {"__value__": value} if isinstance(value, list) else value


def _has_upload_button(declared: list) -> bool:
    """Whether the editor adds its upload button to this class."""
    for name, type_field, options, required in declared:
        if not required:
            continue
        is_combo = isinstance(type_field, list) or type_field == "COMBO"
        if is_combo and any(options.get(o) is True for o in _MEDIA_UPLOAD_OPTIONS):
            return True
        if name == "audio" and options.get("audio_upload") is True:
            return True
    return False


def control_by_name(name: str, type_field, options: dict) -> bool:
    """Whether the editor gives this input a control widget by its name alone.

    An INT named ``seed`` or ``noise_seed`` gets one when it does not
    declare ``control_after_generate`` at all (frontend ``useIntWidget.ts``:
    ``control_after_generate ?? name in ['seed', 'noise_seed']``). A declared
    value decides on its own: ``True`` is counted by
    :func:`_extra_widget_slots`, ``False`` means no control.
    """
    return (
        type_field == "INT"
        and options.get("control_after_generate") is None
        and name in _SEED_NAMES
    )


def _no_class(node_class: str) -> str:
    """Why a node of a class this ComfyUI does not have cannot be converted."""
    if node_class.startswith(_GROUP_NODE_PREFIX):
        return (
            f"{node_class!r} is a legacy group node, which PixlStash cannot "
            "expand: ungroup it in ComfyUI and save the workflow again"
        )
    return f"this ComfyUI has no node class {node_class!r}"


def _node_class(node: dict) -> str:
    """The server class of an editor node: its ``type``, and only that.

    **Never ``properties["Node name for S&R"]``.** That is a litegraph property
    - a node pack writes it, the owner can edit it in the properties panel, and
    the editor graph is file metadata, so it is attacker-authorable. Preferring
    it would let a crafted file show one class in the workflow box the owner
    reads and submit another to their ComfyUI. ComfyUI's own ``graphToPrompt``
    reads ``comfyClass ?? type``, never that property, and this follows it.
    """
    return str(node.get("type") or "")


def _constant_name(node: dict) -> str | None:
    """The name a KJNodes ``SetNode``/``GetNode`` files its wire under."""
    values = node.get("widgets_values")
    if isinstance(values, list) and values and isinstance(values[0], str):
        return values[0]
    if isinstance(values, dict):
        for key in ("Constant", "constant", "name"):
            value = values.get(key)
            if isinstance(value, str) and value:
                return value
    return None


# A value a subgraph instance supplies for an inner widget, keyed by widget name.
# Set by `inline_subgraphs` on the inner node; `_node_inputs` prefers it to the
# node's own `widgets_values`, which hold the definition's default. A tuple,
# because a file's keys are strings: none can set one itself.
_WIDGET_OVERRIDES = ("widget overrides",)

# On an inlined node's socket: the inner widget whose value it takes.
_SHARED_WIDGET = ("shared widget",)


class _InnerWidget(NamedTuple):
    """A widget inside an expanded subgraph."""

    node: object
    name: str


# A subgraph's two boundary nodes, as their definitions number them.
_SUBGRAPH_INPUT_ID = -10
_SUBGRAPH_OUTPUT_ID = -20


class _Inliner:
    """An editor graph with its subgraph instances expanded in place.

    The result is an ordinary editor graph the converter already reads: each
    active instance is replaced by its definition's nodes, keyed ``"75:61"``
    the way ComfyUI numbers them in its own API export, and every wire that
    crossed a subgraph boundary is re-pointed at what really feeds it. Reroutes,
    bypassed and muted nodes and Get/Set pairs are left as nodes, because the
    converter resolves those itself.

    **Where an instance's own values go.** An instance carries one
    ``widgets_values`` entry per definition input that feeds an inner widget,
    in that input's slot order - measured on ComfyUI's 200 subgraph templates:
    107 of 108 instances that carry values, 458 of 458 typed values lining up. Such a value wins
    when the instance leaves the input unwired; a wire wins over it. An
    instance with no values (one whose widgets are promoted, ``proxyWidgets``)
    leaves the inner node's own value, which is where those are kept.
    """

    def __init__(self, workflow: dict):
        self.definitions = _subgraph_definitions(workflow)
        self.problems: list[str] = []
        self.nodes: dict = {}
        # (target key, target slot) -> (origin key, origin slot)
        self.edges: dict = {}
        # id of a definition -> its `_widget_slots`
        self._slots: dict = {}
        self._flatten(workflow.get("nodes"), workflow.get("links"), "", 0)

    @staticmethod
    def _key(prefix: str, node_id):
        return node_id if not prefix else f"{prefix}{node_id}"

    def _flatten(self, node_list, links, prefix: str, depth: int) -> None:
        if depth > _MAX_LINK_DEPTH:
            self.problems.append("subgraphs nest deeper than PixlStash follows")
            return
        for node in node_list or ():
            if not isinstance(node, dict) or node.get("id") is None:
                continue
            if node.get("id") in (_SUBGRAPH_INPUT_ID, _SUBGRAPH_OUTPUT_ID) and prefix:
                continue
            if len(self.nodes) >= _MAX_INLINED_NODES:
                self.problems.append(
                    f"expanding its subgraphs makes more than {_MAX_INLINED_NODES} nodes"
                )
                return
            key = self._key(prefix, node["id"])
            definition = self.definitions.get(str(node.get("type")))
            active = (node.get("mode") or 0) not in (_MODE_MUTED, _MODE_BYPASSED)
            if definition is None or not active:
                # An inactive instance stays a node: the converter skips a
                # muted one and splices a bypassed one through its own slots.
                self.nodes[key] = {"node": node, "kind": "node"}
                continue
            self.nodes[key] = {
                "node": node,
                "kind": "instance",
                "definition": definition,
            }
            inner = f"{key}:"
            self._flatten(
                definition.get("nodes"), definition.get("links"), inner, depth + 1
            )
            # After the definition's own nodes, so these two always win.
            self.nodes[f"{inner}{_SUBGRAPH_INPUT_ID}"] = {
                "kind": "boundary_in",
                "instance": key,
            }
            self.nodes[f"{inner}{_SUBGRAPH_OUTPUT_ID}"] = {"kind": "boundary_out"}
        for origin, origin_slot, target, target_slot in _normalized_ui_links(links):
            self.edges[(self._key(prefix, target), target_slot)] = (
                self._key(prefix, origin),
                origin_slot,
            )

    @staticmethod
    def _slot_by_name(entries, name) -> int | None:
        # No name is no match: an entry missing its own "name" must not
        # answer for a slot the definition does not declare.
        if name is None:
            return None
        for index, entry in enumerate(entries or ()):
            if isinstance(entry, dict) and entry.get("name") == name:
                return index
        return None

    def _instance_value(self, instance: dict, slot: int, name):
        """``(True, value)`` the instance supplies for definition input *slot*."""
        node, definition = instance["node"], instance["definition"]
        named = node.get(_NAMED_VALUES)
        if isinstance(named, dict):
            return name in named, named.get(name)
        values = node.get("widgets_values")
        if not isinstance(values, list) or not values:
            return False, None
        feeding = sorted(self._widget_slots(definition))
        if slot not in feeding:
            return False, None
        rank = feeding.index(slot)
        if len(values) != len(feeding):
            self.problems.append(
                f"subgraph node {node.get('id')} carries {len(values)} values for "
                f"{len(feeding)} widget inputs, so they cannot be matched up"
            )
            return False, None
        return True, values[rank]

    def _widget_slots(self, definition: dict) -> dict[int, tuple]:
        """Definition input slots that feed a widget of an inner node.

        Each with the first such widget, ``(node id, input name)``: the one the
        instance shows, and whose value it has while it keeps none of its own.
        """
        if id(definition) in self._slots:
            return self._slots[id(definition)]
        inner = {
            n.get("id"): n for n in definition.get("nodes") or () if isinstance(n, dict)
        }
        slots: dict[int, tuple] = {}
        self._slots[id(definition)] = slots
        for origin, origin_slot, target, target_slot in _normalized_ui_links(
            definition.get("links")
        ):
            if origin != _SUBGRAPH_INPUT_ID:
                continue
            inputs = (inner.get(target) or {}).get("inputs") or []
            entry = inputs[target_slot] if 0 <= target_slot < len(inputs) else None
            if isinstance(entry, dict) and entry.get("widget"):
                slots.setdefault(origin_slot, (target, entry.get("name")))
        return slots

    def origin(self, key, slot: int, depth: int = 0):
        """What really feeds output *slot* of *key*.

        ``("node", key, slot)``, ``("value", v)`` for an instance's own value,
        ``("widget", w)`` for an input with neither, which the instance shows as
        the :class:`_InnerWidget` *w*, or ``None`` when nothing does.
        """
        if depth > _MAX_LINK_DEPTH:
            self.problems.append("a wire runs in a circle through subgraphs")
            return None
        entry = self.nodes.get(key)
        if entry is None:
            return None
        if entry["kind"] == "boundary_in":
            instance = self.nodes[entry["instance"]]
            definition_inputs = instance["definition"].get("inputs") or []
            name = (
                definition_inputs[slot].get("name")
                if 0 <= slot < len(definition_inputs)
                and isinstance(definition_inputs[slot], dict)
                else None
            )
            outer_slot = self._slot_by_name(instance["node"].get("inputs"), name)
            edge = (
                self.edges.get((entry["instance"], outer_slot))
                if outer_slot is not None
                else None
            )
            found = self.origin(*edge, depth + 1) if edge is not None else None
            if found is not None and found[0] != "widget":
                return found
            has, value = self._instance_value(instance, slot, name)
            if has:
                return ("value", value)
            shown = self._widget_slots(instance["definition"]).get(slot)
            if shown is None:
                return found
            inner = self._key(f"{entry['instance']}:", shown[0])
            return ("widget", _InnerWidget(inner, shown[1]))
        if entry["kind"] == "instance":
            outputs = entry["node"].get("outputs") or []
            name = (
                outputs[slot].get("name")
                if 0 <= slot < len(outputs) and isinstance(outputs[slot], dict)
                else None
            )
            inner_slot = self._slot_by_name(entry["definition"].get("outputs"), name)
            if inner_slot is None:
                return None
            edge = self.edges.get((f"{key}:{_SUBGRAPH_OUTPUT_ID}", inner_slot))
            return self.origin(*edge, depth + 1) if edge else None
        if entry["kind"] == "boundary_out":
            return None
        return ("node", key, slot)

    def run(self) -> dict:
        nodes, links = [], []
        for key, entry in self.nodes.items():
            if entry["kind"] != "node":
                continue
            node = dict(entry["node"], id=key)
            overrides = {}
            inputs = []
            for target_slot, slot_entry in enumerate(node.get("inputs") or []):
                if not isinstance(slot_entry, dict):
                    inputs.append(slot_entry)
                    continue
                slot_entry = dict(slot_entry, link=None)
                edge = self.edges.get((key, target_slot))
                found = self.origin(*edge) if edge else None
                if found and found[0] == "node":
                    link_id = len(links) + 1
                    links.append(
                        [
                            link_id,
                            found[1],
                            found[2],
                            key,
                            target_slot,
                            slot_entry.get("type"),
                        ]
                    )
                    slot_entry["link"] = link_id
                elif found and found[0] == "value":
                    widget = slot_entry.get("widget") or {}
                    # By the input's own name, which is what `_node_inputs`
                    # matches; the widget's name is only the fallback.
                    name = slot_entry.get("name") or widget.get("name")
                    if name is None:
                        # Dropping the value would run the inner node's own.
                        self.problems.append(
                            f"node {key} has an unnamed input fed by a subgraph "
                            "instance's value, so the value cannot be placed"
                        )
                    else:
                        overrides[str(name)] = found[1]
                elif found and not slot_entry.get("widget"):
                    # A widget keeps its own value; a plain socket has none.
                    slot_entry[_SHARED_WIDGET] = found[1]
                inputs.append(slot_entry)
            node["inputs"] = inputs
            if overrides:
                node[_WIDGET_OVERRIDES] = overrides
            nodes.append(node)
        return {"nodes": nodes, "links": links}


def inline_subgraphs(workflow: dict) -> tuple[dict | None, list[str]]:
    """*workflow* with its subgraphs expanded, or the problems that stop it.

    A graph without subgraph definitions is returned as it is.
    """
    if not (workflow.get("definitions") or {}).get("subgraphs"):
        return workflow, []
    inliner = _Inliner(workflow)
    for key, entry in inliner.nodes.items():
        node_type = str((entry.get("node") or {}).get("type") or "")
        if (
            entry["kind"] == "node"
            and _SUBGRAPH_ID.fullmatch(node_type)
            and (entry["node"].get("mode") or 0) not in (_MODE_MUTED, _MODE_BYPASSED)
        ):
            inliner.problems.append(
                f"node {key} is a subgraph whose definition is not in the file"
            )
    flat = inliner.run()
    if inliner.problems:
        return None, inliner.problems
    return dict(workflow, nodes=flat["nodes"], links=flat["links"], definitions={}), []


# A subgraph instance's class is its definition's uuid.
_SUBGRAPH_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _index_links(workflow: dict) -> dict[object, tuple[object, int]]:
    """``{link_id: (origin_node_id, origin_slot)}`` for both link spellings."""
    links: dict[object, tuple[object, int]] = {}
    for link in workflow.get("links") or []:
        if isinstance(link, list) and len(link) >= 3:
            links[link[0]] = (link[1], link[2])
        elif isinstance(link, dict) and link.get("id") is not None:
            links[link["id"]] = (link.get("origin_id"), link.get("origin_slot") or 0)
    return links


# The editor's deprecated `PrimitiveNode`: no server class, one widget whose
# value the editor writes into every widget it is wired to before it queues
# the graph (frontend `extensions/core/widgetInputs.ts`, through
# `widgetValuePropagation.ts`). With "Run widget replace on values" set it
# first expands `%date%`-style patterns, which only the editor can do.
_PRIMITIVE_NODE = "PrimitiveNode"
_TEXT_REPLACEMENT = "Run widget replace on values"


class _Literal:
    """A wire that carries a value rather than a node's output."""

    __slots__ = ("value", "origin")

    def __init__(self, value, origin):
        self.value = value
        self.origin = origin


def _subgraph_prefix(node_id) -> str:
    """``"75"`` for an inlined ``"75:61"``; empty at the top level."""
    return str(node_id).rpartition(":")[0]


class _Converter:
    """One conversion. Holds the graph's indexes so the link chase is cheap."""

    def __init__(self, workflow: dict, object_info: dict):
        self.object_info = object_info
        self.problems: list[str] = []
        # (a node's inputs, socket name, the inner widget that fills it)
        self.shared: list[tuple[dict, str, _InnerWidget]] = []
        self.nodes: dict = {}
        for node in workflow.get("nodes") or []:
            if not isinstance(node, dict) or node.get("id") is None:
                continue
            node_id = node.get("id")
            if node_id in self.nodes:
                # A hand-edited or badly merged file. Keying by id would drop
                # one of them and report an exact rebuild of a smaller graph.
                self.problems.append(
                    f"two nodes in this editor graph share the id {node_id!r}"
                )
                continue
            self.nodes[node_id] = node
        self.links = _index_links(workflow)
        # `{name: [SetNode, ...]}`, so a `GetNode` can be resolved to whatever
        # feeds the `SetNode` it names. A list, not a single node: two SetNodes
        # under one name is a graph nobody can read unambiguously, and that is
        # a refusal rather than a first-wins guess.
        self.set_nodes: dict[str, list[dict]] = {}
        for node in self.nodes.values():
            if _node_class(node) != _SET_NODE:
                continue
            name = _constant_name(node)
            if name:
                self.set_nodes.setdefault(name, []).append(node)

    def _resolve(
        self, link_id, depth: int = 0, want_type=None
    ) -> list | _Literal | None:
        """``[node_id, slot]`` for a wire, chasing reroutes and bypasses.

        A wire straight from a ``PrimitiveNode`` is its value instead, as a
        :class:`_Literal` (:meth:`_primitive_value`).

        A muted node breaks the wire, which is what muting means; ComfyUI then
        refuses the prompt for a missing required input, exactly as it does for
        the same graph submitted from the editor.

        *want_type* is the type of the input the wire ends at, carried
        unchanged through every hop: a bypassed node on the way splices the
        input that type asks for.
        """
        if depth > _MAX_LINK_DEPTH:
            self.problems.append("a wire runs in a circle")
            return None
        origin = self.links.get(link_id)
        if origin is None:
            return None
        origin_id, origin_slot = origin
        node = self.nodes.get(origin_id)
        if node is None:
            return None
        mode = node.get("mode") or 0
        node_class = _node_class(node)
        if node_class == _PRIMITIVE_NODE and node_class not in self.object_info:
            return self._primitive_value(node, depth)
        if mode == _MODE_MUTED:
            return None
        if node_class == _GET_NODE:
            return self._chase_through_set_node(node, depth, want_type)
        if mode == _MODE_BYPASSED or node_class in UI_PASSTHROUGH_CLASSES:
            return self._chase_through(node, origin_slot, depth, want_type)
        if node_class not in self.object_info:
            self.problems.append(_no_class(node_class))
            return None
        return [str(origin_id), origin_slot]

    def _primitive_value(self, node: dict, depth: int) -> _Literal | None:
        """What a ``PrimitiveNode`` writes into the widget it is wired to.

        Its first widget value; a seed primitive's control after it is not
        sent. **Only a direct wire.** The editor fills the widgets the
        primitive's own links end at and follows nothing further, so behind a
        reroute, a bypassed node or a Get/Set pair the target would keep its
        own value. That is refused rather than second-guessed.
        """
        where = f"{_PRIMITIVE_NODE} (node {node.get('id')})"
        values = node.get("widgets_values")
        if depth:
            self.problems.append(
                f"{where} reaches a widget through a reroute or a bypassed "
                "node, and the editor only fills the widgets it is wired to "
                "directly"
            )
        elif (node.get("mode") or 0) in (_MODE_MUTED, _MODE_BYPASSED):
            self.problems.append(
                f"{where} is muted or bypassed, so which value its widgets "
                "get cannot be read"
            )
        elif not isinstance(values, list) or not values or values[0] is None:
            self.problems.append(f"{where} has no value to give")
        elif (
            (node.get("properties") or {}).get(_TEXT_REPLACEMENT)
            and isinstance(values[0], str)
            and "%" in values[0]
        ):
            self.problems.append(
                f"{where} has its value rewritten by the editor's text "
                "replacements (such as %date%) when queued, which PixlStash "
                "cannot do"
            )
        else:
            return _Literal(values[0], node.get("id"))
        return None

    def _literal_input(
        self, literal: _Literal, node: dict, name: str, type_field, where: str
    ):
        """A primitive's value for *name*, checked, or None when refused.

        The value wins over the stale copy in the node's own
        ``widgets_values``, because it is what the editor sends.
        """
        if _subgraph_prefix(literal.origin) != _subgraph_prefix(node.get("id")):
            # Into or out of a subgraph the editor fills a promoted widget,
            # and which one is sent is not something this reads.
            self.problems.append(
                f"{where} has its {name!r} fed by a {_PRIMITIVE_NODE} across a "
                "subgraph boundary, so which value is sent cannot be read"
            )
            return None
        holds = _TYPE_HOLDS.get(type_field) if isinstance(type_field, str) else None
        if holds is not None and not holds(literal.value):
            self.problems.append(
                f"{where} has {said_of(literal.value)} from a {_PRIMITIVE_NODE} where "
                f"its {name!r} input takes a {type_field}"
            )
            return None
        return _prompt_value(literal.value)

    def _chase_through(
        self, node: dict, origin_slot, depth: int, want_type=None
    ) -> list | None:
        """Follow a bypassed or rerouted node to whatever feeds its output.

        **Which input is passed through is ComfyUI's own rule**,
        :func:`~pixlstash.services.workflow_hash.bypass_input_slot`, shared
        with the topology key so the graph this builds and the key it files
        under cannot pick different wires. It weighs the output's type and the
        type of the input the wire ends at, so a sampler's MODEL input is never
        wired to a CLIP producer. A node that does not declare the slot being
        asked for is still refused rather than guessed at.
        """
        outputs = node.get("outputs") or []
        entry = (
            outputs[origin_slot]
            if isinstance(origin_slot, int) and 0 <= origin_slot < len(outputs)
            else None
        )
        wanted = entry.get("type") if isinstance(entry, dict) else None
        if not wanted:
            self.problems.append(
                f"node {node.get('id')} ({_node_class(node)!r}) is bypassed and "
                "does not say what its output carries"
            )
            return None
        through = bypass_input_slot(
            node, origin_slot, wanted if want_type is None else want_type
        )
        if through is None:
            return None
        candidate = (node.get("inputs") or [])[through]
        if not isinstance(candidate, dict) or candidate.get("link") is None:
            # ComfyUI picks the input first and then finds nothing behind it;
            # it does not go looking for another wire, and neither does this.
            return None
        return self._resolve(candidate["link"], depth + 1, want_type)

    def _chase_through_set_node(
        self, node: dict, depth: int, want_type=None
    ) -> list | None:
        """Follow a ``GetNode`` to whatever feeds the ``SetNode`` it names.

        A ``GetNode`` has no input of its own - it fetches a wire the editor
        filed under a name - so the ordinary chase finds nothing and the node
        downstream of it silently loses its input. Pairing is by that name,
        exactly as the editor pairs them, and anything that is not one name
        matching one ``SetNode`` with one wire into it is refused.
        """
        name = _constant_name(node)
        candidates = self.set_nodes.get(name or "", [])
        if not name or len(candidates) != 1:
            self.problems.append(
                f"node {node.get('id')} fetches {name!r}, which this editor "
                f"graph files under {len(candidates)} matching nodes"
            )
            return None
        wired = [
            entry
            for entry in candidates[0].get("inputs") or []
            if isinstance(entry, dict) and entry.get("link") is not None
        ]
        if len(wired) != 1:
            self.problems.append(
                f"the node filing {name!r} has {len(wired)} wires into it, so "
                "there is no one thing to fetch"
            )
            return None
        return self._resolve(wired[0]["link"], depth + 1, want_type)

    def _expand_dynamic(
        self, declared: list, index: int, name: str, options: dict, chosen, where: str
    ) -> bool:
        """Put the chosen option's inputs straight after its combo.

        That is where the editor's widgets for them sit, so the positional
        values that follow the combo's own are theirs.
        """
        if chosen is None:
            # Would match an option with no "key" and expand its inputs.
            self.problems.append(
                f"{where} has no value for its {name!r} choice, so which inputs "
                "come with it cannot be read"
            )
            return False
        nested = _dynamic_option_inputs(name, options, chosen)
        if nested is None:
            self.problems.append(
                f"{where} has {said_of(chosen)} for its {name!r}, which this ComfyUI's "
                "version of the node does not offer"
            )
            return False
        declared[index + 1 : index + 1] = nested
        return True

    def _control_slot_by_name(
        self, positional: list, at: int, name: str, type_field, options: dict, where
    ) -> int | None:
        """The slot of the control widget a seed gets by name: 1, 0, or None.

        **Checked, because it was inferred.** A file saved by a frontend
        without the name rule has the next widget's value here, and taking
        that as a control would shift every value after it. So the slot must
        hold a control value, or the node is refused as misaligned. A file that
        ends before the slot has nothing to check.
        """
        if not control_by_name(name, type_field, options):
            return 0
        if at < len(positional):
            value = positional[at]
            if not (isinstance(value, str) and value in _CONTROL_VALUES):
                self.problems.append(
                    f"{where} has {said_of(value)} where the editor keeps the control "
                    f"for its {name!r}, so its widget values do not line up "
                    "with the node this ComfyUI has"
                )
                return None
        return 1

    def _custom_combo_index(
        self, positional: list, consumed: int, inputs: dict, where
    ) -> int | None:
        """CustomCombo's queued ``index``, from the options after its choice.

        What the editor sends: the first option equal to the choice, or -1
        (``findIndex``). The saved ``index`` is not trusted, as the editor does
        not send it either. Anything but a number there and strings after it
        is a layout this does not know, and refused.
        """
        saved_index, *choices = positional[consumed:] or [None]
        if not (
            saved_index is None
            or (isinstance(saved_index, int) and not isinstance(saved_index, bool))
        ) or not all(isinstance(choice, str) for choice in choices):
            self.problems.append(
                f"{where} carries widget values the editor's options for it do "
                "not account for, so its widget values do not line up with the "
                "node this ComfyUI has"
            )
            return None
        chosen = inputs.get("choice")
        if not isinstance(chosen, str):
            # Wired in: the editor still reads its own widget's value.
            chosen = positional[0] if positional else None
        return choices.index(chosen) if chosen in choices else -1

    def _connected_inputs(self, node: dict) -> dict[str, object]:
        return {
            str(entry.get("name")): entry["link"]
            for entry in node.get("inputs") or []
            if isinstance(entry, dict) and entry.get("link") is not None
        }

    def _node_inputs(self, node: dict, node_class: str) -> dict | None:
        """The API ``inputs`` map for one node, or None when it cannot be read.

        **The values a node saved by name are read by name**, as the editor
        reads them: a widget the map does not hold takes its declared default,
        and a name this class does not declare is a widget of the editor's own
        or one the node has lost, and is not sent. Nothing can shift, so
        nothing has to be counted.

        **Without that map, both spellings of ``widgets_values`` are accounted
        for.** The list is positional, so an unexplained entry shifts every
        value after it; the dict is keyed by name and cannot shift, but a key
        this class does not declare, or a widget this class declares and the
        file does not carry, still means the file and ``/object_info`` disagree
        about the node - and a rebuild from a disagreement is not the rebuild it
        claims to be.
        """
        declared = list(_declared_inputs(self.object_info[node_class]))
        upload = _has_upload_button(declared)
        connected = self._connected_inputs(node)
        # The editor's own slot types, which is what ComfyUI hands a bypassed
        # node upstream when it picks the wire to splice.
        input_types = {
            str(entry.get("name")): entry.get("type")
            for entry in node.get("inputs") or []
            if isinstance(entry, dict)
        }
        widget_values = node.get("widgets_values")
        overrides = node.get(_WIDGET_OVERRIDES) or {}
        by_name = isinstance(widget_values, dict)
        positional = widget_values if isinstance(widget_values, list) else []
        named = node.get(_NAMED_VALUES)
        if by_name or not isinstance(named, dict):
            named = {}
        else:
            positional = []
        typed = {**named, **overrides}
        where = f"{node_class} (node {node.get('id')})"
        inputs: dict = {}
        consumed = 0
        widget_names: set[str] = set()
        undefaulted: list[str] = []
        # The choice whose left-behind controls may come next, as the prefix of
        # its own inputs.
        left_by = ""
        index = -1
        while index + 1 < len(declared):
            index += 1
            name, type_field, options, required = declared[index]
            # A name the node saved a value under is a widget, also of a type
            # only the editor knows (a colour list, an arrangement of layers).
            is_widget = _is_widget(type_field, options) or name in named
            if is_widget:
                widget_names.add(name)
            if left_by and is_widget:
                # Also before the option's own widgets: a node can gain one
                # after the file was saved, and it then meets these controls.
                if not _can_hold_a_control(type_field, options):
                    consumed = _past_left_controls(positional, consumed)
                if not name.startswith(left_by):
                    left_by = ""
            if name in connected:
                resolved = self._resolve(
                    connected[name], want_type=input_types.get(name)
                )
                if resolved is None and required:
                    # Muted, dangling, or a bypass that could not be chased.
                    # **Only a REQUIRED input is refused over this.** Muting a
                    # node to switch an optional branch off is an ordinary
                    # gesture and the editor submits that graph too, so
                    # refusing it would refuse a workflow that runs. A required
                    # input with nothing behind it is the other case: ComfyUI
                    # would take the graph and reject it, so saying so now is
                    # the same answer sooner and with the node named.
                    self.problems.append(
                        f"{where} has its {name!r} input wired to something "
                        "that does not run"
                    )
                elif isinstance(resolved, _Literal):
                    if not is_widget:
                        self.problems.append(
                            f"{where} has its {name!r} socket fed by a "
                            f"{_PRIMITIVE_NODE}, which only fills widgets"
                        )
                        return None
                    value = self._literal_input(resolved, node, name, type_field, where)
                    if value is None:
                        return None
                    inputs[name] = value
                elif resolved is not None:
                    inputs[name] = resolved
                # A widget input that has been wired up still holds its slot in
                # the array: the editor keeps the last typed value behind the
                # socket.
                if is_widget and not by_name:
                    consumed += 1 + _extra_widget_slots(type_field, options)
                    control = self._control_slot_by_name(
                        positional, consumed, name, type_field, options, where
                    )
                    if control is None:
                        return None
                    consumed += control
                if type_field == _DYNAMIC_COMBO:
                    # Which option is chosen decides which inputs follow, and
                    # a wire does not say.
                    self.problems.append(
                        f"{where} has its {name!r} choice wired in, so which "
                        "inputs come with it cannot be read"
                    )
                    return None
                continue
            if isinstance(type_field, str) and type_field in _RENDERED_WIDGET_TYPES:
                self.problems.append(
                    f"{where} gets its {name!r} from the ComfyUI editor when the "
                    "workflow is queued (a render of its 3D view, or a webcam "
                    "frame), which PixlStash cannot make"
                )
                return None
            if isinstance(type_field, str) and type_field in _UNSAVED_WIDGETS:
                inputs[name] = _prompt_value(list(_UNSAVED_WIDGETS[type_field]))
                continue
            if not is_widget:
                continue
            if by_name:
                if name in overrides:
                    inputs[name] = _prompt_value(overrides[name])
                elif name in widget_values:
                    inputs[name] = _prompt_value(widget_values[name])
                if type_field == _DYNAMIC_COMBO and not self._expand_dynamic(
                    declared, index, name, options, inputs.get(name), where
                ):
                    return None
                continue
            if name in typed or consumed < len(positional):
                # The slot is consumed either way; an instance's own value
                # replaces the default the definition keeps there, and stands
                # in for one the inner node's file is too old to carry.
                value = typed[name] if name in typed else positional[consumed]
                holds = (
                    _TYPE_HOLDS.get(type_field) if isinstance(type_field, str) else None
                )
                if holds is not None and not holds(value):
                    self.problems.append(
                        f"{where} has {said_of(value)} where its {name!r} input takes "
                        f"a {type_field}, so its widget values do not line up "
                        "with the node this ComfyUI has"
                    )
                    return None
                inputs[name] = _prompt_value(value)
            else:
                # Past the end of the file's values: a widget this ComfyUI's
                # node gained after the file was saved. ComfyUI loads such a
                # file by giving it its default, so that is what runs.
                default = _declared_default(type_field, options)
                if default is _NO_DEFAULT:
                    undefaulted.append(name)
                else:
                    inputs[name] = _prompt_value(default)
            consumed += 1 + _extra_widget_slots(type_field, options)
            control = self._control_slot_by_name(
                positional, consumed, name, type_field, options, where
            )
            if control is None:
                return None
            consumed += control
            if type_field == _DYNAMIC_COMBO:
                if not self._expand_dynamic(
                    declared, index, name, options, inputs.get(name), where
                ):
                    return None
                if _leaves_controls(options):
                    left_by = f"{name}."
            if type_field == _DYNAMIC_GROUP:
                count = inputs.pop(name)
                rows = _dynamic_group_inputs(name, options, count)
                if rows is None:
                    self.problems.append(
                        f"{where} has {said_of(count)} for the number of its "
                        f"{name!r}, which this ComfyUI's version of the node "
                        "does not allow"
                    )
                    return None
                declared[index + 1 : index + 1] = rows
        # **Every wire is sent, declared or not**, under the socket's own name:
        # that is what the editor does when it queues a graph, and it is how a
        # socket this class grows at run time reaches ComfyUI (a V3 autogrow
        # input's `values.a`, which `/object_info` declares only as `values`).
        # A wire dropped here is a run ComfyUI refuses over a missing input, or
        # one that quietly computes something else.
        declared_names = {name for name, _t, _o, _r in declared}
        for name, link in connected.items():
            if name in declared_names:
                continue
            resolved = self._resolve(link, want_type=input_types.get(name))
            if isinstance(resolved, _Literal):
                # The editor writes a primitive's value only into a widget the
                # node has, and a name `/object_info` does not declare has
                # none: it sends nothing for this socket.
                self.problems.append(
                    f"{where} has its {name!r} fed by a {_PRIMITIVE_NODE}, but "
                    "this ComfyUI's node has no such widget for it to fill"
                )
                return None
            if resolved is not None:
                inputs[name] = resolved
        # So is a value a subgraph holds for a plain socket of this node. A
        # widget was read above, unless this ComfyUI's node no longer has it.
        for entry in node.get("inputs") or []:
            name = entry.get("name") if isinstance(entry, dict) else None
            if name is None or entry.get("widget"):
                continue
            if name in overrides:
                inputs[name] = _prompt_value(overrides[name])
            elif _SHARED_WIDGET in entry:
                self.shared.append((inputs, name, entry[_SHARED_WIDGET]))
        if by_name:
            unknown = sorted(k for k in widget_values if k not in declared_names)
            missing = sorted(
                widget_names - set(widget_values) - set(connected) - set(overrides)
            )
            if unknown:
                self.problems.append(
                    f"{where} carries a widget value for "
                    + ", ".join(repr(k) for k in unknown)
                    + ", which this ComfyUI's version of the node does not have"
                )
            if missing:
                self.problems.append(
                    f"{where} has no value for "
                    + ", ".join(repr(k) for k in missing)
                    + ", which this ComfyUI's version of the node needs"
                )
            if unknown or missing:
                return None
            return inputs
        if node_class == _CUSTOM_COMBO:
            if named:
                # Laid out as the array has them, which is how they are read. By
                # the number in the name: a saved map may hold them in any order.
                options = (name for name in named if name.startswith("option"))
                choices = [named[n] for n in sorted(options, key=lambda n: (len(n), n))]
                positional = [named.get("choice"), named.get("index"), *choices]
                consumed = 1
            chosen_at = self._custom_combo_index(positional, consumed, inputs, where)
            if chosen_at is None:
                return None
            inputs["index"] = chosen_at
            consumed = len(positional)
        if left_by:
            consumed = _past_left_controls(positional, consumed)
        trailing = list(_EDITOR_WIDGETS.get(node_class, ()))
        if upload:
            trailing.append(_upload_value)
        for holds in trailing:
            if consumed >= len(positional):
                break
            if not holds(positional[consumed]):
                self.problems.append(
                    f"{where} has {said_of(positional[consumed])} where the editor keeps "
                    "a widget of its own, so its widget values do not line up "
                    "with the node this ComfyUI has"
                )
                return None
            consumed += 1
        if consumed < len(positional):
            # More values than this node has widgets: one was removed or
            # moved, and which one cannot be told.
            self.problems.append(
                f"{where} carries {len(positional)} widget values, and its "
                f"inputs account for {consumed}"
            )
            return None
        if undefaulted:
            self.problems.append(
                f"{where} has no value for "
                + ", ".join(repr(name) for name in undefaulted)
                + ", which this ComfyUI's version of the node needs and gives "
                "no default for"
            )
            return None
        return inputs

    def run(self) -> dict:
        prompt: dict = {}
        for node_id, node in self.nodes.items():
            node_class = _node_class(node)
            if node_class in _ANNOTATION_CLASSES:
                continue
            if (
                node_class in _VIRTUAL_PACK_CLASSES
                and node_class not in self.object_info
            ):
                continue
            if node_class == _PRIMITIVE_NODE and node_class not in self.object_info:
                # Its value travels with the wires `_resolve` reads.
                continue
            if (node.get("mode") or 0) in (_MODE_MUTED, _MODE_BYPASSED):
                continue
            if node_class in UI_PASSTHROUGH_CLASSES:
                continue
            if node_class not in self.object_info:
                self.problems.append(_no_class(node_class))
                continue
            inputs = self._node_inputs(node, node_class)
            if inputs is None:
                continue
            title = node.get("title")
            if not isinstance(title, str) or not title:
                title = self.object_info[node_class].get("display_name") or node_class
            prompt[str(node_id)] = {
                "inputs": inputs,
                "class_type": node_class,
                "_meta": {"title": title},
            }
        for inputs, name, widget in self.shared:
            source = (prompt.get(str(widget.node)) or {}).get("inputs", {})
            if widget.name in source:
                inputs[name] = source[widget.name]
        return prompt


def convert_ui_graph_to_api(workflow, object_info) -> tuple[dict | None, list[str]]:
    """Convert an editor graph to the API prompt, or say why it cannot be.

    Args:
        workflow: The editor graph - the ``workflow`` chunk of a picture, or a
            stored ``.json`` saved from the ComfyUI editor.
        object_info: ComfyUI's ``GET /object_info`` map. ``None`` is the honest
            "ComfyUI could not be asked", which is a refusal and not a licence
            to guess.

    Returns:
        ``(prompt, [])`` when the graph converted exactly, and
        ``(None, problems)`` otherwise, where each problem is one sentence
        naming what could not be read. An empty graph - every node an
        annotation, or no nodes at all - converts to nothing and is reported as
        a problem rather than as an empty prompt ComfyUI would refuse.
    """
    if not is_ui_graph(workflow):
        return None, ["this is not a ComfyUI editor graph"]
    if not isinstance(object_info, dict) or not object_info:
        return None, [NO_OBJECT_INFO]
    # Subgraphs are expanded first, into the ordinary editor graph the
    # converter reads (`_Inliner`); a definition missing from the file, or
    # values that cannot be matched to inputs, is refused by name.
    try:
        workflow, problems = inline_subgraphs(workflow)
        if problems:
            return None, problems
        converter = _Converter(workflow, object_info)
        prompt = converter.run()
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        # The graph came from an import or a picture from anywhere, and the map
        # from a ComfyUI with any node pack: a shape the walk does not expect is
        # a refusal like any other, never an error out of Run or a recipe read.
        # The traceback is what tells a malformed file from a bug in this walk.
        logger.warning(
            "[comfyui] Editor graph is malformed, so it is not converted: %s: %s "
            "(nodes: %s)",
            type(exc).__name__,
            exc,
            [
                (n.get("id"), n.get("type"))
                for n in workflow["nodes"][:20]
                if isinstance(n, dict)
            ],
            exc_info=True,
        )
        return None, ["this editor graph is malformed and cannot be read"]
    if converter.problems:
        # Deduplicated, because one missing node pack is one problem however
        # many nodes it accounts for, and the list is read by a person.
        seen: list[str] = []
        for problem in converter.problems:
            if problem not in seen:
                seen.append(problem)
        logger.info(
            "[comfyui] Editor graph could not be converted to an API prompt: %s",
            "; ".join(seen)[:2000],
        )
        return None, seen
    if not prompt:
        return None, ["this editor graph has no nodes that would run"]
    return prompt, []
