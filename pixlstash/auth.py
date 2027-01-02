import asyncio
import hashlib
import ipaddress
import os
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse

import anyio
from anyio.lowlevel import RunVar
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from passlib.hash import bcrypt
from pydantic import BaseModel, Field, field_validator
from sqlmodel import Session, select
from starlette.routing import compile_path
from starlette.websockets import WebSocketState

from pixlstash.database import DBPriority, VaultDatabase
from pixlstash.db_models import (
    Character,
    Picture,
    PictureSet,
    Project,
    User,
    UserToken,
)
from pixlstash.server_config_io import SHARE_LINK_RESET_KEY, persist_server_config
from pixlstash.utils.sql_chunking import chunked
from pixlstash.utils.system_utils import default_max_vram_gb


class LoginRequest(BaseModel):
    username: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Username is required",
    )
    password: Optional[str] = Field(
        default=None,
        min_length=8,
        description="Password must be at least 8 characters long",
    )
    token: Optional[str] = Field(
        default=None,
        description="API token for authentication",
    )

    @field_validator("username", "password", mode="before")
    @classmethod
    def strip_whitespace(cls, v):
        if isinstance(v, str):
            return v.strip()
        return v


# Paths and prefixes that bypass authentication - also used by rate limiting.
AUTH_EXCLUDED_PATHS: frozenset[str] = frozenset(
    {
        "/login",
        "/docs",
        "/scalar",
        "/openapi.json",
        "/docs/oauth2-redirect",
        "/favicon.ico",
        "/",
        "/version",
        "/check-session",
        "/logout",
        "/Logo.png",
        "/Empty.png",
        "/EmptyTrash.png",
    }
)
AUTH_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "/assets/",
    "/scalar-assets/",
    "/share/",
    "/docs/",
)
AUTH_API_PREFIXES: tuple[str, ...] = ("/api/v1",)
# Credential-bearing paths that must share the full-restore admission barrier.
# Public share links bypass normal API authentication because the credential is
# embedded in the URL, but their token and resource lookups still read the live
# database and therefore cannot cross a whole-file restore cutover.
RESTORE_ADMISSION_PREFIXES: tuple[str, ...] = (*AUTH_API_PREFIXES, "/share/")

# Token scopes that permit a mutating request. The middleware fails **closed**
# against this set: any other scope - including one nobody recognises - is
# treated as read-only, so a scope value is admitted by declaration rather than
# by omission. ``ALL`` is absent on purpose: ``request.state.token_scope`` is
# populated only for non-ALL scopes, so an owner token never reaches the check.
# ``WRITE`` has no mint path (``create_token`` allowlists ``ALL``, ``READ`` and
# ``COMFYUI``, which has its own check in the middleware and the gate); it
# is named here so the shape the ``*_SCOPED`` route policies exist for keeps its
# write-ness deliberately rather than by the old ``!= "READ"`` accident.
WRITE_ENABLED_SCOPES: frozenset[str] = frozenset({"WRITE"})

# The scope of the ComfyUI link key (#1811): the owner's access on the routes
# in ``COMFYUI_SCOPE_ROUTES`` and no access to anything else. ComfyUI serves
# its settings, key included, to anyone who can reach it, so the key is worth
# only what the ComfyUI-PixlStash nodes call.
# Most sources (client addresses) whose password-login failures are tracked at
# once. Past this, the least recently failing source is forgotten first.
_MAX_LOGIN_SOURCES = 4096
# Failures from one source that lock it out. Verifications in flight for the
# source count against the same limit, so a burst cannot run more than this many
# password checks before the lockout arms.
_LOGIN_SOURCE_FAILURES = 5
# Process-wide floor on password login: this many failures from any mix of
# sources inside the window pause password login for everyone for the pause.
# A single source cannot reach it alone: its own lockout (five failures, then one
# attempt per minute) gives it about fifteen failures in ten minutes.
_LOGIN_FLOOR_FAILURES = 30
_LOGIN_FLOOR_WINDOW_SECONDS = 600
_LOGIN_FLOOR_PAUSE_SECONDS = 60
COMFYUI_SCOPE = "COMFYUI"
COMFYUI_SCOPE_REFUSAL = "This key only works for what ComfyUI's PixlStash nodes do."

# Every route the ComfyUI-PixlStash pack calls, as ``(method, template)`` keys
# of ``authz/registry.py::ROUTE_POLICIES``, and nothing else. ``GET /version``
# is public and needs no entry. A route the pack starts calling is added here;
# ``tests/test_architecture_guardrails.py::
# test_the_comfyui_scope_admits_every_route_the_pack_calls`` fails until it is.
#
# Two places read it. The authz gate admits by the matched route's identity,
# which is exact. The middleware below matches the path's shape before
# routing, which is looser (``/pictures/{id}/{field}`` has the shape of
# ``/pictures/import/status``) and is the layer that survives
# ``AUTHZ_GATE_ENFORCING = False``.
COMFYUI_SCOPE_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        # The pickers, through the pack's proxy.
        ("GET", "/api/v1/projects"),
        # The Studio loaders' item and angle pickers, and their run-time
        # check that the chosen angle is still on its card.
        ("GET", "/api/v1/studio/overview"),
        ("GET", "/api/v1/picture_sets"),
        ("GET", "/api/v1/characters"),
        ("GET", "/api/v1/sort_mechanisms"),
        ("GET", "/api/v1/pictures"),
        # The total beside "Everything" in the picture picker: the same
        # filters and token scope as the list above, so it reveals less.
        ("GET", "/api/v1/pictures/count"),
        # The checkpoint picker's side panel: every recorded checkpoint name,
        # so it can match subfolder names (`SDXL/x.safetensors`) by basename.
        # The distinct values over what the key may already list above, plus
        # the shelf names it already reads from /checkpoints and /adapters.
        ("GET", "/api/v1/pictures/comfyui_models"),
        ("GET", "/api/v1/pictures/thumbnails/{id}.webp"),
        ("GET", "/api/v1/picture_sets/{id}/thumbnail"),
        # A character's thumbnail is served by the field route.
        ("GET", "/api/v1/characters/{id}/{field}"),
        # The model shelf: lists, one record, its icon, and the file itself
        # when ComfyUI does not have it (still local-owner-only).
        ("GET", "/api/v1/adapters"),
        ("GET", "/api/v1/adapters/{sha256}"),
        ("GET", "/api/v1/adapters/{sha256}/file"),
        ("GET", "/api/v1/checkpoints"),
        ("GET", "/api/v1/models/workflow-sets"),
        ("GET", "/api/v1/model-icons/{sha256}"),
        # Open and save in ComfyUI, its people picker, and Convert for PixlStash.
        ("GET", "/api/v1/workflows/{workflow_id}/graph"),
        ("PUT", "/api/v1/workflows/{workflow_id}/graph"),
        ("GET", "/api/v1/workflows/{workflow_id}/people"),
        ("POST", "/api/v1/comfyui/workflows/convert"),
        # The guide beside the graph: what the canvas still lacks.
        ("POST", "/api/v1/workflow-operations/{operation}/steps"),
        # The loader and search nodes.
        ("GET", "/api/v1/pictures/search"),
        ("GET", "/api/v1/pictures/{id}/metadata"),
        ("GET", "/api/v1/pictures/{id}.{ext}"),
        ("GET", "/api/v1/picture_sets/{id}/members"),
        ("GET", "/api/v1/characters/{id}/reference_pictures"),
        ("POST", "/api/v1/pictures/likeness-search"),
        ("POST", "/api/v1/pictures/face-search"),
        ("POST", "/api/v1/pictures/score_character_likeness"),
        # The saver: import, then file the picture in a set or on a character.
        ("POST", "/api/v1/pictures/import"),
        ("GET", "/api/v1/pictures/import/status"),
        ("POST", "/api/v1/picture_sets/{id}/members"),
        ("POST", "/api/v1/characters/{character_id}/faces"),
    }
)
_COMFYUI_SCOPE_SHAPES: tuple[tuple[str, re.Pattern], ...] = tuple(
    (method, compile_path(template)[0])
    for method, template in sorted(COMFYUI_SCOPE_ROUTES)
)


def comfyui_scope_admits(method: str, path: str) -> bool:
    """Whether *path* has the shape of a route the ComfyUI scope admits.

    The middleware's check, made before routing. The authz gate then admits
    or refuses the route the request actually matched.
    """
    return any(
        method == admitted and shape.fullmatch(path)
        for admitted, shape in _COMFYUI_SCOPE_SHAPES
    )


# POST paths that are semantically read-only (large request bodies preclude GET).
# These are exempted from the "block non-GET for READ tokens" check.
READ_SAFE_POST_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/pictures/thumbnails",
        # The GET export with its ids in the body; the export scope-filters
        # them.
        "/api/v1/pictures/export",
        # Bulk tag lookup - POST only because it carries an id list; the handler
        # is a pure SELECT and scope-filters its ids (see tags.bulk_fetch_tags).
        "/api/v1/pictures/tags/bulk_fetch",
        # Tag counts over a selection - a pure GROUP BY that scope-filters its
        # ids (see tags.tag_summary).
        "/api/v1/pictures/tags/summary",
        "/api/v1/pictures/guest-scores",
        "/api/v1/pictures/guest-scores/session",
        # Membership lookup endpoints use POST for body size but are semantically read-only.
        "/api/v1/picture_sets/membership",
        "/api/v1/projects/membership",
        "/api/v1/characters/membership",
        # Reverse image search - POST only because it accepts a file upload.
        "/api/v1/pictures/likeness-search",
        "/api/v1/pictures/face-search",
        "/api/v1/characters/likeness-search",
        # Do NOT add /api/v1/pictures/{id}/text/read: it queues GPU work with no
        # dedupe, and it is safe only because no resource-scoped token can POST.
    }
)

# GET paths that must not be accessible to scoped (share) tokens. READ tokens
# are allowed to access content (pictures, picture_sets, characters, projects)
# but must never expose server filesystem, import-folder configuration, or any
# other owner-only read.
#
# **The membership rule is arithmetic: every untemplated GET declared
# OWNER_ONLY / LOCAL_OWNER_ONLY / LOOPBACK_OWNER_ONLY in ``authz/registry.py``
# belongs here**, and
# ``tests/test_authz_host_capability_16_3.py::
# test_every_untemplated_owner_class_get_is_on_the_read_blocked_belt``
# fails the build on one that is missing. It used to be a judgement about which
# owner-only reads were "sensitive enough", derived only over the locality tier;
# that judgement is what left `/insights` and `/moves/pending` - both of which
# serve absolute host paths - off the belt with nothing to catch it (#1177 item
# 11). An entry here is exactly redundant with the gate's own owner check while
# the gate is enforcing, and that redundancy IS the point: AUTHZ_GATE_ENFORCING
# is a documented one-line rollback, and this frozenset is the layer that
# survives it. The reverse direction - no entry here may name a route that is
# not an owner-class GET - is
# ``tests/test_architecture_guardrails.py::
# test_read_blocked_get_paths_name_declared_owner_class_gets``.
#
# Templated paths cannot be expressed in an exact-match frozenset; the prefixes
# in ``READ_BLOCKED_GET_PREFIXES`` below hold them instead.
READ_BLOCKED_GET_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/users/me/config",
        # This host's GPUs and what runs on them; LOCAL_OWNER_ONLY in the gate.
        "/api/v1/compute/gpus",
        "/api/v1/server-config/watch-folders",
        "/api/v1/server-config/filesystem-roots",
        "/api/v1/filesystem/browse",
        # The host's drives and home folders, for the same picker.
        "/api/v1/filesystem/places",
        # Walks the server filesystem from a client-supplied path to detect
        # sidecar naming. A folder/filesystem endpoint, so READ tokens (handed
        # out to view a shared gallery) must not reach it.
        "/api/v1/reference-folders/detect-sidecars",
        # Names the tagger-plugin folder on the server's disk, and returns
        # plugin import errors whose text can carry any path the failing plugin
        # reached for. The authz gate declares it LOCAL_OWNER_ONLY; it is here
        # as well because that is the pattern filesystem/browse already sets,
        # and because AUTHZ_GATE_ENFORCING is a documented one-line rollback -
        # without this entry, taking it would hand the folder straight back to
        # every share token.
        "/api/v1/taggers/plugin-diagnostics",
        # The applications installed on this host for a picture's file type
        # (Open with). LOOPBACK_OWNER_ONLY at the gate; untemplated (the picture
        # is a query parameter) precisely so it can sit on this belt.
        "/api/v1/open-with",
        # The Studio's scenes, cast and items (#2819); its templated reads sit
        # under the /api/v1/studio/ prefix below.
        "/api/v1/studio/overview",
        # Whether the 3D-figure route's packages are installed (OWNER_ONLY).
        "/api/v1/studio/figures",
        # The plugin list carries the caller's own tagger_settings, which is
        # user settings exactly like /users/me/config above - a plugin may
        # declare a free-text parameter and the owner may have typed a path
        # into it. Gate policy is OWNER_ONLY; same belt-and-braces reasoning.
        "/api/v1/taggers",
        # Found by the derivation in tests/test_authz_host_capability_16_3.py
        # ::test_every_untemplated_owner_class_get_is_on_the_read_blocked_belt,
        # not by anyone reading this list: it is LOCAL_OWNER_ONLY at the gate
        # and serves the move queue's source and destination folders, so with
        # the gate rolled back a READ token read host paths straight out of it.
        # Its two templated siblings on the same tier cannot be expressed here
        # at all - this frozenset matches literal paths - and stay the recorded
        # follow-up.
        "/api/v1/model-moves",
        # A person's faces grouped by identity, with every picture id of theirs
        # and the owner's ratings, across the vault. OWNER_ONLY at the gate; on
        # this belt for the rollback reason above, and untemplated
        # (?character_id=) precisely so it can be.
        "/api/v1/face-clusters",
        # Walks the server filesystem from a client-supplied path to say what a
        # folder is, so it is the /filesystem/browse class exactly and belongs
        # on the same belt: with AUTHZ_GATE_ENFORCING rolled back, a READ token
        # handed out to view a shared gallery would otherwise probe host layout
        # a folder at a time.
        "/api/v1/libraries/inspect",
        # The folder-structure read's result IS a map of the owner's folder
        # names, tree shape and picture counts (v1.11 Phase 2). It is
        # LOCAL_OWNER_ONLY at the gate; it is here as well for the same
        # rollback reason as filesystem/browse above.
        "/api/v1/folder-structure/read/status",
        # The commit's result carries the same host-path-derived information
        # as the read above (v1.11 Phase 3) - same tier, same rollback
        # reasoning, same belt.
        "/api/v1/folder-structure/commit/status",
        # The library's own folder layout (v1.11 Phase 4b). It names no path,
        # but it describes the shape of the owner's folder tree and it is the
        # read side of the control that decides where their files get written.
        # LOCAL_OWNER_ONLY at the gate; here as well for the same rollback
        # reason as the entries above.
        "/api/v1/server-config/layout",
        # Same belt for the root's caption-file sync settings: the read side
        # of the control that decides whether files get written beside every
        # picture in the library root, and under what name.
        "/api/v1/server-config/captions",
        # The migration preview (v1.11 Phase 4c) is the same belt one route
        # further: it counts what moving the whole library onto that layout
        # would do, and the sample paths and mount-point findings it returns
        # are more of the owner's folder tree, not less.
        "/api/v1/server-config/layout/migration",
        # ── The rest of the untemplated owner-class GETs ─────────────────────
        # Added as a block by the arithmetic rule in this list's header, not
        # one at a time by someone judging each payload. Two of them are why
        # the rule exists (#1177 item 11): GET /insights returns the absolute
        # path of the folder every finding points at, and GET /moves/pending
        # returns old_path and new_path for every file moved outside
        # PixlStash - the GET /model-moves disclosure exactly, missed because
        # the derivation only ran over the locality tier. The others are
        # owner-only reads that were merely never asked about; each is already
        # refused by the gate, and listing it costs a frozenset entry and
        # closes the rollback with it.
        #
        # GET /pictures/plugins is here despite the §16.3 note recording it as
        # deliberately off this list: that note answered "is this payload
        # sensitive?", and the question is now "is this route owner-only?".
        "/api/v1/adapters",
        "/api/v1/checkpoints",
        "/api/v1/dedup/groups",
        "/api/v1/dedup/mixed-stacks",
        "/api/v1/dedup/policy",
        "/api/v1/dedup/sweep/policy",
        "/api/v1/favourites",
        "/api/v1/insights",
        "/api/v1/libraries",
        # When each person's and set's pictures last changed.
        "/api/v1/library/changes",
        # The Folders tree (#2458): the owner's folder names and counts.
        "/api/v1/library/folders",
        # The pictures one Folders-tree folder holds (#3831).
        "/api/v1/library/folders/pictures",
        # Playable video copies of the open library (#2807): count and size.
        "/api/v1/library/video-copies",
        "/api/v1/model-folders",
        "/api/v1/model-folders/comfyui-reads",
        "/api/v1/model-folders/devices",
        "/api/v1/model-stacks/proposals",
        "/api/v1/models/base-models",
        "/api/v1/models/workflow-sets",
        "/api/v1/models/workflow-templates",
        "/api/v1/moves/pending",
        "/api/v1/operations",
        "/api/v1/operations/undo-state",
        "/api/v1/pictures/import/status",
        "/api/v1/pictures/plugins",
        "/api/v1/recipes",
        "/api/v1/reviews",
        "/api/v1/reviews/preview",
        "/api/v1/server-config/ghost-retention",
        "/api/v1/server-config/scrapheap-retention",
        "/api/v1/server-config/scrapheap-retention/impact",
        "/api/v1/server-config/snapshots",
        "/api/v1/snapshots",
        "/api/v1/snapshots/status",
        "/api/v1/tag_health",
        "/api/v1/tag_groups",
        "/api/v1/tag_groups/tags",
        "/api/v1/tag_predictions/labels",
        "/api/v1/telemetry/install-id",
        "/api/v1/users/me/auth",
        "/api/v1/users/me/shared-resource-ids",
        "/api/v1/users/me/token",
        "/api/v1/workflows",
        "/api/v1/workflow-operations",
        # The looks the owner's pictures were made with (v1.12 F6): their
        # prompts verbatim, across a whole stack. `/api/v1/recipes/` is in the
        # prefix belt below and refuses this today, but a prefix is the
        # templated half — an UNTEMPLATED owner-class GET is only held under
        # the documented `AUTHZ_GATE_ENFORCING = False` rollback if its own
        # path is in this frozenset, which is the rule
        # `test_every_untemplated_owner_class_get_is_on_the_read_blocked_belt`
        # derives rather than writes down.
        "/api/v1/recipes/used",
        # Whether the owner's ComfyUI has the ComfyUI-PixlStash node: it
        # reaches the owner's ComfyUI, so the rollback must not hand it out.
        "/api/v1/comfyui/pixlstash-node",
        # Which ComfyUI holds a full-access token and the URL it calls.
        "/api/v1/comfyui/link",
        # Every ComfyUI address the owner saved (#2167).
        "/api/v1/comfyui/connections",
        # The balance of the owner's Comfy Cloud account, asked with their key.
        "/api/v1/comfyui/connections/cloud/credits",
        # Every stored workflow file by name: the workflow library's listing
        # under another path, hidden workflows included.
        "/api/v1/comfyui/workflows",
        # The templates the owner's ComfyUI serves (#2000): it makes this
        # server read the owner's ComfyUI and says which model files the
        # shelf holds, so the rollback must not hand either out.
        "/api/v1/comfyui/templates",
        "/api/v1/comfyui/templates/thumbnail",
        # In-app LoRA training: the owner's jobs (rendered configs carry host
        # paths), the training recipes, and the sample prompts written from
        # a set's or a character's captions, and what a run of a set or a
        # character would hold.
        "/api/v1/training/jobs",
        "/api/v1/training/presets",
        "/api/v1/training/sample-prompts",
        "/api/v1/training/dataset",
        # A character's pictures ranked for a training set.
        "/api/v1/training/character_set_suggestion",
        # The ai-toolkit install: where the checkout, its Python and the run
        # folder are on this machine, and the discovery that finds them.
        "/api/v1/training/ai-toolkit/discover",
        "/api/v1/training/ai-toolkit/status",
        # Where trained LoRAs go, a host path (#4581).
        "/api/v1/training/output-folder",
        # Whether Vast.ai is connected, its credit and the spending limit
        # (#4581).
        "/api/v1/training/computers",
    }
)

# The templated half of the same belt. A GET whose path starts with one of these
# is refused to every scoped token, so a templated owner-class route such as
# ``/workflows/{workflow_id}/pictures`` survives the gate rollback too. A
# prefix may only stand for routes that are ALL owner-class GETs:
# ``tests/test_architecture_guardrails.py::
# test_read_blocked_get_prefixes_cover_only_owner_class_gets`` fails the build
# on a prefix that would also swallow a route a share token is meant to reach,
# and ``tests/test_authz_host_capability_16_3.py::
# test_every_untemplated_owner_class_get_is_on_the_read_blocked_belt`` on a
# templated owner-class GET that no prefix covers.
READ_BLOCKED_GET_PREFIXES: tuple[str, ...] = (
    "/api/v1/adapters/",
    # Whether the owner's ComfyUI offers a known node pack (#2054): it makes
    # this server read the owner's ComfyUI.
    "/api/v1/comfyui/node-packs/",
    "/api/v1/dedup/",
    "/api/v1/model-folders/",
    "/api/v1/model-icons/",
    "/api/v1/models/",
    "/api/v1/operations/",
    "/api/v1/pictures/import/",
    # A saved recipe is the owner's own prompt, and the only GET under this
    # prefix is `/recipes/{id}/export`, which returns it verbatim (v1.12 B8).
    # `GET /api/v1/recipes` itself has no trailing slash, so it is held by the
    # untemplated set above rather than swallowed here.
    "/api/v1/recipes/",
    "/api/v1/reviews/",
    "/api/v1/snapshots/",
    # The Studio (#2819): the owner's scenes, takes and the prompts they write.
    "/api/v1/studio/",
    "/api/v1/training/jobs/",
    "/api/v1/workflows/",
)


def is_auth_excluded_path(path: str) -> bool:
    """Return True when *path* should bypass auth checks.

    Supports both legacy unversioned public paths and versioned API paths
    (e.g. ``/api/v1/login``).
    """
    if path in AUTH_EXCLUDED_PATHS or any(
        path.startswith(prefix) for prefix in AUTH_EXCLUDED_PREFIXES
    ):
        return True

    for api_prefix in AUTH_API_PREFIXES:
        if not path.startswith(api_prefix):
            continue
        stripped = path[len(api_prefix) :] or "/"
        if stripped in AUTH_EXCLUDED_PATHS or any(
            stripped.startswith(prefix) for prefix in AUTH_EXCLUDED_PREFIXES
        ):
            return True

    return False


def uvicorn_forwarded_allow_ips(trusted_proxies: list[str]) -> str:
    """Return the ``forwarded_allow_ips`` value for a uvicorn listener.

    uvicorn rewrites the client address from ``X-Forwarded-For`` only when the
    TCP peer is listed here. Both loopback peers stay listed (uvicorn's own
    default has only ``127.0.0.1``): a reverse proxy on this machine that
    connects over IPv6 would otherwise make every client read as ``::1``, which
    is local, and its TLS as plain HTTP. Every configured ``trusted_proxies``
    entry is added, so the transport and :func:`get_real_client_ip` trust the
    same hops.
    """
    return ",".join(["127.0.0.1", "::1", *trusted_proxies])


def get_real_client_ip(request: Request, trusted_proxies: list[str]) -> str:
    """Return the real client IP, walking X-Forwarded-For when the direct connection is from a trusted proxy."""
    direct_ip = request.client.host if request.client else "127.0.0.1"
    if direct_ip not in trusted_proxies:
        return direct_ip
    # Walk X-Forwarded-For right-to-left, skipping trusted proxy IPs.
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
    for hop in reversed(hops):
        if hop not in trusted_proxies:
            return hop
    return direct_ip


# FastAPI's in-process ``TestClient`` presents this non-IP host string. It is the
# ONE unparseable value the locality predicates admit; every other unparseable host
# (e.g. a bogus ``X-Forwarded-For`` hop) fails closed (CSO review, finding 3).
_TESTCLIENT_HOST = "testclient"

_LOCAL_USE_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")


def is_local_ip(ip: str) -> bool:
    """Return True if *ip* is a loopback or RFC 1918 private address.

    ``ipaddress`` counts the 6to4, Teredo and local-use NAT64 blocks as private,
    but each can carry a client from anywhere. A 6to4 address is judged by the
    IPv4 address it carries; Teredo and local-use NAT64 addresses are not local.

    A non-parseable host fails closed (returns ``False``), except the in-process
    ``TestClient`` sentinel (:data:`_TESTCLIENT_HOST`), which stays local so the
    unit suite is not blocked.
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip == _TESTCLIENT_HOST
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.teredo is not None or addr in _LOCAL_USE_NAT64:
            return False
        if addr.sixtofour is not None:
            addr = addr.sixtofour
    return addr.is_loopback or addr.is_private


# Tailscale addresses an owner's own devices out of the CGNAT / shared-address
# range (RFC 6598 ``100.64.0.0/10``) over IPv4 and a ULA prefix
# (``fd7a:115c:a1e0::/48``) over IPv6. Neither is loopback; the IPv4 CGNAT range
# is NOT ``is_private`` either (RFC 6598 is "shared address space", not RFC 1918),
# so a Tailscale-over-IPv4 owner is falsely rejected by ``is_local_ip``. The IPv6
# prefix is a ULA and therefore already ``is_private``, but it is listed here too
# so the scoped predicate stays correct even if ``is_local_ip`` ever changes.
_TAILSCALE_NETS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)


def is_tailscale_ip(ip: str) -> bool:
    """Return True if *ip* is in a Tailscale CGNAT (IPv4) or ULA (IPv6) range.

    Non-parseable strings (e.g. ``"testclient"``) are NOT Tailscale - the caller's
    ``is_local_ip`` already treats those as local, so returning False here avoids a
    second, redundant "everything unparsable is local" widening.
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in _TAILSCALE_NETS)


def is_local_or_tailscale_ip(ip: str) -> bool:
    """Return True for a loopback / RFC1918 / Tailscale address.

    Scoped locality predicate for the §16.3 host-capability gate ONLY
    (:mod:`pixlstash.authz.gate`). It deliberately does **not** replace the shared
    :func:`is_local_ip`, which also backs ``_require_local_for_write``, the
    middleware ALL-token remote block, and the HTTPS-skip carve-out - widening
    those to Tailscale is an unrelated remote-login risk decision the §16.3 debate
    refused to couple. This predicate widens only the host-ops locality check so a
    Tailscale-over-IPv4 owner is no longer falsely denied.
    """
    return is_local_ip(ip) or is_tailscale_ip(ip)


def is_loopback_ip(ip: str) -> bool:
    """Return True only if *ip* is a loopback address (127.0.0.0/8, ::1).

    Unlike :func:`is_local_ip`, RFC 1918 private LAN addresses are **not**
    treated as loopback. This is the correct gate for high-privilege paths that
    must never be reachable from another host on the LAN (the seeded desktop
    owner session and first-owner registration): the real desktop window always
    talks to the backend over 127.0.0.1, so pinning to loopback loses nothing
    while closing the LAN to those paths.

    A non-parseable host fails closed (returns ``False``), except the in-process
    ``TestClient`` sentinel (:data:`_TESTCLIENT_HOST`), which stays loopback so the
    unit suite is not blocked.
    """
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return ip == _TESTCLIENT_HOST


def is_unscoped_owner_token(token: UserToken) -> bool:
    """Return True when *token* grants full, unrestricted owner access.

    An owner credential is ``ALL`` scope with **no** resource restriction. A
    ``READ`` token and any resource-restricted token are narrower and must not
    be treated as the owner.

    This is the single spelling of that rule. It matches what
    :meth:`AuthService.require_unscoped_owner` derives from ``request.state``
    and what the request middleware applies to a matched token, so the
    WebSocket handshake and the login endpoint cannot drift from it.
    """
    return token.scope == "ALL" and token.resource_type is None


def token_may_cover_every_library(token: UserToken) -> bool:
    """Return True for the kind of token the owner is allowed to widen.

    Two kinds never are. A share link names a resource, and its ids mean a
    different set, character or project in the next library. A source-bound
    token (``bound_address`` set) with full access is a ComfyUI link key from
    before #1811: anything on that machine can use it, so it is not widened.
    The link key since then carries :data:`COMFYUI_SCOPE`, reaches only what
    the nodes call, and may be.

    The single spelling of that rule: what may be set, what is honoured, what
    the refusal tells the caller and what the token list reports all ask it.
    """
    if token.resource_type is not None:
        return False
    return getattr(token, "bound_address", None) is None or token.scope == COMFYUI_SCOPE


def token_follows_active_library(token: UserToken) -> bool:
    """Return True when the owner has set *token* to cover every library.

    The opt-out from the library pin (#1787). Honoured only on a token that
    :func:`token_may_cover_every_library`: a row of any other kind carrying
    the flag (which :meth:`AuthService.set_token_libraries` never writes)
    stays pinned. Fails closed: anything but an explicit ``True`` is "pinned".
    """
    if getattr(token, "all_libraries", False) is not True:
        return False
    return token_may_cover_every_library(token)


def token_covers_library(token: UserToken, library_uuid: Optional[str]) -> bool:
    """Return True when *token* may be used while *library_uuid* is active.

    A token works in the library it is stamped with, and nowhere else unless
    :func:`token_follows_active_library`.

    This is the single spelling of the pin. The request middleware, the authz
    gate, the WebSocket handshake and the token login all ask it, so they
    cannot drift apart.
    """
    if token_follows_active_library(token):
        return True
    return getattr(token, "library_uuid", None) == library_uuid


# ``UserToken.bound_address`` of a source-bound token nothing has used yet (the
# ComfyUI link token, between minting and its round-trip check). Until a
# request binds it, it is good for exactly one request, :data:`TOKEN_BIND_CHECK`
# (what the link check makes), and that request binds it to its own address.
# A copy read off ComfyUI's settings in that window therefore buys a list of
# sort orders, and binds the token to the wrong address, so ComfyUI's own
# check is refused and the link is undone.
TOKEN_BIND_PENDING = "pending"
TOKEN_BIND_CHECK = ("GET", "/api/v1/sort_mechanisms")


def is_token_expired(token: UserToken, now: Optional[datetime] = None) -> bool:
    """Return True when *token* has passed its ``expires_at`` timestamp.

    A token with no ``expires_at`` never expires. *now* defaults to the current
    UTC time; ``expires_at`` reads back as aware UTC.

    The comparison is inclusive: a token whose ``expires_at`` is exactly *now*
    has expired. The two checks this replaced disagreed on that boundary, and
    the stricter reading is the one that matches the field's meaning.
    """
    if token.expires_at is None:
        return False
    return token.expires_at <= (now if now is not None else datetime.now(timezone.utc))


def latest_token_expiry(now: datetime) -> datetime:
    """The latest ``expires_at`` a new token may be given at *now*.

    The token and share dialogs offer dates up to the same date next year, in
    the browser's time zone, and ``create_token`` reads a bare date as the end
    of that day in UTC. A browser ahead of UTC can already be on tomorrow, so
    the limit is the end of the day after the same date next year, in UTC.
    From 29 February the same date next year is 1 March, as in the browser.
    """
    today = now.astimezone(timezone.utc).date()
    try:
        next_year = today.replace(year=today.year + 1)
    except ValueError:
        next_year = date(today.year + 1, 3, 1)
    last_day = next_year + timedelta(days=1)
    return datetime(
        last_day.year, last_day.month, last_day.day, 23, 59, 59, tzinfo=timezone.utc
    )


def _first_verified(
    tokens: Iterable[UserToken], token_value: str, now: datetime
) -> Optional[UserToken]:
    """The first unexpired token in *tokens* whose hash *token_value* matches."""
    return next(
        (
            t
            for t in tokens
            if not is_token_expired(t, now) and bcrypt.verify(token_value, t.token_hash)
        ),
        None,
    )


def _as_utc(value: datetime) -> datetime:
    """*value* as an aware UTC datetime; a naive one is read as UTC, as every
    timestamp here is written (``Project.created_at`` reads back naive)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# Each share-link resource type: its model, and the column saying when its row
# was created, or None where the model records none.
_RESOURCE_BORN_AT = {
    "project": (Project, Project.created_at),
    "picture": (Picture, Picture.imported_at),
    "picture_set": (PictureSet, None),
    "character": (Character, None),
}


@dataclass
class TokenScope:
    """Scope restriction carried on request.state for token-authenticated requests."""

    scope: str
    resource_type: Optional[str]
    resource_id: Optional[int]
    expires_at: Optional[datetime]
    include_attachments: bool = False
    watermark: bool = False
    strip_metadata: bool = False


@dataclass(frozen=True)
class WebSocketAuth:
    """Result of authenticating a WebSocket handshake.

    Attributes:
        user_id: The authenticated owner user id.
        is_owner: True for a cookie session or an ALL-scope token with no
            resource restriction; False for a resource-scoped / READ token,
            which authenticates the connection but is not entitled to the
            owner-level global event stream.
        library_uuid: The library the credential is pinned to, if any.
        session_id: The cookie session that opened the socket, if it was one.
        token_public_id: The token that opened the socket, if it was one.
        expires_at: When that token expires, if it does.
    """

    user_id: int
    is_owner: bool
    library_uuid: Optional[str] = None
    session_id: Optional[str] = None
    token_public_id: Optional[str] = None
    expires_at: Optional[datetime] = None


# The name a sign-in gives its cookie; see AuthService._session_cookie_name.
_SESSION_COOKIE = "pixlstash_session"
_SESSION_COOKIE_PATTERN = re.compile(_SESSION_COOKIE + r"(_[0-9]{1,5})?(_secure)?")
# The name every login cookie had before. No sign-in writes it any more, but the
# desktop shell does (electron/src/main.ts, ReadLibraryFolder.ts), so it stays
# readable for good.
_OLD_SESSION_COOKIE = "session_id"


@dataclass(frozen=True)
class LiveSession:
    """What the session table holds for one session, read in one step.

    Attributes:
        session_id: The value of the cookie that names it.
        user_id: The authenticated owner user id.
        token_public_id: The token that signed in, None for a password login
            and the desktop session.
        library_uuid: The library the session is pinned to, if any.
        expires_at: When the token that signed in expires, if it does.
    """

    session_id: str
    user_id: int
    token_public_id: Optional[str] = None
    library_uuid: Optional[str] = None
    expires_at: Optional[datetime] = None


# A token check that misses the cache runs bcrypt and reads the hub, so the
# HTTP middleware runs it on a worker thread, this many at once and apart from
# the threads that serve sync routes.
_TOKEN_CHECK_THREADS = 4
_token_check_limiter: RunVar[anyio.CapacityLimiter] = RunVar("_token_check_limiter")
# WebSocket handshakes are checked this many at once. A handshake takes its slot
# before its library read lease, which a library switch waits to drain, so one
# waiting for a slot holds no lease.
_WEBSOCKET_CHECK_SLOTS = 2
_websocket_check_limiter: RunVar[anyio.CapacityLimiter] = RunVar(
    "_websocket_check_limiter"
)


def _loop_limiter(
    var: RunVar[anyio.CapacityLimiter], total_tokens: int
) -> anyio.CapacityLimiter:
    """The limiter *var* holds for the running event loop, made on first use.

    One per loop, as anyio keeps its default thread limiter: a release wakes the
    next waiter through the releasing loop, so a waiter on another loop could
    sleep on. The tests run a loop per client.
    """
    try:
        return var.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(total_tokens)
        var.set(limiter)
        return limiter


class AuthService:
    def __init__(
        self, db: VaultDatabase, server_config: dict, server_config_path: str, logger
    ):
        self._db = db
        self._server_config = server_config
        self._server_config_path = server_config_path
        self._logger = logger
        # Returns the uuid of the library a newly minted token belongs to.
        # A callable rather than a value because the active library changes at
        # runtime: a token must be stamped with the library that is active when
        # it is minted, not the one that was active when the server booted.
        # Set by ``Server``; left None for a Vault built without one (tests, the
        # CLI tools), where minting is not exercised.
        self.library_uuid_provider = None
        # Called with no arguments once a full restore's drain has closed every
        # socket, with the gate still closed. ``Server`` rolls the updates
        # epoch here, so only a socket opened after the restore carries the
        # new one. Left None without a server.
        self.on_restore_drained = None
        # The *active library's* database, as distinct from ``self._db``, which
        # is the hub. This service is not purely identity: guest sessions are
        # per-library state and stay in the vault (plan §9), so the guest-session
        # cookie lookup has to read from there. Re-pointed when the active
        # library changes; falls back to ``self._db`` when unset, which is the
        # single-database arrangement tests and CLI tools still use.
        self.vault_db = None
        self.active_session_ids: dict[str, int] = {}
        # Which token minted which session, in both directions, so a session can
        # be ended in O(1) when its token is removed (see _register_session /
        # _drop_sessions_for_tokens). Sessions from a password login or the
        # seeded desktop session have no token and appear in neither map.
        # Guarded by _session_lock. That lock and _token_cache_lock are always
        # taken separately, one after the other, never nested, so there is no
        # lock ordering to get wrong.
        #
        # Keyed on ``UserToken.public_id``, never on the integer primary key.
        # A session outlives the request that created it, and the integer id is
        # a plain SQLite rowid alias: delete the token and the next one created
        # is handed the same id, at which point these maps would name a token
        # they were never built from. Revoking the right token would then not
        # end its session, and revoking an unrelated one would end the wrong
        # session - fail-open. ``public_id`` is random and never reissued, so a
        # stale key resolves to the same token or to nothing (issue #666).
        self._sessions_by_token_public_id: dict[str, set[str]] = {}
        self._token_public_id_by_session: dict[str, str] = {}
        # Token-derived cookie sessions keep the token's library pin. Password
        # and ordinary browser/desktop sessions are absent and follow switches.
        self._library_uuid_by_session: dict[str, str] = {}
        # Token-derived sessions also keep the token's expiry, so the session
        # ends when its credential would have. See _live_session.
        self._expires_at_by_session: dict[str, datetime] = {}
        self._session_lock = threading.Lock()
        # The pre-authenticated Electron desktop owner session, if seeded (see
        # seed_desktop_session). It grants full owner access and is therefore
        # pinned to local connections only: the desktop window reaches the
        # backend over loopback, so this session must never authenticate a
        # request arriving on the optional external listener.
        self._desktop_session_token: Optional[str] = None
        self.user: Optional[User] = None
        self.password_hash: Optional[str] = None
        self.username: Optional[str] = None
        # Password-login failures and lockouts, per source address:
        # source -> (consecutive failures, lockout expiry on time.monotonic()).
        # One source's failures never lock another source out.
        self._login_failures: OrderedDict[str, tuple[int, float]] = OrderedDict()
        self._login_failures_lock = threading.Lock()
        # Password checks running now, per source. Guarded by _login_failures_lock.
        self._login_inflight: dict[str, int] = {}
        # Monotonic times of recent failed logins from any source, and the time
        # the process-wide pause ends. Both guarded by _login_failures_lock.
        self._login_floor_events: deque[float] = deque()
        self._login_floor_until: float = 0.0
        # Cache of recently-verified tokens: digest(token_value) → (UserToken, expiry_monotonic)
        # Avoids a bcrypt.verify() call on every authenticated request.
        self._token_cache: dict[str, tuple[UserToken, float]] = {}
        # Values that matched no token: digest → expiry_monotonic, so a client
        # repeating a wrong or removed value costs one check per TTL. Guarded by
        # _token_cache_lock and cleared with _token_cache.
        self._unmatched_token_digests: dict[str, float] = {}
        # The last address each source-bound token was refused from, by
        # ``public_id``, so the ComfyUI link status can say its key is being
        # used from somewhere else (ComfyUI's address changed, or someone else
        # has the key). In memory: the next refused call records it again.
        self.bound_token_refusals: dict[str, str] = {}
        self._TOKEN_CACHE_TTL = 300.0  # seconds
        self._token_cache_lock = threading.Lock()
        # Revocation generation counter, bumped by every _flush_token_cache().
        # A lookup that started before a revocation must not be allowed to
        # install its (now stale) result into the cache afterwards - it samples
        # this before reading and re-checks it before writing, see
        # _token_from_value. Guarded by _token_cache_lock.
        self._token_cache_epoch: int = 0
        # A full restore replaces the database file underneath this service.
        # From immediately before that cutover until the restored database has
        # been cleaned and every in-memory credential cache has been rebuilt,
        # no request may authenticate against either side of the swap.  The
        # restore path closes this gate before submitting the swap control task
        # and only reopens it after reset_after_restore() succeeds.
        self._restore_admission_condition = threading.Condition()
        self._restore_auth_gate_closed = False
        # Counts the gate's closes and the credential ends that close sockets.
        # A WebSocket's credential check runs outside the condition, so a whole
        # restore, or a sign-out, can land while it runs; registration compares
        # against the count sampled before it.
        self._admission_generation = 0
        self._restore_admission_serial = 0
        self._active_restore_http_leases: set[int] = set()
        self._active_restore_websockets: dict[int, tuple] = {}
        self._RESTORE_DRAIN_TIMEOUT_SECONDS = 30.0
        # How long the restore lets one handler end by itself after closing its
        # socket before cancelling it. uvicorn hands the handler its disconnect
        # as it writes the close, so only a stuck handler, or a close waiting
        # on a tab that stopped reading, waits this out.
        self._RESTORE_SOCKET_EXIT_SECONDS = 2.0
        # Closes still waiting on a peer that stopped reading, by ``id`` of
        # their socket, so a second close of that socket joins the first and
        # nothing ends its handler while the frame waits. The socket is kept
        # with its close, since an id can name a newer socket once the close
        # has ended. The event loop holds tasks only weakly, so this also keeps
        # them alive until they finish.
        self._closes_awaiting_peer: dict[int, tuple[object, asyncio.Task]] = {}
        # A socket's expiry timer runs on the loop's clock, which stops while
        # the machine sleeps, so it wakes at least this often to compare the
        # expiry with the wall clock.
        self._WEBSOCKET_EXPIRY_CHECK_SECONDS = 60.0
        # In-memory guest session tracking: (token_public_id, session_id) →
        # last_active_at, in epoch
        # seconds from the wall clock, the clock that stamps the UTC datetime
        # GuestSession.last_active_at: these windows measure how long a guest has
        # been away, and the monotonic clock stops during a suspend.
        # Entries expire after _GUEST_SESSION_INACTIVE_TTL (30 days) and are pruned lazily
        # in record_guest_activity().  When the cache reaches _guest_max_tracked_sessions
        # the oldest entry is evicted, provided it is at least _GUEST_SESSION_EVICT_MIN_AGE
        # old (4 hours), so a truly-active burst of sessions is never silently dropped.
        self._guest_sessions: dict[tuple[str, str], float] = {}
        self._guest_sessions_lock = threading.Lock()
        self._GUEST_SESSION_ACTIVE_TTL = 3600.0  # 1 hour - "currently active"
        self._GUEST_SESSION_INACTIVE_TTL = 30 * 86400.0  # 30 days - hard expiry
        self._GUEST_SESSION_EVICT_MIN_AGE = (
            4 * 3600.0
        )  # 4 hours - min age to evict under cap
        self._guest_max_tracked_sessions: int = int(
            self._server_config.get("guest_max_stored_sessions", 1000)
        )

    def _next_restore_admission_id(self) -> int:
        self._restore_admission_serial += 1
        return self._restore_admission_serial

    def _acquire_restore_http_lease(self) -> Optional[int]:
        """Atomically admit one API request, or reject it during a restore."""
        with self._restore_admission_condition:
            if self._restore_auth_gate_closed:
                return None
            lease = self._next_restore_admission_id()
            self._active_restore_http_leases.add(lease)
            return lease

    def _release_restore_http_lease(self, lease: Optional[int]) -> None:
        if lease is None:
            return
        with self._restore_admission_condition:
            self._active_restore_http_leases.discard(lease)
            self._restore_admission_condition.notify_all()

    def admission_generation(self) -> int:
        """The count a WebSocket samples before its credential check."""
        with self._restore_admission_condition:
            return self._admission_generation

    def register_authenticated_websocket(
        self, websocket, auth: WebSocketAuth, generation: int
    ) -> Optional[int]:
        """Register an authenticated WebSocket for its entire handler lifetime.

        Authentication and registration are deliberately separate: token
        verification may touch the database and must not hold the admission
        condition. Registration is the final, atomic admission check before
        ``accept()``; a restore that closed the barrier in the meantime wins.

        A socket opened with a token that expires is closed when it does.

        Args:
            websocket: The handshake's ``WebSocket``.
            auth: What the credential check admitted, which the sockets of an
                ended credential are found by.
            generation: ``admission_generation()`` as sampled before the
                credential check. A different count means a restore or a
                credential end landed since, so the check may have read state
                that no longer holds, and the socket is refused even if the
                gate reopened.
        """
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        with self._restore_admission_condition:
            if (
                self._restore_auth_gate_closed
                or generation != self._admission_generation
            ):
                return None
            lease = self._next_restore_admission_id()
            expiry = None
            if auth.expires_at is not None:
                expiry = self._arm_websocket_expiry(lease, auth.expires_at, loop)
            self._active_restore_websockets[lease] = (
                websocket,
                loop,
                task,
                auth,
                expiry,
            )
            return lease

    def _arm_websocket_expiry(self, lease: int, expires_at: datetime, loop):
        remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
        return loop.call_later(
            max(0.0, min(remaining, self._WEBSOCKET_EXPIRY_CHECK_SECONDS)),
            lambda: self.check_websocket_expiry(lease, rearm=True),
        )

    def check_websocket_expiry(
        self, lease: int, *, now: Optional[datetime] = None, rearm: bool = False
    ) -> None:
        """Close the socket if its token has expired by the wall clock.

        Args:
            lease: The socket's admission lease.
            now: The wall-clock time to compare the expiry with, read here if
                not given. A broadcast passes the time it found the token
                expired at, since it has already taken the socket off its
                list: a clock step back before a second read would leave the
                socket open and sent nothing.
            rearm: Arm the next check if the token has not expired. Only the
                socket's own timer passes it, from the socket's loop: a
                broadcast can run on another loop, where arming or cancelling
                the socket's timer is unsafe, and that timer is still pending.
        """
        with self._restore_admission_condition:
            entry = self._active_restore_websockets.get(lease)
            if entry is None:
                return
            websocket, loop, task, auth, _expiry = entry
            if now is None:
                now = datetime.now(timezone.utc)
            if now < auth.expires_at:
                if rearm:
                    expiry = self._arm_websocket_expiry(lease, auth.expires_at, loop)
                    self._active_restore_websockets[lease] = (
                        websocket,
                        loop,
                        task,
                        auth,
                        expiry,
                    )
                return
        self._schedule_websocket_termination(
            websocket, loop, task, auth, code=1008, reason="Token expired", lease=lease
        )

    def unregister_authenticated_websocket(self, lease: Optional[int]) -> None:
        if lease is None:
            return
        with self._restore_admission_condition:
            entry = self._active_restore_websockets.pop(lease, None)
            self._restore_admission_condition.notify_all()
        if entry is not None:
            _websocket, _loop, _task, _auth, expiry = entry
            if expiry is not None:
                expiry.cancel()

    def close_websocket(self, websocket, *, code: int, reason: str) -> asyncio.Task:
        """Start closing ``websocket``, or join a close of it already waiting.

        uvicorn writes no frame while the peer's buffer is full, so a close to
        a tab that stopped reading waits for it to read again. The close runs
        in its own task, which no caller cancels: cancelled, the frame is never
        written. A failure is logged here, since a caller may have stopped
        waiting; a caller that awaits the task sees it too.

        Call on the socket's event loop.
        """
        closing = self._close_awaiting_peer(websocket)
        if closing is not None:
            return closing
        key = id(websocket)
        closing = asyncio.ensure_future(websocket.close(code=code, reason=reason))
        self._closes_awaiting_peer[key] = (websocket, closing)

        def _done(task: asyncio.Task) -> None:
            if self._closes_awaiting_peer.get(key, (None, None))[1] is task:
                del self._closes_awaiting_peer[key]
            if not task.cancelled() and task.exception() is not None:
                self._logger.warning(
                    "WebSocket close (%s, code %d) failed: %s",
                    reason,
                    code,
                    task.exception(),
                )

        closing.add_done_callback(_done)
        return closing

    def _close_websockets_of_ended_credentials(
        self, token_public_ids: Iterable[str] = ()
    ) -> None:
        """Close the sockets whose session has ended or whose token is removed.

        Call after the credential change, and for a token after the token
        cache is flushed. A handshake whose check read the old state either
        registered before the count moves here, and is found and closed, or
        registers after and is refused for its stale sample. One that samples
        after reads the new state.

        Args:
            token_public_ids: Removed tokens, whose own sockets close too.
        """
        removed = set(token_public_ids)
        with self._restore_admission_condition:
            self._admission_generation += 1
            ended = [
                (lease, websocket, loop, task, auth)
                for lease, (websocket, loop, task, auth, _expiry) in (
                    self._active_restore_websockets.items()
                )
                if (
                    auth.session_id is not None
                    and auth.session_id not in self.active_session_ids
                )
                or auth.token_public_id in removed
            ]
        for lease, websocket, loop, task, auth in ended:
            self._schedule_websocket_termination(
                websocket,
                loop,
                task,
                auth,
                code=1008,
                reason="Credential ended",
                lease=lease,
            )

    def _schedule_websocket_termination(
        self,
        websocket,
        loop,
        handler_task,
        auth: WebSocketAuth,
        *,
        code: int,
        reason: str,
        lease: Optional[int],
    ) -> None:
        """Run :meth:`_terminate_authenticated_websocket` on the socket's loop.

        A failure is logged with the socket's peer and its token's public id.
        """
        termination = self._terminate_authenticated_websocket(
            websocket, handler_task, code=code, reason=reason, lease=lease
        )
        try:
            future = asyncio.run_coroutine_threadsafe(termination, loop)
        except Exception as exc:
            termination.close()
            self._logger.error(
                "Could not schedule closing a WebSocket (%s; %s): %s",
                self._websocket_log_label(websocket, auth),
                reason,
                exc,
                exc_info=True,
            )
            return
        future.add_done_callback(
            lambda done: self._log_termination_failure(
                done, websocket, auth, code=code, reason=reason
            )
        )

    def _websocket_log_label(self, websocket, auth: WebSocketAuth) -> str:
        """Name a socket for a log line by its peer and its token's public id.

        A session is named only as one, since its id is the cookie value.
        """
        peer = self._get_real_client_ip_ws(websocket)
        if auth.token_public_id is not None:
            return f"{peer}, token {auth.token_public_id}"
        return f"{peer}, a session"

    def _log_termination_failure(
        self, future, websocket, auth: WebSocketAuth, *, code: int, reason: str
    ) -> None:
        """Log what a scheduled close raised, since nothing reads its future.

        A close cancelled with its loop, as at shutdown, is not a failure.
        """
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            self._logger.error(
                "Closing a WebSocket (%s; %s, code %d) failed: %s",
                self._websocket_log_label(websocket, auth),
                reason,
                code,
                exc,
                exc_info=exc,
            )

    def _close_awaiting_peer(self, websocket) -> Optional[asyncio.Task]:
        """The close of ``websocket`` still registered, if there is one."""
        entry = self._closes_awaiting_peer.get(id(websocket))
        if entry is None or entry[0] is not websocket:
            return None
        return entry[1]

    async def _terminate_authenticated_websocket(
        self, websocket, handler_task, *, code: int, reason: str, lease: Optional[int]
    ) -> None:
        """Close one established socket and let its handler end by itself.

        A handler still running ``_RESTORE_SOCKET_EXIT_SECONDS`` after the
        close began is cancelled, unless the close is still waiting on a peer
        that stopped reading. Ending the handler then would close the
        connection without the frame, and the tab picks its next step from the
        frame's reason: it reconnects at once without one. So the handler is
        left until the frame goes out, which hands it its disconnect, or the
        connection ends; once the bound has passed, its lease is released,
        since nothing can be sent on a socket closed from this side, and a
        restore's drain does not wait on that tab.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._RESTORE_SOCKET_EXIT_SECONDS
        # A restore, an expiry, a broadcast and more than one credential end
        # can each reach one socket. Only the first closes it; the rest join
        # its close while it waits, and a second close would raise.
        closing = self._close_awaiting_peer(websocket)
        if (
            closing is None
            and websocket.application_state is not WebSocketState.DISCONNECTED
        ):
            closing = self.close_websocket(websocket, code=code, reason=reason)
        try:
            if closing is not None:
                done, _ = await asyncio.wait(
                    {closing}, timeout=self._RESTORE_SOCKET_EXIT_SECONDS
                )
                if not done:
                    self.unregister_authenticated_websocket(lease)
                    # ponytail: no bound past here. The close ends when the tab
                    # reads or its connection dies, which also bounds the old
                    # transport; add one if lingering handlers ever add up.
                    await asyncio.wait({closing})
                    deadline = loop.time() + self._RESTORE_SOCKET_EXIT_SECONDS
                closing.result()
        finally:
            current = asyncio.current_task()
            if handler_task is not None and handler_task is not current:
                await asyncio.wait(
                    {handler_task}, timeout=max(0.0, deadline - loop.time())
                )
                if not handler_task.done():
                    handler_task.cancel()

    def close_auth_for_restore(
        self, restore_request_lease: Optional[int] = None
    ) -> None:
        """Close admissions and drain authenticated traffic before DB cutover.

        The restore endpoint itself entered through the HTTP middleware, so its
        lease must be removed from the drain set after admissions close. Its
        middleware ``finally`` releases the same id again harmlessly. Every
        other API request remains counted through ``call_next`` and every
        authenticated WebSocket remains counted through handler teardown.

        A timeout raises while leaving admissions closed. Proceeding to a
        whole-file swap without proving that the old authenticated world has
        drained would be fail-open.
        """
        deadline = time.monotonic() + self._RESTORE_DRAIN_TIMEOUT_SECONDS
        with self._restore_admission_condition:
            self._restore_auth_gate_closed = True
            self._admission_generation += 1
            if restore_request_lease is not None:
                self._active_restore_http_leases.discard(restore_request_lease)
            sockets = list(self._active_restore_websockets.items())
            self._restore_admission_condition.notify_all()

        for lease, (websocket, loop, handler_task, auth, _expiry) in sockets:
            if loop.is_closed() or not loop.is_running():
                self.unregister_authenticated_websocket(lease)
                continue
            self._schedule_websocket_termination(
                websocket,
                loop,
                handler_task,
                auth,
                code=1012,
                reason="Database restore in progress",
                lease=lease,
            )

        with self._restore_admission_condition:
            while self._active_restore_http_leases or self._active_restore_websockets:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    http_count = len(self._active_restore_http_leases)
                    websocket_count = len(self._active_restore_websockets)
                    self._logger.critical(
                        "Restore admission drain timed out with %d HTTP request(s) "
                        "and %d WebSocket(s) still active; authentication remains "
                        "closed.",
                        http_count,
                        websocket_count,
                    )
                    raise RuntimeError(
                        "Timed out draining authenticated traffic before database "
                        "restore; authentication remains disabled."
                    )
                self._restore_admission_condition.wait(timeout=remaining)
        if self.on_restore_drained is not None:
            self.on_restore_drained()

    def reopen_auth_after_restore(self) -> None:
        """Re-enable authentication after a fully successful restore."""
        with self._restore_admission_condition:
            self._restore_auth_gate_closed = False
            self._restore_admission_condition.notify_all()

    def is_auth_closed_for_restore(self) -> bool:
        """Return whether authentication is fail-closed for a database restore."""
        with self._restore_admission_condition:
            return self._restore_auth_gate_closed

    @staticmethod
    def _restore_unavailable_response() -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={
                "detail": "Authentication is temporarily unavailable during restore."
            },
            headers={"Retry-After": "5"},
        )

    def record_guest_activity(self, session_id: str, token_public_id: str) -> None:
        """Record or refresh the in-memory last-active timestamp for a guest session.

        Entries are keyed by the owning READ token as well as the session id, so
        the concurrent-session cap in ``count_active_guest_sessions`` is per token.

        Also performs two bounded maintenance operations while the lock is held:
        1. Prune all entries that have been inactive for more than 30 days.
        2. If the cache still exceeds the configured cap after pruning, evict the
           single oldest entry provided it is at least 4 hours old. Such an entry
           is outside the 1-hour active window, so eviction never changes a count.
        """
        now = time.time()
        expire_before = now - self._GUEST_SESSION_INACTIVE_TTL
        evict_before = now - self._GUEST_SESSION_EVICT_MIN_AGE
        with self._guest_sessions_lock:
            # 1. Prune expired entries (inactive for > 30 days).
            expired = [
                sid for sid, ts in self._guest_sessions.items() if ts < expire_before
            ]
            for sid in expired:
                del self._guest_sessions[sid]

            # 2. Cap enforcement: if still over the limit, evict the oldest entry
            #    that is at least 4 hours old so we never silently drop a hot session.
            if len(self._guest_sessions) >= self._guest_max_tracked_sessions:
                oldest_sid = min(
                    self._guest_sessions, key=self._guest_sessions.__getitem__
                )
                if self._guest_sessions[oldest_sid] < evict_before:
                    del self._guest_sessions[oldest_sid]

            self._guest_sessions[(token_public_id, session_id)] = now

    def count_active_guest_sessions(self, token_public_id: str) -> int:
        """Return the number of guest sessions of one token active in the last hour.

        Expired entries (inactive > 30 days) are pruned while the lock is held
        so the dict stays bounded between calls to record_guest_activity().
        """
        now = time.time()
        active_cutoff = now - self._GUEST_SESSION_ACTIVE_TTL
        expire_before = now - self._GUEST_SESSION_INACTIVE_TTL
        with self._guest_sessions_lock:
            expired = [
                sid for sid, ts in self._guest_sessions.items() if ts < expire_before
            ]
            for sid in expired:
                del self._guest_sessions[sid]
            return sum(
                1
                for (tid, _sid), ts in self._guest_sessions.items()
                if tid == token_public_id and ts >= active_cutoff
            )

    def clear_guest_session_tracking(self) -> None:
        """Drop availability-only guest activity when the active library changes."""
        with self._guest_sessions_lock:
            self._guest_sessions = {}

    def _register_session(
        self,
        session_id: str,
        user_id: int,
        token_public_id: Optional[str] = None,
        token_library_uuid: Optional[str] = None,
        token_expires_at: Optional[datetime] = None,
    ) -> None:
        """Record an authenticated session and the token that created it.

        Passing *token_public_id* links the session to that token so
        :meth:`_drop_sessions_for_tokens` can end it if the token is later
        removed, keeping a session's lifetime within its credential's. A
        password login and the seeded desktop session pass ``None`` and are
        unaffected by token removal.

        The link is made on ``UserToken.public_id`` rather than on the integer
        primary key, because the key has to stay meaningful for as long as the
        session does and a deleted row's integer id is handed to the next token
        created (issue #666).
        """
        with self._session_lock:
            self.active_session_ids[session_id] = user_id
            if token_public_id is not None:
                self._sessions_by_token_public_id.setdefault(
                    token_public_id, set()
                ).add(session_id)
                self._token_public_id_by_session[session_id] = token_public_id
                if token_library_uuid is not None:
                    self._library_uuid_by_session[session_id] = token_library_uuid
                if token_expires_at is not None:
                    self._expires_at_by_session[session_id] = token_expires_at

    def _session_cookie_is_secure(self, connection) -> bool:
        """Whether a sign-in on *connection* gets a Secure cookie.

        A login answered over TLS always does, whatever cookie_secure says, so
        an HTTPS listener never hands out a session cookie that can be sent
        back over plain HTTP.
        """
        scheme = getattr(getattr(connection, "url", None), "scheme", None)
        return bool(self._server_config.get("cookie_secure", False)) or scheme in (
            "https",
            "wss",
        )

    def _session_cookie_name(self, connection) -> str:
        """The name a sign-in on *connection* gives its cookie.

        A browser sends a host's cookies to every port, and keeps a Secure
        cookie when plain HTTP sets one of the same name. So the port the
        browser used and the Secure flag are both part of the name, or two
        servers on one host, or HTTP and HTTPS, would share one login. The
        port is written as a number from 1 to 65535 or left out, so nothing a
        client sends can shape the name.
        """
        name = _SESSION_COOKIE
        host = (getattr(connection, "headers", None) or {}).get("host", "")
        port = re.search(r":([0-9]{1,5})\Z", host)
        if port and 1 <= int(port[1]) <= 65535:
            name += f"_{int(port[1])}"
        if self._session_cookie_is_secure(connection):
            name += "_secure"
        return name

    def _live_cookies(self, connection) -> list[tuple[str, LiveSession]]:
        """Each login cookie of *connection* that names a live session here.

        The value decides, never the name: a proxy may change the ``Host`` a
        name is made from. The first one signs the request in. That is the
        name a sign-in on this request would write, so the latest sign-in
        counts, then the other names with Secure ones first, then the old
        name.
        """
        own_name = self._session_cookie_name(connection)
        names = sorted(
            (
                name
                for name in connection.cookies
                if name == _OLD_SESSION_COOKIE
                or _SESSION_COOKIE_PATTERN.fullmatch(name)
            ),
            key=lambda name: (
                name != own_name,
                name == _OLD_SESSION_COOKIE,
                not name.endswith("_secure"),
                name,
            ),
        )
        live = ((name, self._live_session(connection.cookies[name])) for name in names)
        return [(name, session) for name, session in live if session is not None]

    def _cookie_session(self, connection) -> Optional[LiveSession]:
        """The live session that signs *connection* in, or None."""
        live = self._live_cookies(connection)
        return live[0][1] if live else None

    def _live_session(self, session_id: Optional[str]) -> Optional[LiveSession]:
        """The live session a cookie names, or None.

        The one read of the session table for authentication: HTTP, the
        WebSocket handshake and check-session all ask it, so a session made
        from an expiring token stops working everywhere at once. An expired
        session is forgotten here, which also closes any socket it opened that
        its expiry timer has not.

        The session and its limits are read once, together. The middleware
        records them when it lets the request in, and later checks use that
        record.
        """
        if not session_id:
            return None
        with self._session_lock:
            user_id = self.active_session_ids.get(session_id)
            expires_at = self._expires_at_by_session.get(session_id)
            token_public_id = self._token_public_id_by_session.get(session_id)
            library_uuid = self._library_uuid_by_session.get(session_id)
        if user_id is None:
            return None
        if expires_at is None or expires_at > datetime.now(timezone.utc):
            return LiveSession(
                session_id, user_id, token_public_id, library_uuid, expires_at
            )
        self._logger.info(
            "Session from token %s ended: the token expired at %s.",
            token_public_id,
            expires_at,
        )
        self._forget_session(session_id)
        return None

    def _forget_session(self, session_id: str) -> None:
        """Forget a single session and its token link (used by logout)."""
        with self._session_lock:
            ended = self.active_session_ids.pop(session_id, None) is not None
            token_public_id = self._token_public_id_by_session.pop(session_id, None)
            self._library_uuid_by_session.pop(session_id, None)
            self._expires_at_by_session.pop(session_id, None)
            if token_public_id is not None:
                sessions = self._sessions_by_token_public_id.get(token_public_id)
                if sessions is not None:
                    sessions.discard(session_id)
                    if not sessions:
                        del self._sessions_by_token_public_id[token_public_id]
        # Logout is public and takes any cookie; a sweep for one that named no
        # session would refuse every handshake in flight for nothing.
        if ended:
            self._close_websockets_of_ended_credentials()

    def _drop_sessions_for_tokens(self, token_public_ids: Iterable[str]) -> int:
        """End every session created from one of *token_public_ids*.

        Sessions created by any other credential are left untouched. Returns
        the number of sessions ended.
        """
        dropped = 0
        with self._session_lock:
            for token_public_id in token_public_ids:
                for session_id in self._sessions_by_token_public_id.pop(
                    token_public_id, set()
                ):
                    self._token_public_id_by_session.pop(session_id, None)
                    self._library_uuid_by_session.pop(session_id, None)
                    self._expires_at_by_session.pop(session_id, None)
                    if self.active_session_ids.pop(session_id, None) is not None:
                        dropped += 1
        self._close_websockets_of_ended_credentials()
        return dropped

    def _confirm_session_token_still_exists(
        self, session_id: str, token_public_id: str
    ) -> None:
        """Undo a just-registered session if its token was removed mid-login.

        A session stays within the lifetime of the token that created it.
        Verifying a token takes a bcrypt call per candidate row plus a database
        round trip, so a removal can land between the read that matched the
        token and :meth:`_register_session`, which is before this session
        exists for that removal's sweep to find.

        Re-reading the row *after* registering settles that ordering rather
        than narrowing it. ``_session_lock`` totally orders this registration
        against the removal's :meth:`_drop_sessions_for_tokens` sweep, so there
        are exactly two cases:

        * If the session is registered before the sweep, the sweep finds and
          ends it.
        * Otherwise the sweep ran first. The sweep runs only after
          ``run_task(remove_token)`` has returned, so the delete had already
          committed before the registration, and therefore before this re-read
          starts - so this re-read cannot see the row and ends the session
          here.

        There is no third ordering, so exactly one of the two always fires.

        Note what the second case does **not** depend on: it needs only
        "a read that starts after a commit observes it", which holds for the
        writer queue and equally for a WAL read on the read path (§16.4). It is
        therefore safe if this read is ever moved off ``run_task``. What it does
        depend on is the sweep running *after* the delete has committed, and on
        registration and sweep sharing ``_session_lock``. Do not reorder either.

        The re-read matches on ``public_id``, so "the same token" means the same
        token and not merely the same rowid: an integer id can be reissued to a
        replacement token between the match and this read, which would let a
        removed credential's session survive by answering to its successor.
        """
        token = self._db.run_task(
            lambda session, pid=token_public_id: session.exec(
                select(UserToken).where(UserToken.public_id == pid)
            ).first(),
            priority=DBPriority.IMMEDIATE,
        )
        # The same ordering settles a token that was pinned to one library
        # mid-login (set_token_libraries commits, then sweeps): a session
        # registered with no pin is only right while its token still follows
        # the active library.
        with self._session_lock:
            pinned = session_id in self._library_uuid_by_session
        if token is not None and (pinned or token_follows_active_library(token)):
            return
        self._forget_session(session_id)
        self._logger.warning(
            "Discarded a session for token %s: the token was removed, or "
            "pinned to one library, while the sign-in was in progress.",
            token_public_id,
        )
        raise HTTPException(status_code=401, detail="Invalid token")

    def _confirm_session_password_still_current(
        self, session_id: str, password_hash: str
    ) -> None:
        """Undo a just-registered session if its password changed mid-login.

        The password half of :meth:`_confirm_session_token_still_exists`, and it
        settles the ordering the same way: a password change or removal commits
        first and runs :meth:`_clear_all_sessions` after, so that clear ends a
        session registered before it, and this read sees the new row for one
        registered later. Every stored hash has its own salt, so an equal hash
        means the password was not set again in between.
        """
        user = self.get_user()
        if user is not None and user.password_hash == password_hash:
            return
        self._forget_session(session_id)
        self._logger.warning(
            "Discarded a password session: the password was changed or removed "
            "while the sign-in was in progress."
        )
        raise HTTPException(status_code=401, detail="Invalid password")

    def _clear_all_sessions(self) -> None:
        """End every active session, including the seeded desktop session.

        Used by the credential-changing paths (password change, password
        removal), where no existing session should survive.
        """
        with self._session_lock:
            self.active_session_ids = {}
            self._sessions_by_token_public_id = {}
            self._token_public_id_by_session = {}
            self._library_uuid_by_session = {}
            self._expires_at_by_session = {}
        self._close_websockets_of_ended_credentials()

    def reset_after_restore(self) -> None:
        """Drop every piece of in-memory authentication state after a restore.

        A full restore replaces the whole database file. Everything this
        service holds in memory was derived from the *previous* file and now
        describes rows that either no longer exist or belong to someone else:

        * the token cache would keep authenticating verified tokens for the
          rest of its TTL, including tokens absent from the restored database;
        * ``active_session_ids`` and the session maps would keep authenticating
          sessions established before the swap, against an owner account the
          restore may have replaced;
        * the in-memory guest-session counters would keep describing
          ``guest_session`` rows the swap rolled back;
        * ``user`` / ``username`` / ``password_hash`` are a cache of the owner
          row, and a restore can roll the account back to different
          credentials, so they are re-read from the restored database.

        Requiring a fresh sign-in is the correct outcome, not a cost: restore
        is owner-only, and the identities the surviving state names have moved.

        The desktop shell's pre-authenticated session is re-seeded afterwards.
        It is not a stored credential - the shell mints it per launch and the
        server only registers it - so re-registering it against the restored
        owner is the honest equivalent of the sign-in every other client has to
        redo, and it does not leave the local window stranded until a restart.

        **This is not made redundant by ``UserToken.public_id``.** A restored
        snapshot brings back its *own* ``public_id`` values, so a public id this
        process still remembers can be absent from the restored database, or -
        for a snapshot taken from this same vault - present and pointing at a
        token row whose other columns have since changed. Never-reused ids stop
        an id from silently naming a *different* token; they cannot make
        in-memory state that outlived a whole-file swap correct. Both halves of
        issue #666 are needed.

        Clearing itself touches only in-memory dictionaries. The two database
        reads that follow it (``ensure_user`` and, when the desktop shell is
        running, ``seed_desktop_session``) go through the ordinary writer queue,
        which is why this must be called from the restore path only *after*
        ``run_control_task(_do_swap)`` has returned - the swap has released
        ``exclusive_engine_access()`` by then and the engine has been
        re-created. Calling it from inside the swap would deadlock the request
        path (see ``services/restore/full_restore.py``).
        """
        self._flush_token_cache()
        self._clear_all_sessions()
        with self._guest_sessions_lock:
            self._guest_sessions = {}
        self._desktop_session_token = None
        self._logger.info(
            "Cleared the token cache and every session after a database "
            "restore; clients must sign in again."
        )
        self.ensure_user()
        self.seed_desktop_session()

    def ensure_secure_when_required(self, request: Request):
        if not self._server_config.get("require_ssl", False):
            return
        if request.url.scheme == "https":
            return
        # require_ssl governs the *external* surface only. The Electron desktop
        # window always reaches the backend over a plain-HTTP loopback connection
        # by design (require_ssl drives the separate external listener, not this
        # one), and a standalone HTTPS-only server never serves plaintext at all.
        # So a local/loopback client must not be forced onto HTTPS - only a
        # genuinely remote plaintext request is rejected.
        if is_local_ip(self._get_real_client_ip(request)):
            return
        raise HTTPException(
            status_code=403,
            detail="HTTPS is required for this operation.",
        )

    def real_client_ip(self, request: Request) -> str:
        """Return the request's real client IP (walking trusted-proxy hops).

        Public entry point for the authorization gate's ``LOCAL_OWNER_ONLY``
        locality check (:mod:`pixlstash.authz.gate`), which is a legitimate second
        caller and must not reach into a private method. Internal auth callers use
        the private alias below.
        """
        trusted = self._server_config.get("trusted_proxies", [])
        return get_real_client_ip(request, trusted)

    @property
    def allow_remote_host_ops(self) -> bool:
        """Whether a remote authenticated owner may reach the §16.3
        ``LOCAL_OWNER_ONLY`` host-capability routes (default ``False``).

        Dedicated flag for the host-ops locality gate. It is deliberately NOT
        ``require_local_for_write`` (the §16.3 debate refused to couple
        remote-login and remote-host-ops risk): enabling remote logins must not
        implicitly hand a remote caller the server's host-filesystem authority.
        It never loosens the ``LOOPBACK_OWNER_ONLY`` red-line routes.
        """
        return bool(self._server_config.get("allow_remote_host_ops", False))

    def _get_real_client_ip(self, request: Request) -> str:
        return self.real_client_ip(request)

    def _get_real_client_ip_ws(self, websocket) -> str:
        """Return the real client IP for a WebSocket handshake.

        Mirrors :meth:`_get_real_client_ip` for the WS object, which exposes the
        direct peer as ``websocket.client.host`` and forwarded hops in the
        handshake headers. Falls back to loopback when the client is unknown.
        """
        direct_ip = (
            websocket.client.host if getattr(websocket, "client", None) else "127.0.0.1"
        )
        trusted = self._server_config.get("trusted_proxies", [])
        if direct_ip not in trusted:
            return direct_ip
        forwarded_for = websocket.headers.get("X-Forwarded-For", "")
        hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
        for hop in reversed(hops):
            if hop not in trusted:
                return hop
        return direct_ip

    def _require_local_for_write(self, http_request: Optional[Request]) -> None:
        """Raise 403 if require_local_for_write is enabled and the client is not on the local network."""
        if not self._server_config.get("require_local_for_write", True):
            return
        if http_request is None:
            return  # programmatic call (e.g. tests) - treat as local
        client_ip = self._get_real_client_ip(http_request)
        if not is_local_ip(client_ip):
            raise HTTPException(
                status_code=403,
                detail="Full access is restricted to local network connections. Use a share token for remote access.",
            )

    def _require_loopback_for_registration(
        self, http_request: Optional[Request]
    ) -> None:
        """Raise 403 if a first-owner registration is attempted from a non-loopback host.

        Claiming the (empty) owner account by setting its username/password the
        first time must only ever happen from the local desktop window, i.e. over
        loopback. ``is_local_ip`` is deliberately **not** used here: it treats the
        whole RFC 1918 LAN as "local", which would let any co-network device
        register the owner account before the legitimate user does and take over
        the entire library. Pin to loopback so the LAN cannot claim the account.
        """
        if http_request is None:
            return  # programmatic call (e.g. tests) - treat as loopback
        client_ip = self._get_real_client_ip(http_request)
        if not is_loopback_ip(client_ip):
            self._logger.warning(
                "Rejected first-owner registration from non-loopback IP %s.",
                client_ip,
            )
            if os.environ.get("PIXLSTASH_IN_DOCKER", "") == "1":
                # Inside a container the host's traffic arrives as the bridge
                # gateway IP, never loopback, so the in-browser first-run setup
                # can never pass this guard. The guard itself must stay exactly
                # this strict (under Docker's userland proxy a LAN attacker is
                # indistinguishable from the operator by IP); instead, tell the
                # operator the supported provisioning path.
                detail = (
                    "Initial setup cannot be completed through a Docker "
                    "network. Set the PIXLSTASH_INITIAL_USERNAME and "
                    "PIXLSTASH_INITIAL_PASSWORD environment variables on the "
                    "container and restart it to provision the owner account "
                    "(then unset them). Alternatively, log in from inside the "
                    "container over loopback using 'docker exec'."
                )
            else:
                detail = (
                    "Initial setup must be completed from the device running PixlStash."
                )
            raise HTTPException(status_code=403, detail=detail)

    def _validate_bcrypt_password_length(self, password: Optional[str]):
        if password is None:
            return
        try:
            byte_length = len(password.encode("utf-8"))
        except Exception:
            byte_length = len(password)
        if byte_length > 72:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Password cannot be longer than 72 bytes. "
                    "Truncate or shorten the password and try again."
                ),
            )

    def get_user(self) -> Optional[User]:
        """Return the (single) owner user row, or None if the account row is absent.

        Runs on the **read** path (``run_immediate_read_task``), not the
        serialised writer queue. ``DBPriority.IMMEDIATE`` only reordered the
        queue; the writer still finished the in-flight task's session first, so
        every authenticated request paid the tail of whatever background batch
        was committing (issue #651). See ``docs/backend_architecture.md`` §16.
        """
        return self._db.run_immediate_read_task(
            lambda session: session.exec(select(User)).first()
        )

    def ensure_user(self) -> User:
        def ensure_user(session: Session):
            user = session.exec(select(User)).first()
            if user:
                if getattr(user, "max_vram_gb", None) is None:
                    user.max_vram_gb = default_max_vram_gb()
                    session.add(user)
                    session.commit()
                    session.refresh(user)
                return user

            user = User(
                max_vram_gb=default_max_vram_gb(),
            )
            session.add(user)
            session.commit()
            session.refresh(user)
            return user

        user = self._db.run_task(ensure_user, priority=DBPriority.IMMEDIATE)
        self.user = user
        self.password_hash = user.password_hash if user else None
        self.username = user.username if user else None
        return user

    # Env var the Electron desktop shell uses to hand the server a
    # pre-authenticated owner session token (see seed_desktop_session).
    DESKTOP_SESSION_ENV = "PIXLSTASH_DESKTOP_SESSION"
    # Env vars a headless install (Docker, a remote server) uses to provision
    # the initial owner credentials at startup (see claim_owner_from_env).
    # These constants hold the *names* of the env vars, not any credential;
    # they are deliberately not named *_USERNAME_/_PASSWORD_ so CodeQL's
    # clear-text-logging heuristic doesn't misread logging them as leaking a
    # secret (it classifies any *password*/*username*-named symbol as a
    # sensitive source regardless of value).
    INITIAL_OWNER_LOGIN_ENV = "PIXLSTASH_INITIAL_USERNAME"
    INITIAL_OWNER_AUTH_ENV = "PIXLSTASH_INITIAL_PASSWORD"
    # Minimum accepted length for an env-provisioned password, matching
    # LoginRequest's ``min_length=8`` floor: a shorter env password would claim
    # an account whose credentials the login endpoint itself rejects (422),
    # locking the operator out.
    INITIAL_PASSWORD_MIN_LEN = 8
    # Minimum accepted length of the desktop session token. The shell ships a
    # 32-byte token rendered as 64 hex chars; 32 is the documented floor of that
    # contract (see seed_desktop_session and ServerProcess.ts).
    DESKTOP_SESSION_MIN_LEN = 32

    def seed_desktop_session(self) -> Optional[str]:
        """Register a pre-authenticated owner session for the local desktop app.

        When PixlStash runs inside the Electron desktop shell, the shell
        generates a high-entropy token once per launch, passes it to the server
        via the ``PIXLSTASH_DESKTOP_SESSION`` env var, and injects the same value
        as the ``session_id`` cookie in its own ``BrowserWindow``.  Seeding the
        token into :attr:`active_session_ids` here means the local window opens
        straight into the library with no login/registration prompt.

        This affects only the loopback owner: remote browsers and API clients
        present a *different* cookie/token and continue to authenticate via the
        normal password login (:meth:`login`) or share tokens.  Returns the
        seeded token, or ``None`` when no (valid) token was supplied.
        """
        token = os.environ.get(self.DESKTOP_SESSION_ENV, "").strip()
        if not token:
            return None
        # Guard against a weak/guessable token leaking owner access. The shell
        # (electron/src/backend/ServerProcess.ts) supplies a 32-byte random token
        # as 64 hex chars, so the documented contract is 32+ chars. Pin the floor
        # to that contract (DESKTOP_SESSION_MIN_LEN) rather than an arbitrary 16,
        # so a regression in the shell's generator to a shorter token is rejected
        # instead of accepted as a full-owner credential.
        if len(token) < self.DESKTOP_SESSION_MIN_LEN:
            self._logger.warning(
                "Ignoring %s: token too short (got %d chars, expected >=%d).",
                self.DESKTOP_SESSION_ENV,
                len(token),
                self.DESKTOP_SESSION_MIN_LEN,
            )
            return None
        user = self.ensure_user()
        if not user or user.id is None:
            self._logger.error(
                "Could not seed desktop session: failed to ensure an owner user."
            )
            return None
        self._register_session(token, user.id)
        self._desktop_session_token = token
        self._logger.info(
            "Seeded a pre-authenticated desktop session for the local owner."
        )
        return token

    def claim_owner_from_env(self) -> bool:
        """Claim or finish the owner account from env-provided credentials.

        Headless installs (Docker in particular) can never satisfy the
        loopback-only first-owner registration gate
        (:meth:`_require_loopback_for_registration`): inside a container, host
        traffic arrives as the bridge-gateway IP, so the in-browser first-run
        setup is unreachable by design. The IP guard must stay that strict -
        under Docker's userland proxy a LAN attacker is indistinguishable from
        the operator by IP - so instead the operator provisions the initial
        credentials via the ``PIXLSTASH_INITIAL_USERNAME`` /
        ``PIXLSTASH_INITIAL_PASSWORD`` env vars. This startup chokepoint claims
        the account with them before the server accepts requests, removing the
        racing window entirely.

        Hard rules:

        - An **already-claimed account is never modified** - stale env vars on
          a later restart must not become a takeover vector; they are ignored
          with an INFO log. An account with only a password or only a username
          is finished only when the matching variable proves that half
          (:meth:`_claim_owner`).
        - Exactly one of the two vars set is a configuration error: warn
          loudly, claim nothing.
        - The password passes the same bcrypt 72-byte validation as every
          other claim path, plus the login endpoint's 8-character floor.

        Returns:
            True when the account was claimed from the env vars.
        """
        username = os.environ.get(self.INITIAL_OWNER_LOGIN_ENV, "").strip()
        # Strip to mirror LoginRequest's whitespace-stripping validator -
        # otherwise an env password with stray whitespace could never log in.
        password = os.environ.get(self.INITIAL_OWNER_AUTH_ENV, "").strip()
        if not username and not password:
            return False
        if bool(username) != bool(password):
            self._logger.warning(
                "Ignoring initial owner credentials: only %s is set. Both %s "
                "and %s must be set (non-empty) to provision the owner "
                "account; nothing was claimed.",
                self.INITIAL_OWNER_LOGIN_ENV
                if username
                else self.INITIAL_OWNER_AUTH_ENV,
                self.INITIAL_OWNER_LOGIN_ENV,
                self.INITIAL_OWNER_AUTH_ENV,
            )
            return False

        user = self.ensure_user()
        if user.username and user.password_hash:
            self._logger.info(
                "Ignoring %s/%s: the owner account is already claimed. These "
                "variables only provision an unclaimed account on first "
                "startup and should be unset now.",
                self.INITIAL_OWNER_LOGIN_ENV,
                self.INITIAL_OWNER_AUTH_ENV,
            )
            return False

        try:
            self._validate_bcrypt_password_length(password)
        except HTTPException as exc:
            self._logger.error(
                "Refusing to claim the owner account from %s: %s Nothing was "
                "claimed; fix the password and restart.",
                self.INITIAL_OWNER_AUTH_ENV,
                exc.detail,
            )
            return False
        if len(password) < self.INITIAL_PASSWORD_MIN_LEN:
            self._logger.error(
                "Refusing to claim the owner account from %s: the password "
                "must be at least %d characters (the login endpoint enforces "
                "this floor, so a shorter password could never log in). "
                "Nothing was claimed; fix the password and restart.",
                self.INITIAL_OWNER_AUTH_ENV,
                self.INITIAL_PASSWORD_MIN_LEN,
            )
            return False

        if self._claim_owner(user, username, password) is None:
            self._logger.warning(
                "Did not claim the owner account from %s/%s: they do not match "
                "the username or password the account already has, or another "
                "path claimed it while startup provisioning ran. The existing "
                "credentials are untouched.",
                self.INITIAL_OWNER_LOGIN_ENV,
                self.INITIAL_OWNER_AUTH_ENV,
            )
            return False
        self._logger.info(
            "Claimed the owner account as %r from %s/%s. Initial setup is "
            "complete - unset these environment variables now; they are no "
            "longer needed, and leaving them set exposes the initial password "
            "in the container/process environment.",
            username,
            self.INITIAL_OWNER_LOGIN_ENV,
            self.INITIAL_OWNER_AUTH_ENV,
        )
        return True

    def _claim_owner(self, user: User, username: str, password: str) -> Optional[User]:
        """Store what the owner account still lacks: a username, a password or both.

        What is already set is checked and never replaced: a stored username
        must equal ``username``, a stored password must verify. The caller has
        already decided that this client may claim the account at all.

        Args:
            user: The owner row as the caller read it.
            username: The username to store, or to check against the stored one.
            password: The password to store, or to check against the stored one.

        Returns:
            The completed owner row, or None when a check failed or the row
            changed meanwhile. None leaves the row as it was.
        """
        checked = (user.username, user.password_hash)
        if user.username and username != user.username:
            return None
        if user.password_hash:
            if not bcrypt.verify(password, user.password_hash):
                return None
            hashed_password = user.password_hash
        else:
            hashed_password = bcrypt.hash(password)

        def set_credentials(session: Session):
            # The hub runs this in the caller's thread, and SQLite takes no
            # lock for a read. Taking the write lock first makes the compare
            # and the write one step: a second claim waits here, then reads
            # what the first one stored.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            db_user = session.exec(select(User)).first()
            if db_user is None:
                db_user = User(max_vram_gb=default_max_vram_gb())
            # Another claim was first, or the password changed since the check
            # above and has not been proven.
            if (db_user.username, db_user.password_hash) != checked:
                return None
            db_user.username = username
            db_user.password_hash = hashed_password
            session.add(db_user)
            session.commit()
            session.refresh(db_user)
            return db_user

        claimed = self._db.run_task(set_credentials, priority=DBPriority.IMMEDIATE)
        if claimed is None:
            self._logger.warning("Owner claim raced; keeping the first change.")
            return None
        self.user = claimed
        self.username = claimed.username
        self.password_hash = claimed.password_hash
        return claimed

    def set_password_hash(self, hashed_password: str):
        def update_user(session: Session):
            user = session.exec(select(User)).first()
            if user is None:
                user = User(max_vram_gb=default_max_vram_gb())
            user.password_hash = hashed_password
            session.add(user)
            session.commit()
            session.refresh(user)
            return user

        user = self._db.run_task(update_user, priority=DBPriority.IMMEDIATE)
        self.password_hash = user.password_hash
        self.user = user
        return user

    def set_username(self, username: str):
        def update_user(session: Session):
            user = session.exec(select(User)).first()
            if user is None:
                user = User(max_vram_gb=default_max_vram_gb())
            user.username = username
            session.add(user)
            session.commit()
            session.refresh(user)
            return user

        user = self._db.run_task(update_user, priority=DBPriority.IMMEDIATE)
        self.username = user.username
        self.user = user
        return user

    def remove_password_hash(self):
        self._logger.info("Removing stored password hash from user database.")

        def clear_user(session: Session):
            user = session.exec(select(User)).first()
            if user is None:
                return None
            user.password_hash = None
            user.username = None
            session.add(user)
            session.commit()
            session.refresh(user)
            return user

        user = self._db.run_task(clear_user, priority=DBPriority.IMMEDIATE)
        self.user = user
        self.password_hash = None
        self.username = None
        self._clear_all_sessions()
        removed_any = False
        if "PASSWORD_HASH" in self._server_config:
            del self._server_config["PASSWORD_HASH"]
            removed_any = True
        if "USERNAME" in self._server_config:
            del self._server_config["USERNAME"]
            removed_any = True
        # Persist whenever either key was removed - previously the write was
        # nested under the USERNAME branch, so removing only PASSWORD_HASH left
        # the stale hash on disk.
        if removed_any:
            persist_server_config(self._server_config_path, self._server_config)
        return user

    def token_from_value(self, token_value: str) -> Optional[UserToken]:
        """Public wrapper for validating a raw token value.

        Looks up and returns the matching UserToken, or None if the value is
        invalid or expired.  Callers outside this module (e.g. share endpoints)
        should use this method rather than the private ``_token_from_value``.

        Args:
            token_value: The raw token string to validate.

        Returns:
            Matching UserToken or None.
        """
        return self._token_from_value(token_value)

    def _token_from_value(self, token_value: str) -> Optional[UserToken]:
        """Validate a raw token value using prefix-indexed lookup; return the
        matching UserToken or None.  Legacy tokens without a token_prefix are
        checked with full iteration as a backward-compatible fallback.

        Results are cached for _TOKEN_CACHE_TTL seconds to avoid a bcrypt call
        on every request (bcrypt is intentionally slow ~200 ms).

        Revocation safety: the DB candidate fetch is the authority and runs on
        the read path (issue #651), so it always observes an already-committed
        revocation - every removal path commits *before* calling
        :meth:`_flush_token_cache`, and under WAL a read that starts after that
        commit sees it. The one ordering that would slip through is a lookup
        that read the row *before* the delete committed and installed it in the
        cache *after* the flush, which the cache fast path would then serve for
        the rest of the TTL without consulting the database. The epoch is
        sampled before the read and re-checked before the write to rule that
        out.
        """
        if not token_value:
            return None

        # Fast path: check in-memory cache first.
        digest = hashlib.sha256(token_value.encode()).hexdigest()
        now_mono = time.monotonic()
        # The epoch is sampled before the database read below, so any removal
        # that lands from here on moves the epoch and blocks the write.
        cached, epoch_at_start = self._cached_token(digest, now_mono)
        if cached is not None:
            return cached
        if self._recently_unmatched(digest, now_mono):
            return None

        user = self.get_user()
        if user is None:
            return None

        prefix = token_value[:8]

        def fetch_candidates(session: Session, user_id: int, prefix: str):
            return session.exec(
                select(UserToken).where(
                    UserToken.user_id == user_id, UserToken.token_prefix == prefix
                )
            ).all()

        # Read path, not the writer queue - see get_user (issue #651).
        tokens = self._db.run_immediate_read_task(fetch_candidates, user.id, prefix)
        now = datetime.now(timezone.utc)
        token = _first_verified(tokens, token_value, now)
        legacy = token is None
        if legacy:
            token = self._verify_legacy_token(user.id, token_value, now)
        if token is None:
            # Tokens are minted with fresh random values, and older ones are
            # copied in only at start-up, so a value that matches nothing now
            # will not match later.
            with self._token_cache_lock:
                self._unmatched_token_digests[digest] = now_mono + self._TOKEN_CACHE_TTL
                if len(self._unmatched_token_digests) > 1000:
                    self._unmatched_token_digests.pop(
                        next(iter(self._unmatched_token_digests))
                    )
            return None
        # A legacy row gets its prefix, so it leaves the slow path for good.
        self._record_token_last_used(token.id, prefix if legacy else None)
        # Populate cache so subsequent requests skip bcrypt - but only
        # if no revocation landed while we were reading/verifying. A
        # token this lookup saw as live may have been deleted in the
        # meantime; caching it then would keep a revoked token working
        # for up to _TOKEN_CACHE_TTL, defeating the synchronous flush
        # that delete_token/update_token/revoke_tokens_for_resource do.
        with self._token_cache_lock:
            if self._token_cache_epoch == epoch_at_start:
                self._token_cache[digest] = (
                    token,
                    now_mono + self._TOKEN_CACHE_TTL,
                )
                # Evict entries beyond a reasonable cap to bound memory use.
                if len(self._token_cache) > 1000:
                    self._token_cache.pop(next(iter(self._token_cache)))
            else:
                self._logger.info(
                    "Not caching token id=%s: a token revocation raced "
                    "this lookup. The next request re-reads the database.",
                    token.id,
                )
        return token

    def _cached_token(
        self, digest: str, now_mono: float
    ) -> tuple[Optional[UserToken], int]:
        """The cached, unexpired token whose value hashes to *digest*, or None,
        and the revocation epoch read with it."""
        with self._token_cache_lock:
            epoch = self._token_cache_epoch
            cached = self._token_cache.get(digest)
            if cached is not None:
                token_obj, expires_mono = cached
                if now_mono < expires_mono:
                    # Validate token hasn't been expired server-side either.
                    if not is_token_expired(token_obj):
                        return token_obj, epoch
                # Cache entry stale - remove and fall through to verification.
                self._token_cache.pop(digest, None)
        return None, epoch

    def _recently_unmatched(self, digest: str, now_mono: float) -> bool:
        """Whether the value hashing to *digest* matched no token when it was
        last checked, within _TOKEN_CACHE_TTL and since the last flush."""
        with self._token_cache_lock:
            expires_mono = self._unmatched_token_digests.get(digest)
            if expires_mono is None:
                return False
            if now_mono < expires_mono:
                return True
            del self._unmatched_token_digests[digest]
            return False

    async def _token_from_value_off_loop(self, token_value: str) -> Optional[UserToken]:
        """:meth:`_token_from_value` for async code. A cached token is answered
        on the loop; a check that would run bcrypt and read the hub runs on a
        worker thread, so it stalls no other request."""
        if not token_value:
            return None
        digest = hashlib.sha256(token_value.encode()).hexdigest()
        now_mono = time.monotonic()
        cached, _epoch = self._cached_token(digest, now_mono)
        if cached is not None:
            return cached
        if self._recently_unmatched(digest, now_mono):
            return None
        return await anyio.to_thread.run_sync(
            self._token_from_value,
            token_value,
            limiter=_loop_limiter(_token_check_limiter, _TOKEN_CHECK_THREADS),
        )

    def _verify_legacy_token(
        self, user_id: int, token_value: str, now: datetime
    ) -> Optional[UserToken]:
        """Match *token_value* against tokens minted before migration 0034.

        Those rows carry no ``token_prefix`` (only the hash is stored, so it
        cannot be filled in) and each costs a bcrypt call. Asked only when no
        prefixed token matched, so a current token never pays for them; an
        unknown token pays one call per legacy row. A legacy token that matches
        gets its prefix written by the caller and leaves this path for good.
        Not rate-limited on purpose: a limit junk tokens could exhaust would
        lock a real legacy token out. ``log_legacy_tokens`` names the cost at
        start-up.
        """

        def fetch_legacy(session: Session, uid: int):
            return session.exec(
                select(UserToken).where(
                    UserToken.user_id == uid, UserToken.token_prefix.is_(None)
                )
            ).all()

        tokens = self._db.run_immediate_read_task(fetch_legacy, user_id)
        return _first_verified(tokens, token_value, now)

    def log_legacy_tokens(self) -> int:
        """Warn about tokens from before prefixes, which slow every unknown token.

        Returns:
            How many there are.
        """

        def count(session: Session) -> int:
            return len(
                session.exec(
                    select(UserToken.id).where(UserToken.token_prefix.is_(None))
                ).all()
            )

        legacy = self._db.run_immediate_read_task(count)
        if legacy:
            self._logger.warning(
                "%d API token(s) date from before token prefixes: every request "
                "with an unknown token checks each of them, which is slow. "
                "Regenerating them (Settings, API tokens) removes that cost; "
                "using one once also does.",
                legacy,
            )
        return legacy

    def _flush_token_cache(self) -> None:
        """Drop every remembered token check and invalidate in-flight lookups.

        The single invalidation chokepoint. Every path that removes or changes
        a token (``delete_token``, ``update_token``,
        ``revoke_tokens_for_resource``) calls this *after* its change has
        committed, so the next request re-reads the database and sees it.

        Bumping ``_token_cache_epoch`` under the same lock is what makes that
        sound: a lookup already in flight sampled the epoch before its read and
        will refuse to install its result now that the epoch has moved.
        Clearing without bumping would leave that lookup free to write the row
        it read moments ago straight back into the cache, keeping a revoked
        token authenticating for the full cache TTL.
        """
        with self._token_cache_lock:
            self._token_cache.clear()
            self._unmatched_token_digests.clear()
            self._token_cache_epoch += 1

    def _record_token_last_used(
        self, token_id: int, prefix: Optional[str] = None
    ) -> None:
        """Queue a token's ``last_used_at`` refresh off the request's critical path.

        ``last_used_at`` is a display-only hygiene signal (shown by
        :meth:`list_tokens` and the Settings account panel); **nothing in the
        authentication or authorization path reads it**, and it carries neither
        revocation nor expiry state - those live in the row's existence and in
        ``expires_at``, both of which are re-read from the database on every
        cache miss. So it is deliberately fire-and-forget: the request no longer
        waits for the serialised writer queue to reach it (issue #651). The cost
        is bounded freshness on the timestamp, and a failed write is logged
        rather than swallowed.

        Args:
            token_id: Primary key of the ``UserToken`` that just authenticated.
            prefix: Its ``token_prefix``, to write on a legacy row that has
                none. Losing that write costs only speed: the row stays on the
                slow path until its next use.
        """

        def update_last_used(session: Session, tid: int):
            db_token = session.get(UserToken, tid)
            if db_token is not None:
                db_token.last_used_at = datetime.now(timezone.utc)
                if prefix is not None and db_token.token_prefix is None:
                    db_token.token_prefix = prefix
                session.add(db_token)
                session.commit()

        future = self._db.submit_task(
            update_last_used, token_id, priority=DBPriority.LOW
        )
        future.add_done_callback(
            lambda done: self._log_last_used_result(token_id, done)
        )

    def _log_last_used_result(self, token_id: int, future) -> None:
        """Log a failed background ``last_used_at`` refresh (never raises).

        Runs as a ``Future`` done-callback on the DB writer thread, so it must
        not propagate: an exception here would be swallowed by the executor with
        no trace, which is exactly what this callback exists to prevent.
        """
        try:
            exc = future.exception()
        except Exception as callback_exc:
            self._logger.warning(
                "Could not determine the outcome of the last_used_at refresh "
                "for token id=%s: %s. Authentication is unaffected; the "
                "timestamp shown in Settings may be stale.",
                token_id,
                callback_exc,
            )
            return
        if exc is not None:
            self._logger.warning(
                "Background last_used_at refresh failed for token id=%s: %s. "
                "Authentication is unaffected (last_used_at is display-only), "
                "but the timestamp shown in Settings may be stale.",
                token_id,
                exc,
            )

    def source_refusal(
        self, token: UserToken, client_ip: str, method: str, path: str
    ) -> Optional[str]:
        """Why *token* is refused from *client_ip*, or None when it is not.

        Only a source-bound token (``bound_address`` set, today only the
        ComfyUI link token) is ever refused here. A pending one is bound by
        the request :data:`TOKEN_BIND_CHECK` names, to that request's address,
        and refused for anything else.
        """
        bound = token.bound_address
        if bound is None:
            return None
        if bound == TOKEN_BIND_PENDING:
            if (method, path) != TOKEN_BIND_CHECK:
                self._logger.warning(
                    "Refused unbound link token %s for %s %s from %s: it is "
                    "good only for the link check until that binds it.",
                    token.public_id,
                    method,
                    path,
                    client_ip,
                )
                return "This key is not linked yet."
            bound = self._bind_token(token.id, client_ip)
            if bound is None:
                # Revoked while it was being bound (a concurrent unlink):
                # nothing to bind, and no refusal worth recording.
                return "This key is not linked yet."
        if bound == client_ip:
            return None
        self.bound_token_refusals[token.public_id] = client_ip
        self._logger.warning(
            "Refused token %s from %s: it only works from %s, the address of "
            "the ComfyUI it was linked to.",
            token.public_id,
            client_ip,
            bound,
        )
        return "This key only works from the ComfyUI it was linked to."

    def _bind_token(self, token_id: int, client_ip: str) -> Optional[str]:
        """Bind a pending token to *client_ip*; return the address it is bound
        to now, which is another one when a concurrent request won."""

        def bind(session: Session):
            token = session.get(UserToken, token_id)
            if token is None:
                return None
            if token.bound_address == TOKEN_BIND_PENDING:
                token.bound_address = client_ip
                session.add(token)
                session.commit()
            return token.bound_address

        bound = self._db.run_task(bind, priority=DBPriority.IMMEDIATE)
        # The cached row still says pending.
        self._flush_token_cache()
        self._logger.info("Token id %s is bound to %s.", token_id, bound)
        return bound

    def _user_id_from_bearer(self, request: Request) -> Optional[int]:
        """Validate a Bearer token from the Authorization header and return the user id."""
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return None
        token_value = auth_header[len("Bearer ") :]
        matched = self._token_from_value(token_value)
        if matched is not None and self.source_refusal(
            matched,
            self._get_real_client_ip(request),
            request.method,
            request.url.path,
        ):
            return None
        if matched is not None:
            user = self.get_user()
            return user.id if user else None
        return None

    async def _token_from_query_param(self, request: Request) -> Optional[UserToken]:
        """Validate a ?token= query parameter.  Only READ-scoped tokens are
        accepted this way - ALL-scoped tokens must not be placed in URLs."""
        token_value = request.query_params.get("token")
        if not token_value:
            return None
        matched = await self._token_from_value_off_loop(token_value)
        if matched is None:
            return None
        if matched.scope != "READ":
            return None
        return matched

    def get_user_id(self, request: Request) -> Optional[int]:
        user_id = getattr(request.state, "auth_user_id", None)
        if user_id is not None:
            return user_id
        live_session = self._cookie_session(request)
        if live_session is not None:
            return live_session.user_id
        return self._user_id_from_bearer(request)

    def require_user_id(
        self, request: Request, detail: str = "Not authenticated"
    ) -> int:
        user_id = getattr(request.state, "auth_user_id", None)
        if user_id is not None:
            return user_id
        live_session = self._cookie_session(request)
        if live_session is not None:
            return live_session.user_id
        user_id = self._user_id_from_bearer(request)
        if user_id is not None:
            return user_id
        raise HTTPException(status_code=401, detail=detail)

    def is_unscoped_owner_request(self, request: Request) -> bool:
        """Whether *request* carries a fully-unscoped owner credential.

        The predicate behind :meth:`require_unscoped_owner`, for a route that
        must **narrow** its answer rather than refuse it - a field that names
        something outside the token's scope, on an otherwise in-scope resource.
        It is the same spelling of the rule, so the two cannot drift.

        It says nothing about whether the caller is authenticated at all:
        ``require_user_id`` is what establishes that, and every data route is
        already past it by the time a handler runs.
        """
        if getattr(request.state, "token_scope", None) is not None:
            return False
        matched_token = getattr(request.state, "matched_token", None)
        return matched_token is None or matched_token.resource_type is None

    def require_unscoped_owner(
        self,
        request: Request,
        detail: str = "Owner-level (full, unscoped) access required",
    ) -> int:
        """Require a fully-unscoped owner: cookie session or ALL-scope token
        with no resource_type restriction.

        Rejects READ-scoped tokens *and* ALL-scope tokens that are restricted
        to a specific resource. Use this for system-level operations (e.g.
        snapshots, restore) where any narrowing of access would expose data
        outside the token's intended scope.
        """
        user_id = self.require_user_id(request)
        if not self.is_unscoped_owner_request(request):
            raise HTTPException(status_code=403, detail=detail)
        return user_id

    # ------------------------------------------------------------------
    # WebSocket authentication
    #
    # The HTTP auth middleware only runs for the ``http`` ASGI scope, so
    # WebSocket routes are NOT covered by it and must authenticate themselves
    # *before* calling ``websocket.accept()``. These helpers mirror the HTTP
    # rules and additionally guard against cross-site WebSocket hijacking
    # (CSWSH), which the auth check alone cannot stop because the browser
    # auto-attaches the victim's session cookie to a cross-site handshake.
    # ------------------------------------------------------------------

    def websocket_check_slot(self) -> anyio.CapacityLimiter:
        """The running loop's limit on WebSocket handshakes being checked.

        A handshake holds a slot from before it takes its library read lease
        until it is admitted or refused.
        """
        return _loop_limiter(_websocket_check_limiter, _WEBSOCKET_CHECK_SLOTS)

    def authenticate_websocket(self, websocket) -> "Optional[WebSocketAuth]":
        """Authenticate a WebSocket handshake. Call BEFORE ``accept()``.

        Mirrors the HTTP authentication paths: a cookie session is a full
        owner; a ``?token=`` query param is honoured only for READ scope
        (ALL-scope tokens must never appear in URLs); a ``Bearer`` header is
        honoured for any scope.

        Args:
            websocket: The incoming Starlette/FastAPI ``WebSocket``.

        Returns:
            A ``WebSocketAuth`` - ``is_owner`` is True for a cookie session or
            an ALL-scope token with no resource restriction - or ``None`` if
            the connection is unauthenticated.
        """
        # WebSocket handshakes bypass HTTP middleware. Keep them behind the
        # same restore gate so a pre-swap cookie or cached bearer token cannot
        # authenticate in the queue gap after the database has been replaced.
        if self.is_auth_closed_for_restore():
            return None

        # Cookie session - full owner (the browser SPA sends this on the
        # handshake, same-origin).
        live_session = self._cookie_session(websocket)
        if live_session is not None:
            session_id = live_session.session_id
            user_id = live_session.user_id
            # Mirror the HTTP path's fail-closed backstop: the seeded desktop
            # owner session is loopback-only and must never authenticate a
            # WebSocket arriving on the optional external listener. Without this,
            # a non-browser LAN client presenting the desktop session token as a
            # login cookie would be authenticated as full owner on /ws/*.
            if session_id == self._desktop_session_token and not is_loopback_ip(
                self._get_real_client_ip_ws(websocket)
            ):
                self._logger.warning(
                    "Rejected desktop owner WebSocket session from non-loopback IP %s.",
                    self._get_real_client_ip_ws(websocket),
                )
                user_id = None
            if user_id is not None:
                library_uuid = live_session.library_uuid
                if library_uuid not in (None, self.active_library_uuid()):
                    return None
                # A session made from an expiring token closes its socket
                # when the token expires, as the token's own socket does.
                return WebSocketAuth(
                    user_id=user_id,
                    is_owner=True,
                    library_uuid=library_uuid,
                    session_id=session_id,
                    expires_at=live_session.expires_at,
                )

        matched: Optional[UserToken] = None
        # Bearer token (non-browser clients can set this header).
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            matched = self._token_from_value(auth_header[len("Bearer ") :])
        # ?token= query param - READ scope only, mirroring _token_from_query_param.
        if matched is None:
            token_value = websocket.query_params.get("token")
            if token_value:
                candidate = self._token_from_value(token_value)
                if candidate is not None and candidate.scope == "READ":
                    matched = candidate

        if matched is not None:
            if not token_covers_library(matched, self.active_library_uuid()):
                return None
            if matched.scope == COMFYUI_SCOPE:
                # No WebSocket is among the routes the scope admits.
                return None
            if self.source_refusal(
                matched,
                self._get_real_client_ip_ws(websocket),
                "WEBSOCKET",
                websocket.url.path,
            ):
                return None
            if (
                is_unscoped_owner_token(matched)
                and self._server_config.get("require_local_for_write", True)
                and not is_local_ip(self._get_real_client_ip_ws(websocket))
            ):
                self._logger.warning(
                    "Rejected owner-token WebSocket from non-local IP %s.",
                    self._get_real_client_ip_ws(websocket),
                )
                return None
            user = self.get_user()
            if user is not None:
                return WebSocketAuth(
                    user_id=user.id,
                    is_owner=is_unscoped_owner_token(matched),
                    library_uuid=getattr(matched, "library_uuid", None),
                    token_public_id=matched.public_id,
                    expires_at=matched.expires_at,
                )
        return None

    def is_websocket_origin_allowed(
        self, websocket, allow_origins, allow_origin_regex
    ) -> bool:
        """Reject cross-site WebSocket handshakes (CSWSH).

        Browsers always send an ``Origin`` on a WS handshake, so a present
        Origin that is neither same-origin nor in the configured CORS allow
        list is a cross-site attempt and is refused. A missing Origin
        (non-browser client) is allowed through to the auth check, which still
        gates access.

        Args:
            websocket: The incoming ``WebSocket``.
            allow_origins: List of explicitly-allowed origins (CORS policy).
            allow_origin_regex: Optional regex of allowed origins.

        Returns:
            True if the handshake's Origin is acceptable.
        """
        origin = websocket.headers.get("origin")
        if not origin:
            return True
        # Same-origin: the Origin's host:port equals the Host the handshake
        # targeted (covers the normal SPA case regardless of CORS config).
        host = websocket.headers.get("host")
        if host and urlparse(origin).netloc == host:
            return True
        if origin in (allow_origins or []):
            return True
        if allow_origin_regex and re.match(allow_origin_regex, origin):
            return True
        return False

    def get_user_for_request(self, request: Request) -> User:
        user_id = self.require_user_id(request)
        # Read path, not the writer queue - see get_user (issue #651).
        user = self._db.run_immediate_read_task(
            lambda session: session.get(User, user_id)
        )
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        return user

    def change_password(self, request: Request, payload) -> dict:
        self.ensure_secure_when_required(request)
        user = self.get_user_for_request(request)
        self._refuse_bound_token(request, "change the password")

        self._validate_bcrypt_password_length(payload.current_password)
        self._validate_bcrypt_password_length(payload.new_password)

        if user.password_hash:
            if not payload.current_password:
                raise HTTPException(
                    status_code=400,
                    detail="Current password is required",
                )
            if not bcrypt.verify(payload.current_password, user.password_hash):
                raise HTTPException(status_code=401, detail="Invalid password")
        else:
            # The account has no password set yet (the auto-logged-in desktop
            # owner before it is claimed). Without this guard, the current-
            # password check above is skipped entirely, so anyone holding a
            # session for the unclaimed account could set its password. Today
            # only the loopback desktop window can reach an authenticated
            # session for it, but that is an *indirect* defence (the session
            # backstop); make it explicit and fail-closed here. Setting the
            # first password on an unclaimed account is a claim, so gate it to
            # loopback exactly like first-owner registration
            # (_require_loopback_for_registration), keeping the two claim paths
            # consistent.
            self._require_loopback_for_registration(request)

        hashed_password = bcrypt.hash(payload.new_password)

        def update_user(session: Session, user_id: int):
            db_user = session.get(User, user_id)
            if db_user is None:
                self._logger.debug(
                    "User %s not found in DB when updating",
                    user_id,
                )
                raise HTTPException(
                    status_code=404, detail="User not found when updating"
                )
            db_user.password_hash = hashed_password
            session.add(db_user)
            session.commit()
            session.refresh(db_user)
            return db_user

        updated_user = self._db.run_task(
            update_user, user.id, priority=DBPriority.IMMEDIATE
        )
        self.user = updated_user
        self.password_hash = updated_user.password_hash
        self.username = updated_user.username
        self._clear_all_sessions()
        return {"status": "success"}

    def get_auth_info(self, request: Request) -> dict:
        self.ensure_secure_when_required(request)
        user = self.get_user_for_request(request)
        return {
            "username": user.username,
            "has_password": bool(user.password_hash),
        }

    def active_library_uuid(self) -> Optional[str]:
        """Return the library a token minted right now belongs to.

        Every token is stamped with exactly one library (multi-library plan §4):
        an unpinned token would change what it grants the moment the owner
        switched, so a share link would start serving different pictures and an
        automation would write into the wrong place. The hub column is NOT NULL,
        so a missing provider surfaces as a write error rather than as a token
        that silently follows the active library. Following it is something the
        owner asks for afterwards, per token (:meth:`set_token_libraries`); the
        stamp is written regardless.
        """
        if self.library_uuid_provider is None:
            return None
        return self.library_uuid_provider()

    @staticmethod
    def _refuse_bound_token(request: Request, action: str) -> None:
        """A source-bound token (the ComfyUI link token) never manages
        credentials: a minted token or a password would work from anywhere and
        outlive the link, and listing or revoking share tokens is the owner's
        business, not ComfyUI's. Every token- and password-management method
        calls this. A request with no ``state`` carried no token."""
        matched = getattr(getattr(request, "state", None), "matched_token", None)
        if matched is not None and matched.bound_address is not None:
            raise HTTPException(
                status_code=403,
                detail=f"The ComfyUI link key cannot {action}.",
            )

    def _refuse_token_credential(self, request: Request) -> None:
        """Refuse a caller that is a token, or a session a token signed in with.

        Which libraries a token reaches is decided by the owner in person: a
        password or desktop session. An agent holding a full-access token is
        an "owner" to every other route, so without this it could be given
        "this library only" and lift that itself, then switch library and
        carry on - the pivot the pin exists to close. Exchanging the token for
        a cookie first must not get round it, hence the session half.

        Uses what the middleware recorded when it let the request in. A
        request with nothing recorded, a token's included, is refused.
        """
        state = getattr(request, "state", None)
        if getattr(state, "session_from_token", None) is not False:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Only the owner's own session can change which libraries a "
                    "token works in; a token cannot."
                ),
            )

    def create_token(
        self,
        request: Request,
        description: Optional[str],
        scope: str = "ALL",
        resource_type: Optional[str] = None,
        resource_id: Optional[int] = None,
        expires_at: Optional[datetime] = None,
        include_attachments: bool = False,
        watermark: bool = False,
        bound_address: Optional[str] = None,
        strip_metadata: Optional[bool] = None,
    ):
        self.ensure_secure_when_required(request)
        user_id = self.require_user_id(request)

        # Only the owner (full session or ALL-scope bearer) may create tokens
        if getattr(request.state, "token_scope", None) is not None:
            raise HTTPException(
                status_code=403, detail="Scoped tokens cannot create new tokens"
            )
        self._refuse_bound_token(request, "create tokens")

        if scope not in ("ALL", "READ", COMFYUI_SCOPE):
            raise HTTPException(
                status_code=400, detail="scope must be 'ALL', 'READ' or 'COMFYUI'"
            )
        if scope == COMFYUI_SCOPE and resource_type is not None:
            raise HTTPException(
                status_code=400,
                detail="A ComfyUI token cannot be restricted to a resource.",
            )
        # A resource-scoped token must be READ. An ALL-scope token carrying a
        # resource_type is the F1/F3 footgun: the auth middleware only builds
        # ``request.state.token_scope`` for non-ALL scopes, so such a token would
        # (a) bypass every object-scope guard (``enforce_picture_scope`` /
        # ``fetch_scope_allowed_picture_ids`` read ``token_scope``) and (b) pass
        # the "only the owner may create tokens" check above - i.e. it is a full
        # owner token wearing a "restricted" label. Forbid minting it at the
        # source. See docs/reviews/feature-slick-grid-updates.md (F3).
        if scope == "ALL" and resource_type is not None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "A resource-scoped token must use READ scope; an ALL-scope "
                    "token cannot be restricted to a resource."
                ),
            )
        if resource_type is not None and resource_type not in (
            "picture_set",
            "character",
            "project",
            "picture",
        ):
            raise HTTPException(
                status_code=400,
                detail="resource_type must be 'picture_set', 'character', 'project', or 'picture'",
            )
        if resource_type is not None and resource_id is None:
            raise HTTPException(
                status_code=400,
                detail="resource_id is required when resource_type is set",
            )
        if resource_id is not None and resource_type is None:
            raise HTTPException(
                status_code=400,
                detail="resource_type is required when resource_id is set",
            )
        if include_attachments and resource_type != "project":
            raise HTTPException(
                status_code=400,
                detail="include_attachments is only valid for project tokens",
            )

        # A date-only value (e.g. "2026-05-05") is parsed as midnight 00:00:00,
        # which would expire the token at the very start of that day.  Normalize
        # it to end-of-day so the token remains valid throughout the named day.
        if (
            expires_at is not None
            and expires_at.hour == 0
            and expires_at.minute == 0
            and expires_at.second == 0
        ):
            expires_at = expires_at.replace(hour=23, minute=59, second=59)
        # The column refuses a naive value; a client that sent no offset meant UTC.
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        # The dialogs hold an expiry between now and a year ahead; a client
        # calling the API directly is held to the same. No expiry stays allowed:
        # the dialogs offer it, and only the owner can mint a token.
        if expires_at is not None:
            now = datetime.now(timezone.utc)
            # Inclusive, as is_token_expired reads it: that would be expired now.
            if expires_at <= now:
                raise HTTPException(
                    status_code=400, detail="The expiry date must be in the future."
                )
            if expires_at > latest_token_expiry(now):
                raise HTTPException(
                    status_code=400,
                    detail="The expiry date cannot be more than a year from now.",
                )

        # A link only for an object that exists: one minted for a missing id
        # (a tab still showing something deleted) would open whatever object
        # is created with that id next. Read through the request's lease, as
        # list_tokens does, so a library switch cannot land in between.
        lease = getattr(getattr(request, "state", None), "library_lease", None)
        vault_db = lease.db if lease else self.vault_db
        if resource_type is not None and vault_db is not None:
            model = _RESOURCE_BORN_AT[resource_type][0]
            if (
                vault_db.run_immediate_read_task(
                    lambda session: session.get(model, resource_id)
                )
                is None
            ):
                raise HTTPException(
                    status_code=404,
                    detail=f"No {resource_type.replace('_', ' ')} {resource_id} "
                    "in this library to share.",
                )

        # Unset, a share link (a READ token tied to a resource) strips and a
        # general key, such as an AI agent's, does not. Only a READ token is
        # served pictures as a share; on any other the flag would read as a
        # promise nothing keeps, so it is refused as update_token refuses it.
        if strip_metadata is None:
            strip_metadata = resource_type is not None
        if strip_metadata and scope != "READ":
            raise HTTPException(
                status_code=400,
                detail="Only a read-only share token can remove metadata.",
            )
        strip_metadata = bool(strip_metadata)

        token_value = secrets.token_urlsafe(32)
        token_hash = bcrypt.hash(token_value)
        token_prefix = token_value[:8]

        def _create_token(
            session: Session,
            user_id: int,
            token_hash: str,
            token_prefix: str,
            desc: Optional[str],
            scope: str,
            resource_type: Optional[str],
            resource_id: Optional[int],
            expires_at: Optional[datetime],
            include_attachments: bool,
            watermark: bool,
            bound_address: Optional[str],
            strip_metadata: bool,
        ):
            user = session.get(User, user_id)
            if user is None:
                raise HTTPException(status_code=404, detail="User not found")
            token = UserToken(
                user_id=user_id,
                library_uuid=self.active_library_uuid(),
                token_hash=token_hash,
                token_prefix=token_prefix,
                created_at=datetime.now(timezone.utc),
                description=desc,
                scope=scope,
                resource_type=resource_type,
                resource_id=resource_id,
                expires_at=expires_at,
                include_attachments=include_attachments,
                watermark=watermark,
                bound_address=bound_address,
                strip_metadata=strip_metadata,
            )
            session.add(token)
            session.commit()
            session.refresh(token)
            return token

        token = self._db.run_task(
            _create_token,
            user_id,
            token_hash,
            token_prefix,
            description,
            scope,
            resource_type,
            resource_id,
            expires_at,
            include_attachments,
            watermark,
            bound_address,
            strip_metadata,
            priority=DBPriority.IMMEDIATE,
        )

        return {
            "token": token_value,
            "token_id": token.id,
            "public_id": token.public_id,
            "scope": token.scope,
            "resource_type": token.resource_type,
            "resource_id": token.resource_id,
            "expires_at": token.expires_at,
            "include_attachments": token.include_attachments,
            "watermark": token.watermark,
            "strip_metadata": token.strip_metadata,
        }

    def list_tokens(self, request: Request):
        self.ensure_secure_when_required(request)
        user_id = self.require_user_id(request)

        if getattr(request.state, "token_scope", None) is not None:
            raise HTTPException(
                status_code=403, detail="Scoped tokens cannot list tokens"
            )
        self._refuse_bound_token(request, "list tokens")

        def fetch_tokens(session: Session, user_id: int):
            return session.exec(
                select(UserToken)
                .where(UserToken.user_id == user_id)
                .order_by(UserToken.created_at.desc())
            ).all()

        tokens = self._db.run_task(fetch_tokens, user_id, priority=DBPriority.IMMEDIATE)

        # The tokens are in the hub; the sets, characters and projects they
        # name are in the library. And only in *their* library: the same id is
        # a different set in the next one, so a share link for a library that
        # is not open is listed without a name rather than under a wrong one.
        # Read through the request's lease when it has one, as the guest
        # lookup in the middleware does, so a switch cannot land in between.
        lease = getattr(getattr(request, "state", None), "library_lease", None)
        active_uuid = lease.library_uuid if lease else self.active_library_uuid()
        # Never the hub: it has none of these tables, and asking it is what
        # used to take the whole list down.
        vault_db = lease.db if lease else self.vault_db
        models = {"character": Character, "picture_set": PictureSet, "project": Project}
        named = [
            token
            for token in tokens
            if token.resource_type in models
            and token.resource_id is not None
            and token.library_uuid == active_uuid
        ]

        def fetch_names(session: Session):
            names = {}
            for token in named:
                obj = session.get(models[token.resource_type], token.resource_id)
                if obj is not None:
                    names[token.id] = obj.name
            return names

        names = {}
        if named and vault_db is not None:
            names = vault_db.run_immediate_read_task(fetch_names)
        elif named:
            self._logger.warning(
                "No library database to read the names of %d share link(s) "
                "from; listing them without names.",
                len(named),
            )
        return [
            {
                "id": token.id,
                "description": token.description,
                "scope": token.scope,
                "resource_type": token.resource_type,
                "resource_id": token.resource_id,
                "resource_name": names.get(token.id),
                "expires_at": token.expires_at,
                "created_at": token.created_at,
                "last_used_at": token.last_used_at,
                "include_attachments": token.include_attachments,
                "watermark": token.watermark,
                "strip_metadata": token.strip_metadata,
                "all_libraries": token_follows_active_library(token),
                "source_bound": token.bound_address is not None,
            }
            for token in tokens
        ]

    def delete_token(self, request: Request, token_id: int):
        self.ensure_secure_when_required(request)
        user_id = self.require_user_id(request)
        self._refuse_bound_token(request, "delete tokens")

        def remove_token(session: Session, user_id: int, token_id: int):
            token = session.get(UserToken, token_id)
            if token is None or token.user_id != user_id:
                raise HTTPException(status_code=404, detail="Token not found")
            # Read the public id out before the delete: it is the key the
            # session maps are built on, and after the commit the row is gone.
            public_id = token.public_id
            session.delete(token)
            session.commit()
            return public_id

        removed_public_id = self._db.run_task(
            remove_token, user_id, token_id, priority=DBPriority.IMMEDIATE
        )
        # End any session this token created, so access does not outlive the
        # credential. Taken before (never inside) the token-cache lock, so the
        # two locks are only ever held one at a time.
        dropped = (
            self._drop_sessions_for_tokens((removed_public_id,))
            if removed_public_id is not None
            else 0
        )
        if dropped:
            self._logger.info(
                "Ended %d session(s) created by removed token %s.",
                dropped,
                removed_public_id,
            )
        # Clear the token cache. The cache is keyed on a digest of the raw
        # token *value*, and nothing maps a token row back to that digest -
        # ``public_id`` does not supply it either, so precise eviction would
        # need a second index maintained at insert time (see §16.5). Flushing
        # everything is coarse but correct. The delete has already committed
        # above (run_task is synchronous), so every subsequent lookup re-reads
        # the database and 401s.
        self._flush_token_cache()
        if removed_public_id is not None:
            self._close_websockets_of_ended_credentials((removed_public_id,))
        return {"status": "success", "deleted_id": token_id}

    def update_token(
        self,
        request: Request,
        token_id: int,
        watermark: Optional[bool] = None,
        strip_metadata: Optional[bool] = None,
    ):
        """Update the mutable fields of a token: ``watermark`` and
        ``strip_metadata``. A field left ``None`` keeps its value."""
        self.ensure_secure_when_required(request)
        user_id = self.require_user_id(request)

        if getattr(request.state, "token_scope", None) is not None:
            raise HTTPException(
                status_code=403, detail="Scoped tokens cannot modify tokens"
            )
        self._refuse_bound_token(request, "change tokens")

        def _update(session: Session, user_id: int, token_id: int):
            token = session.get(UserToken, token_id)
            if token is None or token.user_id != user_id:
                raise HTTPException(status_code=404, detail="Token not found")
            if watermark is not None:
                token.watermark = watermark
            if strip_metadata is not None:
                if strip_metadata and token.scope != "READ":
                    raise HTTPException(
                        status_code=400,
                        detail="Only a read-only share token can remove metadata.",
                    )
                token.strip_metadata = strip_metadata
            session.add(token)
            session.commit()
            session.refresh(token)
            return token

        token = self._db.run_task(
            _update, user_id, token_id, priority=DBPriority.IMMEDIATE
        )
        # Flush the token cache so the updated settings take effect immediately.
        self._flush_token_cache()
        return {
            "status": "success",
            "id": token.id,
            "watermark": token.watermark,
            "strip_metadata": token.strip_metadata,
        }

    def set_token_libraries(self, request: Request, token_id: int, all_libraries: bool):
        """Set whether a token covers every library or only the active one.

        ``all_libraries=True`` lifts the library pin: the token works in
        whichever library is open, so an agent's token survives a switch
        (#1787). ``False`` pins it again, to the library that is active now,
        which is the one the owner is looking at when they say "only this
        library".

        Only a token that names no resource can be widened
        (:func:`token_may_cover_every_library`). A share link's
        ``resource_id`` means a different set, character or project in every
        other library, so widening one would serve somebody else's pictures.
        The ComfyUI link key can be: it reaches only what the nodes call.

        Where it may be called from is the authz gate's business
        (``LOCAL_OWNER_ONLY``: an unscoped owner on the local network). What
        this method adds is that the caller is the owner's own session and not
        a token: see :meth:`_refuse_token_credential`.
        """
        self.ensure_secure_when_required(request)
        user_id = self.require_user_id(request)
        self._refuse_bound_token(request, "change tokens")
        self._refuse_token_credential(request)
        active_uuid = self.active_library_uuid()

        def _update(session: Session, user_id: int, token_id: int):
            token = session.get(UserToken, token_id)
            if token is None or token.user_id != user_id:
                raise HTTPException(status_code=404, detail="Token not found")
            if token.resource_type is not None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "A share link belongs to the library its pictures are "
                        "in and cannot cover other libraries."
                    ),
                )
            if not token_may_cover_every_library(token):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "This ComfyUI link key has full access and cannot "
                        "cover other libraries. Link ComfyUI again first."
                    ),
                )
            token.all_libraries = all_libraries
            # No active library means no registry at all (a served request
            # always has one, or library admission answers 503 first). Then
            # there is nothing to pin to and the token keeps the stamp it has,
            # which the hub column never lets be empty.
            if not all_libraries and active_uuid is not None:
                token.library_uuid = active_uuid
            session.add(token)
            session.commit()
            session.refresh(token)
            return token

        token = self._db.run_task(
            _update, user_id, token_id, priority=DBPriority.IMMEDIATE
        )
        self._logger.info(
            "Token %s now covers %s.",
            token.public_id,
            "every library" if token.all_libraries else f"library {token.library_uuid}",
        )
        # A session this token created holds the reach the token had when it
        # logged in, so end it rather than leave it wider than its credential.
        # Then the cache, which still serves the row as it was (see delete_token
        # for why both, and why in this order).
        if token.public_id is not None:
            self._drop_sessions_for_tokens((token.public_id,))
        self._flush_token_cache()
        return {
            "status": "success",
            "id": token.id,
            "all_libraries": token.all_libraries,
        }

    def revoke_tokens_for_resource(
        self,
        request: Request,
        resource_type: str,
        resource_id: int,
    ):
        """Delete all tokens scoped to a specific resource owned by the user."""
        self.ensure_secure_when_required(request)
        user_id = self.require_user_id(request)

        # Only the owner (full session or ALL-scope bearer) may delete tokens.
        if getattr(request.state, "token_scope", None) is not None:
            raise HTTPException(
                status_code=403, detail="Scoped tokens cannot revoke tokens"
            )
        self._refuse_bound_token(request, "revoke tokens")

        deleted_count = self.revoke_resource_tokens(
            resource_type,
            [resource_id],
            self.active_library_uuid(),
            user_id=user_id,
        )
        return {"status": "success", "deleted_count": deleted_count}

    def revoke_resource_tokens(
        self,
        resource_type: str,
        resource_ids: Iterable[int],
        library_uuid: Optional[str],
        user_id: Optional[int] = None,
        minted_before: Optional[dict[int, datetime]] = None,
    ) -> int:
        """Delete the tokens scoped to *resource_ids*, and what they opened.

        The one revocation path for resource-scoped tokens: the owner's
        "stop sharing" and every delete of a shared object come through here.
        SQLite hands a deleted row's id to the next row created, so a share
        link left behind by a delete opens whatever object gets that id next;
        deleting an object must take its links with it.

        Also ends every session these tokens created, flushes the token cache
        and closes every WebSocket opened with one of them or with one of
        their sessions, so nothing they authenticated outlives them.

        Args:
            resource_type: ``"picture"``, ``"picture_set"``, ``"character"``
                or ``"project"``.
            resource_ids: Ids of that type whose tokens go.
            library_uuid: The library the ids belong to. Ids mean nothing
                across libraries, so only tokens stamped with this one go.
                ``None`` (no library registry, e.g. a bare test vault) does
                not filter.
            user_id: Only this user's tokens, or every user's when ``None``.
            minted_before: For an id named here, only its tokens minted
                before that time go: the object holding the id now was created
                then, so a later token was minted for it. Checked in the same
                transaction as the delete, so a link shared meanwhile is kept.

        Returns:
            How many tokens were deleted.
        """
        minted_before = minted_before or {}
        wanted = {int(rid) for rid in resource_ids}
        if not wanted:
            return 0

        def _revoke(session: Session) -> tuple[int, list[str]]:
            query = select(UserToken).where(UserToken.resource_type == resource_type)
            if library_uuid is not None:
                query = query.where(UserToken.library_uuid == library_uuid)
            if user_id is not None:
                query = query.where(UserToken.user_id == user_id)
            # Filtered here rather than with an IN clause: share tokens are few,
            # a purge can name more ids than SQLite takes as parameters.
            tokens = [
                t
                for t in session.exec(query).all()
                if t.resource_id in wanted
                and (
                    t.resource_id not in minted_before
                    or _as_utc(t.created_at) < minted_before[t.resource_id]
                )
            ]
            # Public ids, collected before the delete - they key the session
            # maps, and the rows are gone once this commits.
            public_ids = [t.public_id for t in tokens if t.public_id is not None]
            for t in tokens:
                session.delete(t)
            session.commit()
            return len(tokens), public_ids

        deleted_count, deleted_public_ids = self._db.run_task(
            _revoke, priority=DBPriority.IMMEDIATE
        )
        dropped = self.end_tokens(deleted_public_ids)
        if deleted_count or dropped:
            self._logger.info(
                "Revoked %d token(s) and ended %d session(s) for %s %s in library %s.",
                deleted_count,
                dropped,
                resource_type,
                sorted(wanted) if len(wanted) <= 20 else f"{len(wanted)} ids",
                library_uuid,
            )
        return deleted_count

    def end_tokens(self, token_public_ids: Iterable[str]) -> int:
        """End what removed or narrowed tokens had opened.

        Their sessions, their cached verifications and every WebSocket opened
        with one of them or with one of their sessions (#2907), in that order:
        sessions outside the token-cache lock, sockets after the flush so a
        handshake racing this cannot read a token as it was. Call after the
        row change has committed.

        Args:
            token_public_ids: The ``public_id`` of each token removed or
                changed.

        Returns:
            How many sessions ended.
        """
        ids = [public_id for public_id in token_public_ids if public_id]
        dropped = self._drop_sessions_for_tokens(ids)
        self._flush_token_cache()
        self._close_websockets_of_ended_credentials(ids)
        return dropped

    def revoke_stale_resource_tokens(
        self, vault_db: VaultDatabase, library_uuid: Optional[str]
    ) -> int:
        """Revoke this library's share links that no longer name their object.

        A link is stale when its object is gone, or when the object holding
        its id now was created after the link was minted: SQLite reused the id
        of the one it was minted for. Deletes revoke their links as they
        happen; this catches the ones left by deletes from before that, and is
        run each time a library is opened.

        Only projects and pictures record when their row was created
        (``created_at``, ``imported_at``); a set or a person does not, so for
        those only a missing object is caught. A picture with no
        ``imported_at`` gets the same.

        Args:
            vault_db: The library's database, which holds the objects.
            library_uuid: The library's uuid, which its tokens carry.

        Returns:
            How many tokens were revoked.
        """
        if library_uuid is None:
            return 0

        def read_tokens(session: Session) -> list[tuple[str, int]]:
            return [
                (t.resource_type, int(t.resource_id))
                for t in session.exec(
                    select(UserToken).where(
                        UserToken.library_uuid == library_uuid,
                        UserToken.resource_type.in_(tuple(_RESOURCE_BORN_AT)),
                        UserToken.resource_id.is_not(None),
                    )
                ).all()
            ]

        ids_by_type: dict[str, set[int]] = {}
        for resource_type, resource_id in self._db.run_immediate_read_task(read_tokens):
            ids_by_type.setdefault(resource_type, set()).add(resource_id)

        revoked = 0
        for resource_type, ids in ids_by_type.items():
            model, born_at = _RESOURCE_BORN_AT[resource_type]

            def read_objects(session: Session, model=model, born_at=born_at, ids=ids):
                column = born_at if born_at is not None else model.id
                return {
                    int(oid): born
                    for chunk in chunked(sorted(ids))
                    for oid, born in session.exec(
                        select(model.id, column).where(model.id.in_(chunk))
                    ).all()
                }

            born_by_id = vault_db.run_immediate_read_task(read_objects)
            missing = ids - born_by_id.keys()
            minted_before = (
                {
                    oid: _as_utc(born)
                    for oid, born in born_by_id.items()
                    if born is not None
                }
                if born_at is not None
                else {}
            )
            revoked += self.revoke_resource_tokens(
                resource_type,
                missing | minted_before.keys(),
                library_uuid,
                minted_before=minted_before,
            )
        self._logger.info(
            "Start-of-library sweep revoked %d stale share link(s) in library %s.",
            revoked,
            library_uuid,
        )
        return revoked

    def revoke_set_and_person_links_once(self, library_uuid: Optional[str]) -> int:
        """Revoke every set and person share link of a library, once.

        Links minted before deletes revoked them may name a set or person whose
        id a newer one has since taken, and neither records when it was
        created, so the open-time sweep cannot tell those apart from good
        links. The owner chose to end them all, once: every set and person link
        the library holds the first time it is opened with this build was
        minted by an earlier one, since this runs at open, before anything is
        served. The library's uuid is then recorded under
        :data:`SHARE_LINK_RESET_KEY` in ``server-config.json`` (the settings
        store this service already persists), after the revoke, so a failure
        retries on the next open and a link minted afterwards is never touched.

        Args:
            library_uuid: The library being opened.

        Returns:
            How many links were revoked.
        """
        if library_uuid is None:
            return 0
        done = list(self._server_config.get(SHARE_LINK_RESET_KEY) or [])
        if library_uuid in done:
            return 0

        def read(session: Session) -> list[tuple[str, int]]:
            return [
                (t.resource_type, int(t.resource_id))
                for t in session.exec(
                    select(UserToken).where(
                        UserToken.library_uuid == library_uuid,
                        UserToken.resource_type.in_(("picture_set", "character")),
                        UserToken.resource_id.is_not(None),
                    )
                ).all()
            ]

        ids_by_type: dict[str, set[int]] = {}
        for resource_type, resource_id in self._db.run_immediate_read_task(read):
            ids_by_type.setdefault(resource_type, set()).add(resource_id)
        revoked = sum(
            self.revoke_resource_tokens(resource_type, ids, library_uuid)
            for resource_type, ids in ids_by_type.items()
        )
        self._server_config[SHARE_LINK_RESET_KEY] = [*done, library_uuid]
        if self._server_config_path:
            persist_server_config(self._server_config_path, self._server_config)
        if revoked:
            self._logger.warning(
                "Revoked %d share link(s) to picture sets and people in library "
                "%s, made before this version: they could open a set or person "
                "created later. Share them again to give access back.",
                revoked,
                library_uuid,
            )
        return revoked

    def get_shared_resource_ids(self, request: Request, resource_type: str):
        """Return the set of resource_ids for which the user has active READ tokens."""
        self.ensure_secure_when_required(request)
        user_id = self.require_user_id(request)

        if getattr(request.state, "token_scope", None) is not None:
            raise HTTPException(status_code=403, detail="Not allowed for scoped tokens")
        self._refuse_bound_token(request, "list shared resources")
        # The active library's links only, as "stop sharing" revokes only those:
        # the same id names a different object in another library.
        library_uuid = self.active_library_uuid()

        def _fetch(session: Session, user_id: int, rt: str) -> list[int]:
            now = datetime.now(timezone.utc)
            query = select(UserToken).where(
                UserToken.user_id == user_id,
                UserToken.resource_type == rt,
                UserToken.scope == "READ",
            )
            if library_uuid is not None:
                query = query.where(UserToken.library_uuid == library_uuid)
            tokens = session.exec(query).all()
            return [
                t.resource_id
                for t in tokens
                if t.resource_id is not None
                and (t.expires_at is None or t.expires_at > now)
            ]

        ids = self._db.run_task(
            _fetch, user_id, resource_type, priority=DBPriority.IMMEDIATE
        )
        return {"resource_type": resource_type, "ids": ids}

    def batch_get_shared_picture_ids(self, request: Request, picture_ids: list[int]):
        """Given a list of picture_ids, return which ones have active READ tokens."""
        self.ensure_secure_when_required(request)
        user_id = self.require_user_id(request)

        if getattr(request.state, "token_scope", None) is not None:
            raise HTTPException(status_code=403, detail="Not allowed for scoped tokens")
        self._refuse_bound_token(request, "list shared resources")

        if not picture_ids:
            return {"shared_ids": []}
        # As in get_shared_resource_ids: the active library's links only.
        library_uuid = self.active_library_uuid()

        def _fetch(session: Session, user_id: int, ids: list[int]) -> list[int]:
            now = datetime.now(timezone.utc)
            id_set = set(ids)
            query = select(UserToken).where(
                UserToken.user_id == user_id,
                UserToken.resource_type == "picture",
                UserToken.scope == "READ",
                UserToken.resource_id.in_(list(id_set)),
            )
            if library_uuid is not None:
                query = query.where(UserToken.library_uuid == library_uuid)
            tokens = session.exec(query).all()
            return [
                t.resource_id
                for t in tokens
                if t.resource_id is not None
                and (t.expires_at is None or t.expires_at > now)
            ]

        shared = self._db.run_task(
            _fetch, user_id, picture_ids, priority=DBPriority.IMMEDIATE
        )
        return {"shared_ids": shared}

    def check_session(self, request: Request) -> JSONResponse:
        if self._cookie_session(request) is not None:
            return JSONResponse(content={"status": "success"})
        raise HTTPException(status_code=401, detail="Invalid session")

    def login(self, request, http_request: Optional[Request] = None) -> Response:
        self._require_local_for_write(http_request)
        source = self._login_source(http_request)
        now = time.monotonic()
        with self._login_failures_lock:
            failures, lockout_until = self._login_failures.get(source, (0, 0.0))
            paused_until = max(lockout_until, self._login_floor_until)
            inflight = self._login_inflight.get(source, 0)
            remaining = paused_until - now
            # Past an expired lockout the stored count stays at the limit, so the
            # next failure re-arms it at once; it must not also hold the door
            # shut, or the lockout never ends. Count at most one under the limit.
            counted = (
                failures
                if lockout_until > now
                else min(failures, _LOGIN_SOURCE_FAILURES - 1)
            )
            if remaining <= 0 and counted + inflight >= _LOGIN_SOURCE_FAILURES:
                # Enough checks are already running for this source to reach the
                # limit: refuse until they settle, rather than run one more.
                remaining = 1.0
            if remaining > 0:
                raise HTTPException(
                    status_code=429,
                    detail="Too many failed login attempts. Try again later.",
                    headers={"Retry-After": str(int(remaining) + 1)},
                )
            self._login_inflight[source] = inflight + 1
        try:
            response = self._do_login(request, http_request)
        except HTTPException as exc:
            if exc.status_code == 401:
                self._record_login_failure(source, now)
            raise
        finally:
            with self._login_failures_lock:
                left = self._login_inflight.get(source, 1) - 1
                if left > 0:
                    self._login_inflight[source] = left
                else:
                    self._login_inflight.pop(source, None)
        if failures:
            self._logger.info(
                "Login from %s succeeded after %d failure(s). Resetting lockout.",
                source,
                failures,
            )
        with self._login_failures_lock:
            self._login_failures.pop(source, None)
        return response

    def reset_login_failures(self) -> None:
        """Forget every failed login and any pause (tests and owner resets)."""
        with self._login_failures_lock:
            self._login_failures.clear()
            self._login_inflight.clear()
            self._login_floor_events.clear()
            self._login_floor_until = 0.0

    def _login_source(self, http_request: Optional[Request]) -> str:
        """Return the address a password login is counted against.

        Programmatic calls with no HTTP request share one source; every HTTP
        login is counted against its real client address.
        """
        if http_request is None:
            return "programmatic"
        return self._get_real_client_ip(http_request)

    def _record_login_failure(self, source: str, now: float) -> None:
        """Count one failed login for *source* and arm a 60 s lockout at five.

        The count is read and written under the lock, so concurrent failures
        from one source each add one. The table is capped at
        ``_MAX_LOGIN_SOURCES``; the least recently failing source is dropped first.
        """
        with self._login_failures_lock:
            stored, lockout_until = self._login_failures.get(source, (0, 0.0))
            failures = stored + 1
            if failures >= _LOGIN_SOURCE_FAILURES:
                lockout_until = max(lockout_until, now + 60)
            self._login_failures[source] = (failures, lockout_until)
            self._login_failures.move_to_end(source)
            while len(self._login_failures) > _MAX_LOGIN_SOURCES:
                self._login_failures.popitem(last=False)
            events = self._login_floor_events
            events.append(now)
            cutoff = now - _LOGIN_FLOOR_WINDOW_SECONDS
            while events and events[0] < cutoff:
                events.popleft()
            floor_tripped = len(events) >= _LOGIN_FLOOR_FAILURES
            if floor_tripped:
                self._login_floor_until = max(
                    self._login_floor_until, now + _LOGIN_FLOOR_PAUSE_SECONDS
                )
                events.clear()
        if floor_tripped:
            self._logger.warning(
                "%d failed password logins within %ds from any source - password "
                "login paused for all sources for %ds.",
                _LOGIN_FLOOR_FAILURES,
                _LOGIN_FLOOR_WINDOW_SECONDS,
                _LOGIN_FLOOR_PAUSE_SECONDS,
            )
        if failures >= _LOGIN_SOURCE_FAILURES:
            self._logger.warning(
                "%d failed login attempts from %s - locked out for 60s.",
                failures,
                source,
            )
        else:
            self._logger.warning("Login failure #%d from %s.", failures, source)

    def _do_login(self, request, http_request: Optional[Request] = None) -> Response:
        if not request.token and self._server_config.get(
            "disable_password_auth", False
        ):
            raise HTTPException(
                status_code=403,
                detail="Password authentication is disabled on this server.",
            )

        session_token_public_id: Optional[str] = None
        session_library_uuid: Optional[str] = None
        session_expires_at: Optional[datetime] = None
        if request.token:
            user = self.get_user()
            if not user:
                raise HTTPException(status_code=404, detail="User not found")

            matched_token = self._token_from_value(request.token)
            # Signing in requires a credential with full, unscoped owner
            # authority: an unexpired ALL-scope token with no resource
            # restriction. This is the rule require_unscoped_owner and the
            # request middleware apply (is_unscoped_owner_token /
            # is_token_expired). A narrower or expired token is refused with
            # the same status and body as an unrecognised one, so the response
            # does not tell the two apart.
            # A source-bound token is never a login credential: the session
            # it would mint works from any address.
            if (
                matched_token is None
                or is_token_expired(matched_token)
                or not is_unscoped_owner_token(matched_token)
                or matched_token.bound_address is not None
            ):
                if matched_token is not None:
                    self._logger.warning(
                        "Refused a session for token id %s: logging in requires "
                        "an unexpired, unrestricted owner token not bound to one "
                        "address (scope=%s, resource_type=%s, expires_at=%s, "
                        "bound_address=%s).",
                        matched_token.id,
                        matched_token.scope,
                        matched_token.resource_type,
                        matched_token.expires_at,
                        matched_token.bound_address,
                    )
                raise HTTPException(status_code=401, detail="Invalid token")
            if matched_token.public_id is None:
                # Every row is given a public_id by the model's default factory
                # and every pre-existing row was backfilled by migration 0090,
                # so this is only reachable on a database that never ran it. The
                # session-to-token link is what keeps a session's lifetime
                # inside its credential's, and it cannot be made on an integer
                # id that is reissued after deletion - so refuse the sign-in
                # rather than issue a session that revocation cannot reach.
                self._logger.error(
                    "Refused a session for token id %s: the token has no "
                    "public_id, so its session could not be revoked with it. "
                    "The database is behind migration 0090.",
                    matched_token.id,
                )
                raise HTTPException(status_code=401, detail="Invalid token")
            session_token_public_id = matched_token.public_id
            session_expires_at = matched_token.expires_at
            if not token_covers_library(matched_token, self.active_library_uuid()):
                raise HTTPException(
                    status_code=403,
                    detail="This token belongs to a library that is not currently active.",
                )
            # The session inherits the token's reach: pinned to the token's
            # library, or, for a token that covers every library, following
            # switches like a password session (None, exactly as theirs is).
            session_library_uuid = (
                None
                if token_follows_active_library(matched_token)
                else matched_token.library_uuid
            )

            def update_token_last_used(session: Session, token_id: int):
                db_token = session.get(UserToken, token_id)
                if db_token is None:
                    return None
                db_token.last_used_at = datetime.now(timezone.utc)
                session.add(db_token)
                session.commit()
                return db_token

            self._db.run_task(
                update_token_last_used,
                matched_token.id,
                priority=DBPriority.IMMEDIATE,
            )

            response = JSONResponse(content={"message": "Login successful."})
        else:
            if not request.username or not request.password:
                raise HTTPException(
                    status_code=400,
                    detail="Username and password are required",
                )

            user = self.get_user() or self.ensure_user()
            if not user.username or not user.password_hash:
                # First-owner registration: setting what the owner account still
                # lacks. This must be loopback-only so a LAN device cannot claim
                # the account before the real owner does.
                self._require_loopback_for_registration(http_request)
                self._validate_bcrypt_password_length(request.password)
                user = self._claim_owner(user, request.username, request.password)
                if user is None:
                    # Do not issue a session: the caller must log in against
                    # the credentials the account has now.
                    raise HTTPException(
                        status_code=401, detail="Invalid username or password"
                    )
                response = JSONResponse(
                    content={"message": "Username and password set successfully."}
                )
            else:
                if request.username != user.username:
                    raise HTTPException(status_code=401, detail="Invalid username")
                self._validate_bcrypt_password_length(request.password)
                if not bcrypt.verify(request.password, user.password_hash):
                    raise HTTPException(status_code=401, detail="Invalid password")
                response = JSONResponse(content={"message": "Login successful."})

        session_id = str(uuid.uuid4())
        if not user or user.id is None:
            raise HTTPException(status_code=500, detail="User not found")
        self._register_session(
            session_id,
            user.id,
            token_public_id=session_token_public_id,
            token_library_uuid=session_library_uuid,
            token_expires_at=session_expires_at,
        )
        if session_token_public_id is not None:
            self._confirm_session_token_still_exists(
                session_id, session_token_public_id
            )
        else:
            self._confirm_session_password_still_current(session_id, user.password_hash)

        cookie_samesite = self._server_config.get("cookie_samesite", "Lax")
        cookie_secure = self._server_config.get("cookie_secure", False)
        if cookie_samesite == "None" and not cookie_secure:
            self._logger.warning(
                "cookie_samesite=None requires cookie_secure=True for cross-site cookies to work in browsers."
            )
        response.set_cookie(
            key=self._session_cookie_name(http_request),
            value=session_id,
            httponly=True,
            samesite=cookie_samesite,
            secure=self._session_cookie_is_secure(http_request),
        )
        return response

    def get_session_context(self, request: Request) -> dict:
        """Return the access scope for the current request.

        Used by the frontend to determine what the current token/session allows.
        """
        token_scope = getattr(request.state, "token_scope", None)
        user_id = getattr(request.state, "auth_user_id", None) or self.get_user_id(
            request
        )
        if token_scope is None:
            return {
                "is_owner": user_id is not None,
                "scope": "ALL",
                "resource_type": None,
                "resource_id": None,
                "expires_at": None,
            }
        return {
            "is_owner": False,
            "scope": token_scope.scope,
            "resource_type": token_scope.resource_type,
            "resource_id": token_scope.resource_id,
            "expires_at": token_scope.expires_at,
            "include_attachments": token_scope.include_attachments,
        }

    def check_registration(self) -> JSONResponse:
        user = self.get_user()
        if not user or not user.username or not user.password_hash:
            return JSONResponse(content={"needs_registration": True})
        return JSONResponse(content={"needs_registration": False})

    def logout(self, response: Response, request: Request):
        # Every session the browser presented ends, or the next request would be
        # signed in by the one left over. A cookie that names no session here
        # may be another server's login on this host, so it is left alone.
        ended = self._live_cookies(request)
        for _, live_session in ended:
            self._forget_session(live_session.session_id)
        for name in {self._session_cookie_name(request), *(name for name, _ in ended)}:
            response.delete_cookie(name, path="/")
        return {"message": "Logged out successfully."}

    async def auth_middleware(
        self, request: Request, call_next, allow_origins, allow_origin_regex
    ):
        """Admit credential-bearing traffic and hold its lease through response.

        Admission happens before credential lookup, including for public auth
        endpoints such as login/check-session and ``/share/{token_slug}``.
        Otherwise a request could begin token or owner/resource-row verification
        just before the restore closes the gate, miss the boolean check, and
        enter its handler after the database swap.
        """
        requires_restore_admission = any(
            request.url.path.startswith(prefix) for prefix in RESTORE_ADMISSION_PREFIXES
        )
        lease = (
            self._acquire_restore_http_lease() if requires_restore_admission else None
        )
        if requires_restore_admission and lease is None:
            return self._restore_unavailable_response()
        if lease is not None:
            request.state.restore_admission_lease = lease
        try:
            return await self._auth_middleware_admitted(
                request, call_next, allow_origins, allow_origin_regex
            )
        finally:
            self._release_restore_http_lease(lease)

    async def _auth_middleware_admitted(
        self, request: Request, call_next, allow_origins, allow_origin_regex
    ):
        """Run the existing authentication policy under an admission lease."""

        if request.method == "OPTIONS":
            return await call_next(request)

        if not is_auth_excluded_path(request.url.path):
            # Only enforce authentication for API routes.  Non-API paths (e.g.
            # SPA routes like /character/5) are served as static HTML so the
            # frontend can load and handle auth itself - the login screen is
            # shown and, after a successful login, Vue router restores the
            # original URL automatically.
            if not any(
                request.url.path.startswith(prefix) for prefix in AUTH_API_PREFIXES
            ):
                return await call_next(request)

            live_session = self._cookie_session(request)
            user_id = None if live_session is None else live_session.user_id

            # The seeded Electron desktop owner session is loopback-only: the
            # window talks to the backend over 127.0.0.1, so this high-privilege
            # session must never grant access on the optional external listener
            # (even though the cookie is scoped to the loopback origin and so is
            # not normally sent there - this is the fail-closed backstop). Pin to
            # loopback, not the broad LAN: the external listener is reached over
            # the LAN, so an is_local_ip check would leave the whole LAN open.
            # Drop it for non-loopback clients and let normal token auth take over.
            if (
                live_session is not None
                and live_session.session_id == self._desktop_session_token
                and not is_loopback_ip(self._get_real_client_ip(request))
            ):
                self._logger.warning(
                    "Rejected desktop owner session from non-local IP %s.",
                    self._get_real_client_ip(request),
                )
                user_id = None

            if user_id is not None:
                # Cookie session - full owner access, no scope restriction
                request.state.auth_user_id = user_id
                request.state.session_from_token = (
                    live_session.token_public_id is not None
                )
                session_library_uuid = live_session.library_uuid
                if session_library_uuid is not None:
                    request.state.session_library_uuid = session_library_uuid
                    lease = getattr(request.state, "library_lease", None)
                    if lease is not None and session_library_uuid != lease.library_uuid:
                        return JSONResponse(
                            status_code=403,
                            content={"detail": "Token belongs to a different library"},
                        )
            else:
                # Try Bearer token, then fall back to ?token= query param
                matched_token: Optional[UserToken] = None
                auth_header = request.headers.get("Authorization", "")
                if auth_header.startswith("Bearer "):
                    token_value = auth_header[len("Bearer ") :]
                    matched_token = await self._token_from_value_off_loop(token_value)
                if matched_token is None:
                    matched_token = await self._token_from_query_param(request)

                if matched_token is not None:
                    lease = getattr(request.state, "library_lease", None)
                    if lease is not None and not token_covers_library(
                        matched_token, lease.library_uuid
                    ):
                        detail = "Token belongs to a different library"
                        # The way out is the owner's to take, so only a token
                        # that could be widened is told about it; a share link
                        # or a ComfyUI key (bound to an address or of the
                        # ComfyUI scope, and readable off ComfyUI) learns
                        # nothing about how this server is set up.
                        if (
                            token_may_cover_every_library(matched_token)
                            and matched_token.bound_address is None
                            and matched_token.scope != COMFYUI_SCOPE
                        ):
                            detail += (
                                ". Switch to that library, or let the token "
                                "cover every library under API Tokens in "
                                "the settings, signed in on the local network."
                            )
                        return JSONResponse(status_code=403, content={"detail": detail})
                    refusal = self.source_refusal(
                        matched_token,
                        self._get_real_client_ip(request),
                        request.method,
                        request.url.path,
                    )
                    if refusal:
                        return JSONResponse(
                            status_code=403, content={"detail": refusal}
                        )
                    user = self.get_user()
                    user_id = user.id if user else None
                    if user_id:
                        # Block tokens that can write (ALL, and the ComfyUI
                        # scope's saver) from non-local IPs when
                        # require_local_for_write is enabled.
                        if matched_token.scope in (
                            "ALL",
                            COMFYUI_SCOPE,
                        ) and self._server_config.get("require_local_for_write", True):
                            client_ip = self._get_real_client_ip(request)
                            if not is_local_ip(client_ip):
                                return JSONResponse(
                                    status_code=403,
                                    content={
                                        "detail": "Full access is restricted to local network connections. Use a share token for remote access."
                                    },
                                )
                        request.state.auth_user_id = user_id
                        # Stash the matched token so route-level helpers
                        # (e.g. require_unscoped_owner) can introspect its
                        # resource_type - token_scope is only populated for
                        # non-ALL scopes, so an ALL+resource_type token would
                        # otherwise look indistinguishable from a cookie session.
                        request.state.matched_token = matched_token
                        # Defensive (F3 residual): create_token now refuses to
                        # mint an ALL+resource_type token, but a legacy or
                        # snapshot-restored one would have token_scope is None
                        # and thus bypass every object-scope guard while looking
                        # like an owner. Reject it fail-closed - the shape is
                        # invalid and unreachable through any supported flow.
                        # The same for a ComfyUI-scope row: the gate makes it
                        # the owner on its routes, resource or no resource.
                        if (
                            matched_token.scope in ("ALL", COMFYUI_SCOPE)
                            and matched_token.resource_type is not None
                        ):
                            return JSONResponse(
                                status_code=403,
                                content={
                                    "detail": (
                                        "Misconfigured token: an ALL-scope token "
                                        "cannot be restricted to a resource."
                                    )
                                },
                            )
                        if matched_token.scope != "ALL":
                            request.state.token_scope = TokenScope(
                                scope=matched_token.scope,
                                resource_type=matched_token.resource_type,
                                resource_id=matched_token.resource_id,
                                expires_at=matched_token.expires_at,
                                include_attachments=matched_token.include_attachments,
                                watermark=bool(
                                    getattr(matched_token, "watermark", False)
                                ),
                                strip_metadata=bool(
                                    getattr(matched_token, "strip_metadata", False)
                                ),
                            )
                            request.state.token_id = matched_token.id
                            # Guest sessions and guest scores live in the vault
                            # and name their token by public id, because the
                            # token itself is in the hub (see GuestSession).
                            request.state.token_public_id = matched_token.public_id
                            # Resolve the guest session cookie for READ-scoped tokens.
                            # The cookie value is a server-generated cookie_token, NOT
                            # the client-supplied session_id.  We look up the DB row by
                            # cookie_token to get the real session_id; this ensures no
                            # user-supplied value is ever trusted directly from the cookie.
                            raw_gs = request.cookies.get("guest_session", "")
                            if (
                                lease is not None
                                and raw_gs
                                and re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", raw_gs)
                            ):
                                from pixlstash.db_models.guest_session import (
                                    GuestSession,
                                )

                                def _lookup_by_token(
                                    session: Session, tok: str = raw_gs
                                ):
                                    return session.exec(
                                        select(GuestSession).where(
                                            GuestSession.cookie_token == tok
                                        )
                                    ).first()

                                # Read path, not the writer queue (issue #651).
                                # Unlike token auth this lookup is never cached:
                                # every request re-reads GuestSession by
                                # cookie_token, so a deleted/rotated row stops
                                # resolving on the very next request with no
                                # invalidation step to get wrong. The guest
                                # session's own tracking (record_guest_activity,
                                # the 30-day expiry and the eviction cap) is
                                # in-memory and untouched by this change.
                                # Reads the vault, not the hub: a guest session
                                # belongs to one library.
                                gs = lease.db.run_immediate_read_task(_lookup_by_token)
                                if gs is not None:
                                    request.state.guest_session_id = gs.session_id
                                    self.record_guest_activity(
                                        gs.session_id, matched_token.public_id
                                    )
                                    self._logger.info(
                                        "[guest-scores] Resolved guest_session cookie for %s → session_id=%r",
                                        request.url.path,
                                        gs.session_id,
                                    )
                                else:
                                    request.state.guest_session_id = None
                                    self._logger.info(
                                        "[guest-scores] No session found for guest_session cookie at %s",
                                        request.url.path,
                                    )
                            else:
                                request.state.guest_session_id = None
                                # Not for the ComfyUI key: it is no guest, and
                                # its picker asks for a thumbnail a line.
                                if matched_token.scope != COMFYUI_SCOPE:
                                    self._logger.info(
                                        "[guest-scores] No valid guest_session cookie for %s (raw=%r, all_cookies=%r)",
                                        request.url.path,
                                        raw_gs,
                                        list(request.cookies.keys()),
                                    )

                if user_id is None:
                    self._logger.error(
                        "Invalid session_id. It has expired and the client needs to log in again. When trying to access %s",
                        request.url.path,
                    )
                    origin = request.headers.get("origin")
                    headers = {
                        "Access-Control-Allow-Credentials": "true",
                    }
                    if origin and (
                        origin in allow_origins
                        or (allow_origin_regex and re.match(allow_origin_regex, origin))
                    ):
                        headers["Access-Control-Allow-Origin"] = origin

                    return JSONResponse(
                        status_code=401,
                        content={"detail": "Not authenticated"},
                        headers=headers,
                    )

            # Block write operations for every token that is not explicitly
            # write-enabled. Fail closed: an unrecognised scope is read-only.
            # Paths in READ_SAFE_POST_PATHS use POST for body size but are semantically read-only.
            token_scope = getattr(request.state, "token_scope", None)
            if token_scope is not None and token_scope.scope == COMFYUI_SCOPE:
                # The ComfyUI key: its own routes and nothing else, whatever
                # the method. The gate checks the route this resolves to.
                # The path the router matches on, not ``request.url.path``,
                # which a decoded ``#`` or ``?`` in the path cuts short.
                if not comfyui_scope_admits(request.method, request.scope["path"]):
                    self._logger.info(
                        "Refused ComfyUI key %s for %s %s: not a route its scope admits.",
                        getattr(request.state, "token_public_id", None),
                        request.method,
                        request.url.path,
                    )
                    return JSONResponse(
                        status_code=403, content={"detail": COMFYUI_SCOPE_REFUSAL}
                    )
            elif token_scope is not None:
                # The path the router matches on, as for the ComfyUI key above.
                # Starlette's route patterns end in ``$``, which also matches
                # before one trailing newline, so ``/x\n`` runs the route ``/x``.
                routed_path = request.scope["path"].removesuffix("\n")
                if token_scope.scope != "READ":
                    # ``READ`` is the only scope ``create_token`` will mint that
                    # reaches here, so anything else is a misconfigured row or a
                    # forgery. Logged **before** the write-enabled test, not
                    # inside its else-branch: a forged ``WRITE`` is the one such
                    # row that actually writes, and it would otherwise be the
                    # only one to pass through silently.
                    self._logger.warning(
                        "Token %s carries an unmintable scope %r (write-enabled: "
                        "%s) for %s %s",
                        getattr(request.state, "token_public_id", None),
                        token_scope.scope,
                        token_scope.scope in WRITE_ENABLED_SCOPES,
                        request.method,
                        request.url.path,
                    )
                if token_scope.scope not in WRITE_ENABLED_SCOPES:
                    if (
                        request.method not in ("GET", "HEAD", "OPTIONS")
                        and routed_path not in READ_SAFE_POST_PATHS
                    ):
                        return JSONResponse(
                            status_code=403,
                            content={"detail": "Token is read-only"},
                        )
                # Filesystem and user-settings reads are barred to every scoped
                # token, write-enabled or not: the restriction is about what a
                # narrow credential may *see*, not about what it may change.
                if request.method == "GET" and (
                    routed_path in READ_BLOCKED_GET_PATHS
                    or routed_path.startswith(READ_BLOCKED_GET_PREFIXES)
                ):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Token is read-only"},
                    )

        return await call_next(request)
