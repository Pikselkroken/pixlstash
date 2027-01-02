"""An MCP server: ``pixlstash-mcp`` / ``python -m pixlstash.mcp_server``.

Lets an agent search a PixlStash library and read its pictures, tags and
recipes over the Model Context Protocol (stdio transport, newline-delimited
JSON-RPC 2.0).

**It holds no authority of its own.** It is an HTTP client of a running
server, and every tool is a fixed request against an existing API route,
authenticated with the API token in ``PIXLSTASH_TOKEN``. Scope is therefore
enforced where it always is, by the auth middleware and the authz gate: a
token restricted to a set sees that set and nothing else, and a refusal comes
back to the agent as a tool error. By default every tool is a ``GET``; mint a
``READ`` token for it. The token is read from the environment rather than
argv, which other accounts on the machine can list.

``--allow-write`` adds the workflow tools: list and read workflows, hand a
workflow's graph out as a file, take an edited graph back (as a new workflow,
or saved over the one it came from as its next version), and preflight or
run a workflow. They are a fixed allowlist of routes that delete no workflow,
picture or recipe (a save over a workflow keeps the graph it replaces as a
version, of which a workflow keeps 50), plus one, ``run_workflow``, that
spends GPU time and makes pictures.
Every route they wrap is owner-only, so they need an unscoped (``ALL``)
token; the flag narrows what this server offers, never what the token can
do. ``export_workflow_graph`` and ``import_workflow_graph`` write and read a
file on this machine, the handoff to ComfyUI's own MCP server, which takes
workflows by path.

The protocol is implemented with the standard library rather than the ``mcp``
SDK: the stdio surface a tools-only server needs is four methods.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from importlib.metadata import PackageNotFoundError, version as package_version
from typing import Callable

from platformdirs import user_cache_dir, user_config_dir

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.atomic_write import write_json_atomic
from pixlstash.utils.workflow_ids import WORKFLOW_ID_PATTERN

logger = get_logger(__name__)

API_PREFIX = "/api/v1"
SERVER_NAME = "pixlstash"
DEFAULT_PORT = 9537
# `app.py`'s SERVER_CONFIG_PATH, spelled again rather than imported: importing
# `pixlstash.app` to read one integer would build the whole FastAPI app.
SERVER_CONFIG_PATH = os.path.join(user_config_dir(SERVER_NAME), "server-config.json")
# Written by the server beside its server-config.json at each start, naming the
# address this computer reaches it on. The config does not name it for the
# desktop window's own port, nor when PIXLSTASH_HOST or PIXLSTASH_PORT is set.
# The file keeps the name it had when only the desktop app wrote it.
SERVER_ADDRESS_FILE = "desktop-window.json"
# The newest protocol revision this server speaks. A client asking for a
# revision we know is answered with it; anything else gets ours.
PROTOCOL_VERSION = "2025-06-18"
# 2025-03-26 is deliberately absent: it mandates JSON-RPC batching, which
# ``serve`` refuses.
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", PROTOCOL_VERSION}
DEFAULT_LIMIT = 20
MAX_LIMIT = 200
TIMEOUT_SECONDS = 60
# How long run_workflow waits for its runs to end before it answers with
# whatever is still running, and the most a caller may ask it to wait. The
# server answers one message at a time, so a wait holds every other call on
# the connection behind it: two minutes at most, and get_workflow_run for a
# run that takes longer.
RUN_WAIT_SECONDS = 30
MAX_RUN_WAIT_SECONDS = 120
RUN_POLL_SECONDS = 1.0
# A wait shorter than this, zero included, still reads each run once and gives
# that first look this long; every later read ends with the wait.
RUN_FIRST_LOOK_SECONDS = 5.0
# ponytail: a real graph is 50-500 KB; this only stops a stray path at a huge file.
MAX_GRAPH_BYTES = 16 * 1024 * 1024

# Returned from `initialize`. Without it a client knows only six tool names and
# reaches for `ls` and `find` instead, which cannot see any of this: tags,
# scores, characters, sets, projects and recipes live in PixlStash's database,
# and the files on disk carry none of them.
INSTRUCTIONS = """\
PixlStash is this machine's picture library: the owner's images plus everything \
recorded about them. Use these tools to answer any question about the owner's \
pictures, tags, picture sets, characters, projects or how an image was \
generated.

Prefer them over the shell and the filesystem. Tags, scores, set and character \
membership, project grouping and ComfyUI recipes exist only in PixlStash's \
database - listing image files with ls or find cannot see any of it.

Do not read vault.db or hub.db with sqlite3, and do not query them through any \
other tool. It looks like a shortcut and it gives wrong answers:

- Some values are derived per request, not stored. A picture row carries a raw \
project_id that the API re-derives from project membership before returning \
it, so the stored column can name a project the picture is not really in. Set \
locking and the visible tag set are computed the same way.
- The schema is internal and moves with migrations; these tools are the \
contract, the tables are not.
- The file is live and single-writer while PixlStash runs. An outside reader \
is not part of that design and can see a half-written state.
- Reading the file bypasses the API token's scope, so it can expose parts of \
the library the owner did not share.

If a tool here cannot answer something, say so rather than going around it.

Where to start:
- "how many sets / characters / projects" -> list_sets, list_characters, \
list_projects.
- "pictures of X" or any question about content -> search_pictures, which \
matches meaning rather than filename.
- "pictures in that set / of that character" -> list_pictures with set_id, \
character_id or project_id from the list tools.
- One picture's tags and scores -> get_picture. To actually look at it -> \
view_picture.
- "how was this made" -> get_recipe. It names the workflow the picture is \
in (workflow_id, and a workflow_link to open it in PixlStash), whether its \
model forks into several sampler passes and which LoRAs feed each \
(lora_chain), and how many nodes of each class it runs (node_class_counts).
- "other pictures made with that workflow" -> list_pictures or count_pictures \
with its workflow_id.
- "what workflows do I have" -> list_picture_workflows: every workflow the \
visible pictures were made with, how many pictures each, and the LoRAs each \
variant loads."""

READ_ONLY_ENDING = """\
Everything is read-only; there is no tool here that changes the library. A \
refusal means the API token is scoped to part of the library, not that the \
data is missing."""

# Appended in --allow-write mode, in place of READ_ONLY_ENDING. Comfy MCP tool
# names are in parentheses so a rename there dates a word, not the procedure.
WRITE_INSTRUCTIONS = """\
Workflow tools. list_workflows and get_workflow read the owner's \
workflows. To change a workflow's graph, go round this loop:

1. export_workflow_graph writes the workflow's runnable graph (ComfyUI API \
format) to a file and returns its path.
2. Edit that file. If a ComfyUI MCP server is connected, use it to make the \
edit correct: ask it for a node's real inputs (nodes) and which models are on \
disk (search_models), or set widget values with it (set_workflow_slot).
3. Validate the edited file with the ComfyUI MCP server (validate_workflow) \
before importing. Do not store a graph that does not validate.
4. import_workflow_graph with the workflow_id it was exported from saves it \
over that workflow as its next version, and answers with the version. \
Without a workflow_id it stores a new workflow and answers with its \
workflow_id.
5. preflight_workflow with that id says whether it would run; then \
run_workflow runs it and says how each run ended. A failed run answers with \
the node that failed and why; one still going when the wait is over answers \
running, and get_workflow_run reads how it ended.

Run here, not with the ComfyUI MCP server's own run tool: that submits \
straight to ComfyUI, and its pictures never reach PixlStash. run_workflow \
imports what it makes into the library and ties it to the workflow.

Saving over a workflow keeps the graph it replaces: the workflow has \
versions, and the owner can go back to one in PixlStash. Pass read_version \
(the version export_workflow_graph answered with) so the answer can say \
whether a newer version was replaced. Two things the answer reports instead \
of doing: a graph that replaces a checkpoint this machine has is stored as a \
new workflow (new_workflow), and a LoRA attached to a person is left out of \
the stored graph (left_out), since who a picture is of belongs to a run or a \
recipe; run_workflow's add_loras names a person. A prompt or seed in a graph \
saved over a workflow is not stored (not_saved); a changed parameter is, and \
the answer lists it (parameters). A different prompt, \
seed, LoRA or value is not a graph edit: pass it to preflight_workflow and \
run_workflow instead of re-importing, or every tweak becomes a new graph.

These tools need a full-access token. A refusal from them means the token is \
read-only or scoped."""

# (path, params, method="GET", body=None) -> (status, content type, body). The
# one seam between the protocol and the network, so tests can route requests
# through a TestClient. A body is sent as JSON. Following a run also passes
# `deadline=` (a time.monotonic() value), past which the request ends in
# WaitOver.
Fetch = Callable[..., tuple[int, str, bytes]]

_PICTURE_ID = {"type": "integer", "description": "The picture's id."}
_LIMIT = {
    "type": "integer",
    "description": f"Maximum pictures to return (default {DEFAULT_LIMIT}, "
    f"at most {MAX_LIMIT}).",
}
_OFFSET = {"type": "integer", "description": "Pictures to skip, for paging."}
_TAGS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Only pictures carrying every one of these tags.",
}
_SET_ID = {
    "type": "integer",
    "description": "Only pictures in this picture set (see list_sets).",
}
_CHARACTER_ID = {
    "type": "integer",
    "description": "Only pictures of this character (see list_characters).",
}
_PROJECT_ID = {
    "type": "string",
    "description": "Only pictures in this project id (see list_projects), or "
    "'UNASSIGNED' for those in none.",
}
# `GET /pictures` and `/pictures/count` take it; `/pictures/search` does not,
# so search_pictures leaves it out rather than drop it without a word.
# A workflow id: `auto:<core and families digest>` or `manual:<uuid hex>`. The pattern is
# also the JSON-schema one, where `$` is the end; Python checks it with
# `fullmatch`, since there `$` also matches before a trailing newline.
_WORKFLOW_ID_RE = re.compile(WORKFLOW_ID_PATTERN)
_WORKFLOW_FILTER = {
    "type": "string",
    "pattern": WORKFLOW_ID_PATTERN,
    "description": "Only pictures made by this workflow: the workflow_id "
    "get_recipe reports.",
}
# A set's, character's or project's id, and the tool that lists each.
_ROW_ID_RE = re.compile("[1-9][0-9]*")
_FILTER_ID_TOOLS = {
    "set_id": "list_sets",
    "character_id": "list_characters",
    "project_id": "list_projects",
}
# The membership filters every picture listing shares.
_FILTERS = {
    "tags": _TAGS,
    "set_id": _SET_ID,
    "character_id": _CHARACTER_ID,
    "project_id": _PROJECT_ID,
    "limit": _LIMIT,
    "offset": _OFFSET,
}

READ_TOOLS = [
    {
        "name": "search_pictures",
        "description": "Semantic text search over the library, best match "
        "first: finds pictures by what they depict, not by filename. Returns "
        "picture metadata (id, description, score, dimensions, file_path...); "
        "call get_picture for a picture's tags.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for."},
                **_FILTERS,
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_pictures",
        "description": "List pictures, newest first, optionally narrowed to a "
        "set, character, project or tags. Returns picture metadata. Use this "
        "rather than listing image files: the library holds pictures the "
        "filesystem does not show as a collection.",
        "inputSchema": {
            "type": "object",
            "properties": {**_FILTERS, "workflow_id": _WORKFLOW_FILTER},
        },
    },
    {
        "name": "count_pictures",
        "description": "How many pictures match, without listing them. Answers "
        "'how many pictures are there' in one call, and takes the same set, "
        "character, project and tag filters as list_pictures.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **{
                    key: value
                    for key, value in _FILTERS.items()
                    if key not in ("limit", "offset")
                },
                "workflow_id": _WORKFLOW_FILTER,
            },
        },
    },
    {
        "name": "get_picture",
        "description": "Full metadata for one picture: tags, description, "
        "scores, dimensions and embedded file metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {"picture_id": _PICTURE_ID},
            "required": ["picture_id"],
        },
    },
    {
        "name": "view_picture",
        "description": "The picture itself, as a thumbnail image.",
        "inputSchema": {
            "type": "object",
            "properties": {"picture_id": _PICTURE_ID},
            "required": ["picture_id"],
        },
    },
    {
        "name": "list_tags",
        "description": "Every tag in the library with how many pictures carry "
        "it. Tags live in PixlStash's database, not in the image files.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_sets",
        "description": "Every picture set: the owner's named collections, with "
        "id, name and how many pictures each holds. Answers 'how many sets are "
        "there' and gives the set_id the picture tools filter by.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_characters",
        "description": "Every character: the recurring subjects the owner "
        "tracks, with id and name. Gives the character_id the picture tools "
        "filter by.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_projects",
        "description": "Every project: the owner's top-level groupings, with "
        "id and name. Gives the project_id the picture tools filter by.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_picture_workflows",
        "description": "The workflows the pictures you can see were made "
        "with, most pictures first: each workflow_id with its picture count, "
        "and per variant a count, an example_picture_id and the LoRAs its "
        "graph loads, in order along the model path. Read off the pictures' "
        "own files without asking ComfyUI, so whether the model forks into "
        "several sampler passes is not told apart here: get_recipe on the "
        "example_picture_id says. Pass a workflow_id to list_pictures or "
        "count_pictures for its pictures.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_recipe",
        "description": "How a picture was made, when it carries a ComfyUI "
        "recipe: prompt, seed, models, LoRAs and node classes with their "
        "counts. lora_chain says whether the model forks into several sampler "
        "passes and which LoRAs feed each. workflow_id names the workflow "
        "it is in; workflow_link is the path that opens that workflow in "
        "PixlStash, and edit_loras_link opens it with Edit LoRAs.",
        "inputSchema": {
            "type": "object",
            "properties": {"picture_id": _PICTURE_ID},
            "required": ["picture_id"],
        },
    },
]
for _entry in READ_TOOLS:
    # get_recipe pre-flights the recipe against the owner's ComfyUI, so it
    # reaches past the library even though it changes nothing.
    _entry["annotations"] = {
        "readOnlyHint": True,
        "openWorldHint": _entry["name"] == "get_recipe",
    }
del _entry

_WORKFLOW_ID = {
    "type": "string",
    "pattern": WORKFLOW_ID_PATTERN,
    "description": "The workflow's id (see list_workflows).",
}
# The run body is `RunRequest`'s; the route validates it. Only the fields an
# agent is likely to need are described, and extra fields are not invited:
# the route ignores a field it does not know, so a guessed one would be
# dropped without a word.
_RUN_SCHEMA = {
    "type": "object",
    "properties": {
        "workflow_id": _WORKFLOW_ID,
        "prompt": {"type": "string", "description": "Positive prompt override."},
        "negative": {"type": "string", "description": "Negative prompt override."},
        "enhance_prompt": {
            "type": "boolean",
            "description": "false runs without the workflow's prompt "
            "enhancer (a group's prompt.enhancer is true where it has one): "
            "the prompt reaches the encoder as written and the enhancer's "
            "model is not loaded. Omitted runs the workflow as it is.",
        },
        "blank_picture": {
            "type": "boolean",
            "description": "false runs without the blank picture a MiniMax H3 "
            "Image workflow feeds its conditioning (a group's "
            "prompt.blank_picture is true where it has one). Without it, "
            "different seeds draw more varied people. Omitted runs the "
            "workflow as it is.",
        },
        "sampler": {
            "type": "string",
            "enum": ["lcm", "euler"],
            "description": "euler samples a MiniMax H3 Image graph with a "
            "picture input with Euler instead of LCM (a group's "
            "prompt.sampler_choice is true where it applies). lcm, or left "
            "out, runs the workflow as it is.",
        },
        "lightning": {
            "type": "boolean",
            "description": "Turns the workflow's speed LoRA switch on or "
            "off for this run (a group's prompt.lightning is true where it "
            "has one, such as an 'Enable Lightning LoRA' boolean): on draws "
            "in a few steps. Omitted runs the switch as saved.",
        },
        "prompt_assist": {
            "type": "object",
            "description": "Curated photography text added after prompt "
            "(camera, light, skin and makeup, then the camera's closing "
            "sentence). Off unless sent: {} adds the defaults. Every group's "
            "prompt.assist lists the categories and options (the model "
            "family's own, else generic ones), and its "
            'parts say what was added. A choice is "none", {"id": '
            'option} or {"text": your own sentence}; a category left out '
            "takes its default. With it applied, the prompt enhancer is off "
            "unless enhance_prompt is true. Leave it out for a prompt that is "
            "not a photograph (a painting, a poster, a layout).",
            "properties": {
                "context": {"type": "string", "enum": ["photo", "sheet"]},
                "choices": {"type": "object"},
            },
        },
        "count": {"type": "integer", "description": "How many runs (default 1)."},
        "seed_mode": {"type": "string", "enum": ["new", "keep", "fixed"]},
        "seed": {"type": "integer", "description": "The seed, for seed_mode fixed."},
        "values": {
            "type": "array",
            "items": {"type": "object"},
            "description": "Other widget overrides, as get_workflow names them.",
        },
        "loras": {"type": "array", "items": {"type": "object"}},
        "add_loras": {
            "type": "array",
            "items": {"type": "object"},
            "description": "Shelf LoRAs to add for this run, each "
            "{sha256, strength_model}. A workflow runs without any LoRA "
            "attached to a person; this is how a run names who it is of.",
        },
        "destination": {
            "type": "object",
            "description": 'Where the new pictures are filed, e.g. {"set_id": 12}.',
        },
    },
    "required": ["workflow_id"],
}

WORKFLOW_TOOLS = [
    {
        "name": "list_workflows",
        "description": "The owner's workflows: id, name, variants and how "
        "many pictures each made. Hidden workflows and one-offs are only "
        "counted unless asked for. get_workflow has one workflow's detail.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_hidden": {"type": "boolean"},
                "include_one_offs": {"type": "boolean"},
            },
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "get_workflow",
        "description": "One workflow: its variants, its default recipe, and "
        "each featured parameter's starting value with where it came from.",
        "inputSchema": {
            "type": "object",
            "properties": {"workflow_id": _WORKFLOW_ID},
            "required": ["workflow_id"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "export_workflow_graph",
        "description": "Write a workflow's runnable graph (ComfyUI API "
        "format, as Open in ComfyUI opens it: the graph Run would submit, "
        "with the workflow's default recipe applied and every seed input "
        "filled, credentials blanked) to a JSON file on this machine and return the path, not the graph. Changes nothing in "
        "PixlStash, but it does write a file: to out_path if given, "
        "overwriting what is there, else to PixlStash's cache folder, where "
        "exporting the same workflow again replaces the last export. Hand "
        "that path to a ComfyUI MCP server to inspect, edit or validate it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow_id": _WORKFLOW_ID,
                "out_path": {
                    "type": "string",
                    "description": "Where to write the file (optional).",
                },
            },
            "required": ["workflow_id"],
        },
        # Writes, and may overwrite, a file on this machine: a client must
        # not auto-approve it as a read.
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "import_workflow_graph",
        "description": "Store a ComfyUI workflow in PixlStash, from a file "
        "path or an inline object. Validate it first if a ComfyUI MCP server "
        "is connected. With `workflow_id`, the graph (API format) is saved "
        "over that workflow as its next version: the workflow keeps its "
        "name, pictures and recipes, the graph it replaces is kept as the "
        "version before, and the answer carries the version. Without it, "
        "it stores a new manual workflow named after `name` (API or UI "
        "format) and the answer carries its workflow_id; a graph already in "
        "the library (the same nodes, values and links, whatever the layout) "
        "is refused with 409 naming the workflow_id and name it is there as.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow_id": {
                    **_WORKFLOW_ID,
                    "description": "The workflow to save the graph over, as "
                    "its next version. Leave out to store a new workflow.",
                },
                "read_version": {
                    "type": ["integer", "null"],
                    "description": "With workflow_id: the `version` "
                    "export_workflow_graph answered with.",
                },
                "name": {
                    "type": "string",
                    "description": "What to call the workflow, e.g. 'Portrait "
                    "+ upscale.json'. Needed for a new workflow.",
                },
                "path": {
                    "type": "string",
                    "description": "The JSON file to read. Give this or workflow.",
                },
                "workflow": {
                    "type": "object",
                    "description": "The graph itself. Give this or path.",
                },
            },
        },
        # Adds a workflow, or a version of one: what it replaces is kept, but
        # the workflow then runs another graph, so a client should ask.
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "preflight_workflow",
        "description": "Whether run_workflow would run this workflow, submitting "
        "nothing: {ok, runs, groups}, each group with the reasons it would "
        "not run (missing_nodes, missing_models, pack_outdated, "
        "models_downloading, comfyui_unreachable...). Call "
        "it before run_workflow.",
        "inputSchema": _RUN_SCHEMA,
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "run_workflow",
        "description": "Run a workflow on the owner's ComfyUI. Spends GPU "
        "time and makes new pictures, which PixlStash imports into the "
        "library tied to the workflow, filed per destination. prompt, seed, "
        "loras and values override the workflow for this run only. Call "
        "preflight_workflow first. Waits up to wait_seconds for the runs to "
        "end, and each entry of prompts says how its run stands: completed "
        "with the picture_ids it added (none when every output was already "
        "in the library), failed with a message naming the node that "
        "failed and why (stopped true for a run that was interrupted), or "
        "running or waiting (held by PixlStash until the GPU has room, with a "
        "run_id and no prompt_id yet), which get_workflow_run reads later. A "
        "call whose every run "
        "failed is an error carrying that message.",
        "inputSchema": {
            **_RUN_SCHEMA,
            "properties": {
                **_RUN_SCHEMA["properties"],
                "wait_seconds": {
                    "type": "number",
                    "description": "How long to wait for the runs to end "
                    f"(default {RUN_WAIT_SECONDS}, at most "
                    f"{MAX_RUN_WAIT_SECONDS}). 0 answers once PixlStash has "
                    "accepted the runs, without waiting for them to end.",
                },
            },
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "get_workflow_run",
        "description": "How one run stands, by the prompt_id or run_id "
        "run_workflow answered with (a run waiting for the GPU has only a "
        "run_id): {status, message, stopped, picture_ids}, status waiting, "
        "running, completed or failed. Kept for recent runs only.",
        "inputSchema": {
            "type": "object",
            "properties": {"prompt_id": {"type": "string"}},
            "required": ["prompt_id"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: urllib would copy the Bearer header to any host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_opener(
    context: ssl.SSLContext | None = None,
) -> urllib.request.OpenerDirector:
    """An opener that reaches the named URL and nothing else.

    The token goes to the URL the owner named and nowhere else, which takes two
    handlers rather than one. Refusing redirects is the obvious half; the empty
    ``ProxyHandler`` is the other, because urllib's default one reads
    ``http_proxy`` from the environment and does not bypass loopback (it
    consults ``no_proxy`` only), so a proxy set for the shell would receive the
    Authorization header.
    """
    handlers: list = [_NoRedirect, urllib.request.ProxyHandler({})]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers)


class ToolError(Exception):
    """A tool call that failed in a way the agent should be told about."""


class NotFoundError(ToolError):
    """PixlStash answered 404: an answer, where any other failure may pass."""


class WaitOver(ToolError):
    """The caller's own deadline, not PixlStash, ended the request."""


def unreachable_message(base: str, reason) -> str:
    """Why nothing answered, in terms the owner can act on.

    "Connection refused" on its own sends people hunting for a crashed server.
    The desktop app's address is read from the file it writes at start-up, so
    a refusal there means the app is not running, or is a version that does
    not write the file yet.
    """
    if isinstance(reason, ssl.SSLError):
        # urllib wraps the handshake in URLError, so this is where a TLS
        # failure lands - not in an `except ssl.SSLError` around the request.
        return (
            f"Could not establish a secure connection to {base}: {reason}. "
            "PixlStash generates its own certificate, so no system trust store "
            "contains it. --server-config points at the server-config.json "
            "naming that certificate; the desktop app keeps its own copy of "
            "that file, separate from the platform default."
        )
    if not isinstance(reason, ConnectionRefusedError):
        return f"Could not reach PixlStash at {base}: {reason}"
    return (
        f"Nothing is listening on {base}. Start PixlStash, or the desktop app, "
        "and try again. If PixlStash runs somewhere else, point this server at "
        "it with --url or PIXLSTASH_URL."
    )


def http_fetch(
    base_url: str, token: str, context: ssl.SSLContext | None = None
) -> Fetch:
    """Return a :data:`Fetch` that calls *base_url* with *token* as Bearer."""
    base = base_url.rstrip("/")
    opener = _build_opener(context)

    def fetch(
        path: str,
        params: dict,
        method: str = "GET",
        body: object = None,
        *,
        deadline: float | None = None,
    ) -> tuple[int, str, bytes]:
        query = urllib.parse.urlencode(params, doseq=True)
        url = f"{base}{API_PREFIX}{path}" + (f"?{query}" if query else "")
        headers = {"Authorization": f"Bearer {token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        timeout = TIMEOUT_SECONDS
        # Whether running out of time means the caller's wait is over rather
        # than that PixlStash is not answering.
        cut_by_wait = False
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise WaitOver(f"The wait was over before {path} was asked.")
            cut_by_wait = left < timeout
            timeout = min(timeout, left)
        try:
            try:
                with opener.open(request, timeout=timeout) as response:
                    return (
                        response.status,
                        response.headers.get("Content-Type", ""),
                        response.read(),
                    )
            except urllib.error.HTTPError as exc:
                # An error's body is read here, inside the outer try, so a
                # timeout while reading it is handled like any other below.
                logger.warning("[mcp] %s answered %s", path, exc.code)
                return exc.code, exc.headers.get("Content-Type", ""), exc.read()
        except urllib.error.URLError as exc:
            # A connect the timeout ends arrives wrapped, its reason the
            # TimeoutError: when the wait set that timeout, the wait is over.
            if cut_by_wait and isinstance(exc.reason, TimeoutError):
                logger.info("[mcp] The wait was over while connecting for %s", path)
                raise WaitOver(
                    f"The wait was over before PixlStash answered {path}."
                ) from exc
            logger.warning("[mcp] Could not reach %s%s: %s", base, path, exc)
            raise ToolError(unreachable_message(base, exc.reason)) from exc
        except http.client.RemoteDisconnected as exc:
            # The server accepted the connection and then hung up without
            # speaking HTTP. On this port that means one thing far more often
            # than any other: it is serving TLS and we knocked in plain text.
            logger.warning("[mcp] %s closed the connection on %s", base, path)
            raise ToolError(
                f"{base} accepted the connection and closed it without "
                "answering. That is what a TLS listener does when it is sent "
                "plain HTTP, so PixlStash is probably serving https on this "
                "port. Check `require_ssl` in its server-config.json, and "
                "point this server at that file with --server-config."
            ) from exc
        except TimeoutError as exc:
            # Only the *send* is wrapped in URLError; a read timeout arrives
            # bare. The first search loads the text encoder, which is the call
            # most likely to sit here.
            if cut_by_wait:
                logger.info("[mcp] The wait was over while reading %s", path)
                raise WaitOver(
                    f"The wait was over before PixlStash answered {path}."
                ) from exc
            logger.warning("[mcp] %s timed out after %ss", path, TIMEOUT_SECONDS)
            message = f"PixlStash did not answer {path} within {TIMEOUT_SECONDS}s."
            if method != "GET" and path != "/workflows/run/preflight":
                # The request was sent and only its answer is missing, so a
                # blind retry could run a workflow twice. A preflight is a
                # POST that changes nothing.
                message += (
                    " It may still have carried the request out. Look for its "
                    "result, or ask the owner, before sending it again."
                )
            raise ToolError(message) from exc

    return fetch


def _picture_id(arguments: dict) -> int:
    """The picture id as an int, so no argument can reshape the request path."""
    value = arguments.get("picture_id")
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ToolError("picture_id must be an integer")
    try:
        return int(value)
    except ValueError as exc:
        raise ToolError("picture_id must be an integer") from exc


def _workflow_id(arguments: dict) -> str:
    """The workflow id argument, checked so no value can reshape a request."""
    value = arguments.get("workflow_id")
    if not isinstance(value, str) or not _WORKFLOW_ID_RE.fullmatch(value):
        raise ToolError(
            "workflow_id must be a workflow id: auto:<64 hex> or 32 hex "
            "(see list_workflows)"
        )
    return value


def _quoted_id(arguments: dict) -> str:
    """The workflow id, percent-encoded for a path segment."""
    return urllib.parse.quote(_workflow_id(arguments), safe="")


def _graph_dir() -> str:
    return os.path.join(user_cache_dir(SERVER_NAME), "mcp", "graphs")


def _write_graph(out_path: str | None, workflow_id: str, document: dict) -> str:
    """Write *document* as JSON and return the absolute path it went to."""
    if out_path is None:
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", workflow_id)
        out_path = os.path.join(_graph_dir(), f"{safe}.json")
    path = os.path.abspath(os.path.expanduser(out_path))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=1)
    except OSError as exc:
        logger.warning("[mcp] Could not write graph to %s: %s", path, exc)
        raise ToolError(f"Could not write {path}: {exc}") from exc
    return path


def _read_graph(in_path: str) -> dict:
    """The JSON object in *in_path*; a ToolError saying why if it is not one."""
    path = os.path.abspath(os.path.expanduser(in_path))
    try:
        size = os.path.getsize(path)
        if size > MAX_GRAPH_BYTES:
            raise ToolError(
                f"{path} is {size} bytes; a workflow file may be at most "
                f"{MAX_GRAPH_BYTES}."
            )
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except OSError as exc:
        logger.warning("[mcp] Could not read graph %s: %s", path, exc)
        raise ToolError(f"Could not read {path}: {exc}") from exc
    except ValueError as exc:
        logger.warning("[mcp] Graph %s is not JSON: %s", path, exc)
        raise ToolError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ToolError(
            f"{path} holds a JSON {type(document).__name__}, not a workflow object"
        )
    return document


def _filter_id(key: str, value: object) -> str:
    """The id a picture filter names, refused with a ToolError if it is not one.

    The routes drop a set id they cannot read, and in places a character or
    project id too, and then answer for the whole library: a wrong answer that
    looks like the right one. A name in place of the id is the usual case.
    """
    text = str(value)
    # The routes know this word for a character and a project, not for a set.
    unassigned = key != "set_id"
    if _ROW_ID_RE.fullmatch(text) or (unassigned and text == "UNASSIGNED"):
        return text
    raise ToolError(
        f"{key} must be an id from {_FILTER_ID_TOOLS[key]}"
        f"{' or UNASSIGNED' if unassigned else ''}, not {value!r}. "
        "Leave it out to not filter by it."
    )


def _paging(arguments: dict) -> dict:
    try:
        limit = int(arguments.get("limit") or DEFAULT_LIMIT)
        offset = int(arguments.get("offset") or 0)
    except (TypeError, ValueError) as exc:
        raise ToolError("limit and offset must be integers") from exc
    params = {"limit": max(1, min(limit, MAX_LIMIT)), "offset": max(0, offset)}
    tags = arguments.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise ToolError("tags must be a list of strings")
    if tags:
        params["tag"] = tags
    # Membership filters. `GET /pictures` already takes all three, and a
    # scoped token still only sees what its scope allows: these narrow the
    # listing, they never widen it.
    for key in _FILTER_ID_TOOLS:
        if arguments.get(key) is not None:
            params[key] = _filter_id(key, arguments[key])
    # A query parameter, not a path segment, so it cannot reshape the request.
    if arguments.get("workflow_id") is not None:
        params["workflow"] = _workflow_id(arguments)
    return params


def _workflow_links(recipe: object) -> object:
    """*recipe* with the app paths that open its workflow, when it has one.

    Paths, not URLs: the desktop app serves its own window on a port that
    changes every launch, so no host this server knows is the one the owner
    has open.
    """
    if not isinstance(recipe, dict) or not isinstance(recipe.get("workflow_id"), str):
        return recipe
    link = "/workflows?workflow=" + urllib.parse.quote(recipe["workflow_id"], safe="")
    recipe["workflow_link"] = link
    if recipe.get("lora_slots"):
        recipe["edit_loras_link"] = link + "&edit=loras"
    return recipe


def _get(fetch: Fetch, path: str, params: dict | None = None) -> tuple[str, bytes]:
    return _checked(*fetch(path, params or {}))


def _send(fetch: Fetch, method: str, path: str, body: dict) -> bytes:
    return _checked(*fetch(path, {}, method, body))[1]


def _checked(status: int, content_type: str, body: bytes) -> tuple[str, bytes]:
    if status not in (200, 201):
        try:
            detail = json.loads(body).get("detail", "")
            if isinstance(detail, dict):
                # A structured refusal (an import already in the library) is
                # handed on whole, so the agent reads the ids it names.
                detail = json.dumps(detail)
        except (ValueError, AttributeError):
            detail = body[:200].decode("utf-8", "replace")
        if status == 401:
            # The token is read once, at start-up: a client that changed
            # PIXLSTASH_TOKEN is still talking through the old one.
            raise ToolError(
                f"PixlStash rejected the API token (401: {detail}): it is "
                "mistyped, revoked, or for another PixlStash. This server reads "
                "PIXLSTASH_TOKEN only when it starts, so after changing the "
                "token, restart or reconnect this MCP server in the client."
            )
        kind = NotFoundError if status == 404 else ToolError
        raise kind(f"PixlStash answered {status}: {detail}")
    return content_type, body


def tools_for(allow_write: bool) -> list[dict]:
    return READ_TOOLS + WORKFLOW_TOOLS if allow_write else READ_TOOLS


def _json_content(body: bytes) -> list[dict]:
    return [{"type": "text", "text": json.dumps(json.loads(body), indent=1)}]


def call_tool(
    fetch: Fetch, name: str, arguments: dict, allow_write: bool = False
) -> list[dict]:
    """Run one tool and return its MCP content blocks; raise ToolError on failure."""
    if allow_write:
        content = _call_workflow_tool(fetch, name, arguments)
        if content is not None:
            return content
    if name == "search_pictures":
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query must be a non-empty string")
        if arguments.get("workflow_id") is not None:
            raise ToolError(
                "search_pictures cannot filter by workflow_id; use list_pictures"
            )
        params = {"query": query, **_paging(arguments)}
        return _json_content(_get(fetch, "/pictures/search", params)[1])
    if name == "list_pictures":
        params = {"sort": "DATE", "descending": "true", **_paging(arguments)}
        return _json_content(_get(fetch, "/pictures", params)[1])
    if name == "get_picture":
        path = f"/pictures/{_picture_id(arguments)}/metadata"
        return _json_content(_get(fetch, path)[1])
    if name == "view_picture":
        path = f"/pictures/thumbnails/{_picture_id(arguments)}.webp"
        content_type, body = _get(fetch, path)
        return [
            {
                "type": "image",
                "data": base64.b64encode(body).decode("ascii"),
                "mimeType": content_type.split(";")[0] or "image/webp",
            }
        ]
    if name == "count_pictures":
        # The paging keys are dropped from the schema but _paging still builds
        # the filter params; the route ignores limit and offset.
        return _json_content(_get(fetch, "/pictures/count", _paging(arguments))[1])
    if name == "list_tags":
        return _json_content(_get(fetch, "/tags")[1])
    if name == "list_sets":
        return _json_content(_get(fetch, "/picture_sets")[1])
    if name == "list_characters":
        return _json_content(_get(fetch, "/characters")[1])
    if name == "list_projects":
        return _json_content(_get(fetch, "/projects")[1])
    if name == "list_picture_workflows":
        return _json_content(_get(fetch, "/pictures/workflows")[1])
    if name == "get_recipe":
        path = f"/comfyui/pictures/{_picture_id(arguments)}/recipe"
        recipe = _workflow_links(json.loads(_get(fetch, path)[1]))
        return [{"type": "text", "text": json.dumps(recipe, indent=1)}]
    raise ToolError(f"Unknown tool: {name}")


def _call_workflow_tool(fetch: Fetch, name: str, arguments: dict) -> list[dict] | None:
    """The --allow-write tools; ``None`` for a name that is not one of them.

    Only what shapes the path is checked here. Everything else goes to the
    route as sent, whose own model validates it and whose 422 reaches the agent.
    """
    if name == "list_workflows":
        params = {
            key: "true"
            for key in ("include_hidden", "include_one_offs")
            if arguments.get(key) is True
        }
        return _json_content(_get(fetch, "/workflows", params)[1])
    if name == "get_workflow":
        return _json_content(_get(fetch, f"/workflows/{_quoted_id(arguments)}")[1])
    if name == "export_workflow_graph":
        out_path = arguments.get("out_path")
        if out_path is not None and (not isinstance(out_path, str) or not out_path):
            raise ToolError("out_path must be a non-empty string")
        workflow_id = _quoted_id(arguments)
        # Every stage left in: the edited graph may be saved back over the
        # workflow, and a stage cut out of it could not be switched on again.
        graph = json.loads(
            _get(fetch, f"/workflows/{workflow_id}/graph", {"all_stages": "true"})[1]
        )
        workflow = graph.get("workflow") if isinstance(graph, dict) else None
        if not isinstance(workflow, dict):
            raise ToolError("PixlStash answered with no workflow graph")
        summary = {
            "path": _write_graph(out_path, arguments["workflow_id"], workflow),
            "format": "api",
            "nodes": len(workflow),
            "name": graph.get("name"),
            "source": graph.get("source"),
            # Forgotten models mean the graph will not run as written, so say
            # so here rather than leave the agent to find out from a validator.
            # `seedless` is always false since the route fills every seed; it
            # is kept so an older server's answer still reads the same.
            "seedless": graph.get("seedless", False),
            "forgotten_models": graph.get("forgotten", 0),
            # What import_workflow_graph takes back as read_version when the
            # edited graph is saved over this workflow.
            "version": graph.get("version"),
        }
        return [{"type": "text", "text": json.dumps(summary, indent=1)}]
    if name == "import_workflow_graph":
        path, workflow = arguments.get("path"), arguments.get("workflow")
        if (path is None) == (workflow is None):
            raise ToolError("give exactly one of path or workflow")
        if path is not None:
            if not isinstance(path, str) or not path:
                raise ToolError("path must be a non-empty string")
            workflow = _read_graph(path)
        if arguments.get("workflow_id") is not None:
            # Saved over that workflow, as its next version.
            body = {"workflow": workflow, "source": "mcp"}
            if "read_version" in arguments:
                body["read_version"] = arguments["read_version"]
            if arguments.get("name"):
                body["name"] = arguments["name"]
            return _json_content(
                _send(fetch, "PUT", f"/workflows/{_quoted_id(arguments)}/graph", body)
            )
        if not arguments.get("name"):
            raise ToolError("a new workflow needs a name")
        body = {"name": arguments.get("name"), "workflow": workflow}
        return _json_content(_send(fetch, "POST", "/comfyui/workflows/import", body))
    if name == "preflight_workflow":
        return _json_content(
            _send(fetch, "POST", "/workflows/run/preflight", arguments)
        )
    if name == "run_workflow":
        wait = arguments.get("wait_seconds", RUN_WAIT_SECONDS)
        # `not wait >= 0` rather than `wait < 0`: NaN is neither, and a NaN
        # deadline would never pass.
        if (
            isinstance(wait, bool)
            or not isinstance(wait, (int, float))
            or not wait >= 0
        ):
            raise ToolError("wait_seconds must be a number of seconds, 0 or more")
        # Not the route's field: it would be dropped there without a word.
        body = {key: value for key, value in arguments.items() if key != "wait_seconds"}
        answer = json.loads(_send(fetch, "POST", "/workflows/run", body))
        _follow_runs(fetch, answer, min(wait, MAX_RUN_WAIT_SECONDS))
        return [{"type": "text", "text": json.dumps(answer, indent=1)}]
    if name == "get_workflow_run":
        return _json_content(_get(fetch, _run_path(arguments.get("prompt_id")))[1])
    return None


def _run_path(prompt_id) -> str:
    if not isinstance(prompt_id, str) or not prompt_id:
        raise ToolError("prompt_id must be a non-empty string")
    return f"/workflows/runs/{urllib.parse.quote(prompt_id, safe='')}"


def _follow_runs(fetch: Fetch, answer, wait_seconds: float) -> None:
    """Write how each run *answer* queued stands onto its ``prompts`` entry.

    Polls until every run has ended or *wait_seconds* is up, so a run that
    fails in its first seconds (a model ComfyUI cannot load, a node that
    raises) is answered with its reason rather than with "queued". Raises
    ``ToolError`` with the reasons when every run failed.

    Every read is held to what is left of the wait, so a slow or silent
    PixlStash cannot keep the answer past it; a run not heard from by then
    keeps what it last showed. Only the first look at each run is given
    ``RUN_FIRST_LOOK_SECONDS`` when the wait is shorter.
    """
    prompts = answer.get("prompts") if isinstance(answer, dict) else None
    # A run held for the GPU has no prompt id yet; its run id names it.
    entries = [
        entry
        for entry in prompts or []
        if isinstance(entry, dict) and (entry.get("prompt_id") or entry.get("run_id"))
    ]
    pending = list(entries)
    started = time.monotonic()
    deadline = started + wait_seconds
    reads_end = max(deadline, started + RUN_FIRST_LOOK_SECONDS)
    while pending:
        for entry in list(pending):
            try:
                path = _run_path(entry.get("run_id") or entry["prompt_id"])
                outcome = json.loads(_checked(*fetch(path, {}, deadline=reads_end))[1])
            except WaitOver as exc:
                # The wait ended this read, not PixlStash: not hearing back in
                # time says nothing about the runs, so none is marked unknown.
                logger.info("[mcp] Stopped following %d run(s): %s", len(pending), exc)
                pending.clear()
                break
            except ToolError as exc:
                # The run is queued all the same; only its ending is unread.
                entry.update(status="unknown", message=str(exc))
                if isinstance(exc, NotFoundError):
                    # Not on record (an older PixlStash, or one restarted
                    # since): asking again will not change the answer.
                    pending.remove(entry)
                # Anything else may be a blip, so the run is asked about
                # again until the wait is over.
                continue
            for key in ("status", "message", "stopped", "picture_ids"):
                entry[key] = outcome.get(key)
            if outcome.get("prompt_id"):
                entry["prompt_id"] = outcome["prompt_id"]
            # Waiting for the GPU is not an ending either.
            if outcome.get("status") not in ("running", "waiting"):
                pending.remove(entry)
        if not pending or time.monotonic() >= deadline:
            break
        reads_end = deadline
        # Never past the deadline: the wait asked for is the wait given.
        time.sleep(min(RUN_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    if entries and all(entry.get("status") == "failed" for entry in entries):
        reasons = dict.fromkeys(str(entry.get("message")) for entry in entries)
        raise ToolError("The run failed: " + "; ".join(reasons))


def handle_message(
    fetch: Fetch, message: dict, allow_write: bool = False
) -> dict | None:
    """Answer one JSON-RPC message; ``None`` for a notification."""
    method = message.get("method")
    msg_id = message.get("id")
    if msg_id is None:
        return None  # A notification, or a reply to nothing.
    if method is None:
        # An id with no method is a client response to a request this server
        # never makes, or an invalid request. Either way it needs an answer,
        # or the client waits on that id until its own timeout.
        return _error(msg_id, -32600, "Invalid Request: no method")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(msg_id, -32602, "params must be an object")
    if method == "initialize":
        requested = params.get("protocolVersion")
        result = {
            "protocolVersion": requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": _version()},
            "instructions": INSTRUCTIONS
            + "\n\n"
            + (WRITE_INSTRUCTIONS if allow_write else READ_ONLY_ENDING),
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tools_for(allow_write)}
    elif method == "tools/call":
        try:
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise ToolError("arguments must be an object")
            content = call_tool(fetch, params.get("name"), arguments, allow_write)
            result = {"content": content, "isError": False}
        except ToolError as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        except Exception as exc:
            # One bad answer (a non-JSON body, a timeout) must not end the
            # session: the agent is told, and the loop keeps serving.
            logger.exception("[mcp] Tool %r failed", params.get("name"))
            result = {
                "content": [{"type": "text", "text": f"Tool failed: {exc}"}],
                "isError": True,
            }
    else:
        return _error(msg_id, -32601, f"Method not found: {method}")
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def serve(fetch: Fetch, stdin=None, stdout=None, allow_write: bool = False) -> None:
    """Read JSON-RPC lines from *stdin* until EOF, writing answers to *stdout*."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError as exc:
            logger.warning("[mcp] Unparseable message %r: %s", line[:200], exc)
            reply = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        else:
            # ponytail: batches (2025-03-26 only) are refused, not unpacked.
            reply = (
                handle_message(fetch, message, allow_write)
                if isinstance(message, dict)
                else _error(None, -32600, "Invalid Request: expected one object")
            )
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()


def _version() -> str:
    try:
        return package_version("pixlstash")
    except PackageNotFoundError:
        logger.warning("[mcp] pixlstash is not installed; reporting version unknown")
        return "unknown"


def read_server_config(path: str | None = None) -> dict:
    """The server's own ``server-config.json``, or ``{}`` if it cannot be read.

    Which file this is decides everything below, and there is more than one on
    a machine: a pip install uses the platform config dir, while the desktop
    app keeps its own beside its Electron user data. Getting this wrong reads
    somebody else's port and scheme, so the desktop shim passes its path
    explicitly rather than letting us guess.
    """
    path = server_config_path(path)
    try:
        with open(path, encoding="utf-8") as handle:
            config = json.load(handle)
        if not isinstance(config, dict):
            raise ValueError(f"expected an object, got {type(config).__name__}")
        return config
    except (OSError, ValueError) as exc:
        logger.warning("[mcp] Could not read %s (%s); using defaults", path, exc)
        return {}


def server_config_path(path: str | None = None) -> str:
    """Which ``server-config.json`` to read: *path*, the environment, the default."""
    return path or os.environ.get("PIXLSTASH_SERVER_CONFIG") or SERVER_CONFIG_PATH


def _server_address_path(config_path: str) -> str:
    return os.path.join(
        os.path.dirname(os.path.abspath(config_path)), SERVER_ADDRESS_FILE
    )


def record_server_address(config_path: str, url: str) -> None:
    """Write the address the server is reached on beside *config_path*.

    The server calls this at start-up. A failure is logged and the server
    still starts: only ``pixlstash-mcp`` reads the file.
    """
    path = _server_address_path(config_path)
    try:
        write_json_atomic(path, {"url": url})
    except OSError as exc:
        logger.warning(
            "[mcp] Could not write %s (%s); pixlstash-mcp may not find the "
            "server at %s",
            path,
            exc,
            url,
        )


def recorded_server_url(config_path: str) -> str | None:
    """The address the server recorded beside *config_path*, if any.

    No file is the usual case before a first start and is not logged. A
    damaged file is logged and ignored, as an unreadable config is.
    """
    path = _server_address_path(config_path)
    try:
        with open(path, encoding="utf-8") as handle:
            recorded = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("[mcp] Could not read %s (%s); ignoring it", path, exc)
        return None
    url = recorded.get("url") if isinstance(recorded, dict) else None
    if not isinstance(url, str) or not url:
        logger.warning("[mcp] %s names no url (%r); ignoring it", path, recorded)
        return None
    return url


def server_following_fetch(
    config_path: str, config: dict, token: str, context: ssl.SSLContext | None
) -> Fetch:
    """A :data:`Fetch` that reads the server's recorded address on every call.

    An MCP client can keep this process running while PixlStash restarts, and
    the desktop window's port can change at a restart when the usual one is
    taken. Reading the small file per request follows the server without the
    client having to reconnect. With no recorded address it calls the configured port.
    """
    current: tuple[str, Fetch] | None = None

    def fetch(*args, **kwargs) -> tuple[int, str, bytes]:
        nonlocal current
        url = recorded_server_url(config_path) or configured_url(config)
        if current is None or current[0] != url:
            current = (url, http_fetch(url, token, context))
        return current[1](*args, **kwargs)

    return fetch


def configured_url(config: dict | None = None) -> str:
    """Where the server is, from the config the server itself reads.

    Both halves matter. The port, because the desktop shell serves its window
    on an ephemeral one that changes every launch, so anything taken from a
    browser is stale by the next start-up. And the scheme, because a TLS
    listener answers a plain HTTP request by closing the connection, which
    surfaces as "Remote end closed connection without response" and looks for
    all the world like a crashed server.
    """
    config = read_server_config() if config is None else config
    scheme = "https" if config.get("require_ssl") else "http"
    try:
        port = int(config.get("port", DEFAULT_PORT))
    except (TypeError, ValueError):
        logger.warning(
            "[mcp] Ignoring unusable port %r; using %s",
            config.get("port"),
            DEFAULT_PORT,
        )
        port = DEFAULT_PORT
    return f"{scheme}://127.0.0.1:{port}"


def ssl_context_for(config: dict) -> ssl.SSLContext | None:
    """Trust the server's own certificate, which is normally self-signed.

    PixlStash generates its own certificate, so the system trust store will
    never contain it. Pinning that one file keeps verification switched on -
    including the hostname check, since the generated certificate carries
    127.0.0.1 in its SANs - rather than reaching for the usual
    ``check_hostname = False`` and accepting anything on the port.
    """
    if not config.get("require_ssl"):
        return None
    certfile = config.get("ssl_certfile")
    if certfile and os.path.exists(certfile):
        return ssl.create_default_context(cafile=certfile)
    logger.warning(
        "[mcp] require_ssl is set but %r is not readable; using the system "
        "trust store, which will reject a self-signed certificate",
        certfile,
    )
    return ssl.create_default_context()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pixlstash-mcp",
        description="MCP server (stdio) for a running PixlStash server. "
        "Authenticates with the API token in PIXLSTASH_TOKEN; mint a READ "
        "token, optionally restricted to a set, character or project, and the "
        "agent sees exactly what that token sees. --allow-write needs a "
        "full-access token instead.",
    )
    parser.add_argument(
        "--url",
        # Resolved in main(), not here: it depends on --server-config, which
        # argparse has not read yet while the defaults are being built.
        default=None,
        help="Base URL of the PixlStash server. Defaults to $PIXLSTASH_URL, "
        f"else the address the server recorded in {SERVER_ADDRESS_FILE} beside "
        "server-config.json when it started, else the scheme and port in server-config.json, "
        f"else http://127.0.0.1:{DEFAULT_PORT}.",
    )
    # argparse reads "%" in a help text as the start of a placeholder.
    config_path = SERVER_CONFIG_PATH.replace("%", "%%")
    parser.add_argument(
        "--server-config",
        default=None,
        help="PixlStash's server-config.json, which names the port, whether it "
        "serves https, and its certificate. Defaults to "
        f"$PIXLSTASH_SERVER_CONFIG, else {config_path}. The desktop app "
        "keeps its own copy elsewhere and its shim passes that path.",
    )
    parser.add_argument(
        "--allow-write",
        action="store_true",
        help="Also offer the workflow tools: export a workflow's graph to a "
        "file, import an edited one, and preflight or run a workflow. They need "
        "a full-access (ALL) token, which gives the agent full owner control.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # A client pipes UTF-8; without this Python decodes stdin with the locale
    # encoding, which mangles a non-ASCII query on Windows (cp1252). Replies
    # are ASCII by json.dumps default.
    sys.stdin.reconfigure(encoding="utf-8")
    token = os.environ.get("PIXLSTASH_TOKEN", "").strip()
    if not token:
        print("PIXLSTASH_TOKEN is not set; mint an API token first.", file=sys.stderr)
        return 1
    # One config decides the port, the scheme and which certificate to trust,
    # so it is read once and all three come from the same file. The address
    # the server recorded comes first: the config names neither the desktop
    # window's port nor one set in the environment. An address the owner names stays fixed; a
    # discovered one is read again per request, since the app may restart.
    config_path = server_config_path(args.server_config)
    config = read_server_config(config_path)
    context = ssl_context_for(config)
    url = args.url or os.environ.get("PIXLSTASH_URL")
    if url:
        fetch = http_fetch(url, token, context)
    else:
        url = recorded_server_url(config_path) or configured_url(config)
        fetch = server_following_fetch(config_path, config, token, context)
    # Say so now, on stderr, rather than letting the first tool call be the
    # first the owner hears of it: a client that starts this server at launch
    # shows nothing until something is asked of it. Not fatal - PixlStash may
    # simply start later, and exiting would have the client give up for good.
    if warn_if_unreachable(fetch, url) and args.allow_write:
        warn_if_not_owner(fetch)
    serve(fetch, allow_write=args.allow_write)
    return 0


def warn_if_unreachable(fetch: Fetch, url: str) -> bool:
    """Probe the server once; return whether it answered *usefully*.

    Through ``_get``, not ``fetch``: ``fetch`` returns ``(401, ...)`` for an
    HTTP error rather than raising, so a wrong or expired token - the commonest
    misconfiguration after the port - would look like success and the owner
    would first hear about it at the first tool call. ``/pictures/count``
    rather than ``/tags`` because it is a cheap count, where ``/tags`` groups
    over the whole tag table and first materialises every scope-allowed
    picture id.
    """
    try:
        _get(fetch, "/pictures/count")
    except ToolError as exc:
        print(f"pixlstash-mcp: {exc}", file=sys.stderr)
        return False
    except Exception as exc:  # A probe must never stop the server starting.
        logger.warning("[mcp] Start-up probe of %s failed: %s", url, exc)
        return False
    return True


def warn_if_not_owner(fetch: Fetch) -> bool:
    """Say at launch if --allow-write was given a token that cannot use it.

    The likeliest mistake is the old read-only token left in a config that now
    passes the flag; the workflow tools would then refuse on first use.
    ``/recipes`` because it is an owner-only table read, where ``/workflows``
    computes the whole grid. Only a 403 is the scope refusal; any other
    failure says so without sending the owner off to mint a token.
    """
    try:
        _get(fetch, "/recipes")
    except ToolError as exc:
        if str(exc).startswith("PixlStash answered 403"):
            advice = (
                f"--allow-write needs a full-access token ({exc}). Mint one "
                "under API Tokens > Connect AI agent > Read and write workflows."
            )
        else:
            advice = (
                f"could not check the token's access ({exc}); the workflow "
                "tools may refuse on first use."
            )
        print(f"pixlstash-mcp: {advice}", file=sys.stderr)
        return False
    except Exception as exc:  # A probe must never stop the server starting.
        logger.warning("[mcp] Start-up owner probe failed: %s", exc)
        return False
    return True


if __name__ == "__main__":
    sys.exit(main())
