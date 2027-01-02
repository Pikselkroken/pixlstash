"""The route-policy registry: the single authorization declaration table.

``ROUTE_POLICIES`` is the one place every mounted HTTP route declares its access
requirement, keyed by ``(method, effective_path_template)`` - the *prefixed*
path as enumerated by :func:`pixlstash.route_inventory.iter_api_route_contexts`
(e.g. ``("GET", "/api/v1/pictures/{picture_id}/thumbnail")``). It IS the coverage
matrix: reviewable in one screen, diffable, greppable. See the backend refactor
plan §3.2 and ``docs/backend_architecture.md`` §16.2.

**Phase 1 Step 2 - back-fill of current behaviour.** Every mounted route below is
declared with the single :class:`AccessPolicy` that reproduces its behaviour
TODAY, so that when the gate flips to enforcing (Steps 3-4) nothing changes. The
derivation, per route, comes from the auth middleware gating in ``auth.py``
(``AUTH_EXCLUDED_*``, ``READ_BLOCKED_GET_PATHS``, ``READ_SAFE_POST_PATHS``, the
non-GET block for READ tokens, ``require_local_for_write``, the ``ALL``
+``resource_type`` fail-closed rejection) PLUS the inline object checks in the
handlers (``enforce_picture_scope`` / ``fetch_scope_allowed_picture_ids`` /
``require_unscoped_owner`` / the ``_require_scope_allows_*`` ladders). The full
per-route rationale and the reviewer flags live in
``docs/authz-coverage-matrix.md`` - that document is the artifact the
adversarial security review consumes.

**Semantics that shape the mapping (verified against the code):**

* The auth middleware blocks READ-scoped tokens from every non-GET method except
  the ``READ_SAFE_POST_PATHS`` allowlist, and from the ``READ_BLOCKED_GET_PATHS``
  GET set. Every resource-scoped share token is a READ token
  (``ALL``+``resource_type`` is refused at mint and fail-closed at the
  middleware), so a mutating route with no ``READ_SAFE`` exemption is reachable
  ONLY by an unscoped owner today - hence ``OWNER_ONLY`` is a no-op there.
* ``fetch_scope_allowed_picture_ids`` (and the ``_require_scope_allows_*``
  ladders) return "no restriction" for BOTH an owner token and an unscoped-READ
  token (``token_scope.resource_type is None``); they only narrow/deny a
  *resource-scoped* token. So a handler's inline scope filter only affects
  resource-scoped share tokens.
* The inline checks REMAIN until Step 5; these declarations record the intended
  end-state so the gate can take over without a behaviour change.

The ``AUTHZ_GATE_ENFORCING`` constant in ``pixlstash/authz/gate.py`` is still
``False`` - this table is declared but not yet enforced (Step 2 is declarations
only). The CI guardrail's audit allowlist burns to zero as this table fills.
"""

from __future__ import annotations

from pixlstash.authz.policy import AccessPolicy, LibraryAccessMode, RoutePolicy

# Short aliases keep the table scannable in one screen.
_PUBLIC = AccessPolicy.PUBLIC
_ANY = AccessPolicy.ANY_TOKEN
_OWNER = AccessPolicy.OWNER_ONLY
_LOCAL = AccessPolicy.LOCAL_OWNER_ONLY
_LOOPBACK = AccessPolicy.LOOPBACK_OWNER_ONLY
_PIC = AccessPolicy.PICTURE_SCOPED
_SET = AccessPolicy.SET_SCOPED
_CHAR = AccessPolicy.CHARACTER_SCOPED
_PROJ = AccessPolicy.PROJECT_SCOPED
_LIST = AccessPolicy.SCOPED_LIST

# A SCOPED_LIST route that has been AUDITED to filter its own result set for a
# resource-scoped token (via the handler's inline ``fetch_scope_allowed_*`` /
# ``token_scope`` filter, or by self-emptying). ``scope_aware=True`` is the
# machine-checked record of that audit: the gate passes such a route through to
# its handler filter, and fails **closed** (403) for any SCOPED_LIST route left
# WITHOUT it - so a new, unaudited list route leaks nothing to a scoped token
# (backend refactor plan §3.6; principal ruling 2026-07-21 D4). Shared frozen
# singleton - every current list route is audited (matrix derivation), so they
# all point at this one instance.
_LIST_AWARE = RoutePolicy(_LIST, scope_aware=True)


ROUTE_POLICIES: dict[tuple[str, str], RoutePolicy] = {
    # ── App-level / public (auth-excluded in AUTH_EXCLUDED_*) ───────────────
    ("GET", "/"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="Frontend SPA index; auth-excluded; no owner data",
    ),
    ("GET", "/version"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="Health/version probe; auth-excluded",
    ),
    ("GET", "/scalar"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="API docs UI; auth-excluded",
    ),
    ("GET", "/favicon.ico"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="Static favicon; auth-excluded",
    ),
    ("GET", "/docs"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="Swagger UI; auth-excluded (/docs/ prefix)",
    ),
    ("GET", "/docs/oauth2-redirect"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="Swagger oauth2 redirect; auth-excluded",
    ),
    ("GET", "/openapi.json"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="OpenAPI schema; auth-excluded",
    ),
    ("GET", "/{full_path:path}"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification=(
            "Frontend SPA fallback serving the static shell/assets; returns no "
            "owner resource data. NEEDS REVIEW: this template is not statically "
            "in AUTH_EXCLUDED_*, so the middleware requires auth for a concrete "
            "non-excluded deep path; the planned PUBLIC-consistency check must "
            "reconcile (add to exclusions or special-case)."
        ),
    ),
    ("GET", "/api/v1/check-session"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="Session status probe; auth-excluded (/check-session)",
    ),
    ("GET", "/api/v1/login"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="Registration-status probe; auth-excluded (/login)",
    ),
    ("POST", "/api/v1/login"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="Password login / first-owner claim; auth-excluded (/login)",
    ),
    ("POST", "/api/v1/logout"): RoutePolicy(
        _PUBLIC,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="Logout; auth-excluded (/logout)",
    ),
    ("GET", "/share/{token_slug}"): RoutePolicy(
        _PUBLIC,
        justification="Share-link landing; resolves its own token; auth-excluded (/share/ prefix)",
    ),
    # ── App-level authenticated, no per-object data ─────────────────────────
    ("GET", "/api/v1/network/info"): RoutePolicy(
        _ANY, library_access=LibraryAccessMode.HUB_ONLY
    ),
    ("GET", "/api/v1/protected"): RoutePolicy(
        _ANY, library_access=LibraryAccessMode.HUB_ONLY
    ),
    # ── config.py (user account + server-config) ────────────────────────────
    ("GET", "/api/v1/users/me/config"): RoutePolicy(
        _OWNER,
        justification="Owner config; READ_BLOCKED_GET_PATHS blocks READ tokens; only owner reaches",
    ),
    ("GET", "/api/v1/users/me/penalised-tags"): RoutePolicy(_ANY),
    # ── telemetry.py (anonymous install ID) ─────────────────────────────────
    # Owner-only, not any_token: the install ID is a stable identifier for the
    # installation, so handing it to a share-link holder would let them
    # correlate visits across links. It returns no per-object picture data,
    # which is why it is owner_only rather than a *_SCOPED policy.
    ("GET", "/api/v1/telemetry/install-id"): RoutePolicy(
        _OWNER,
        justification=(
            "Owner-only read of the installation's anonymous install ID. Not "
            "any_token: the ID is a stable installation identifier and a "
            "resource-scoped share token must not be able to read it."
        ),
    ),
    ("POST", "/api/v1/telemetry/install-id/recreate"): RoutePolicy(
        _OWNER,
        justification=(
            "Owner-only rotation of the install ID; POST is blocked for READ "
            "tokens, so only an unscoped owner reaches it. Sibling of GET "
            "/telemetry/install-id."
        ),
    ),
    ("PATCH", "/api/v1/users/me/config"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner; owner config write"
    ),
    ("POST", "/api/v1/users/me/auth"): RoutePolicy(
        _OWNER,
        justification="Change owner password; POST blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/users/me/auth"): RoutePolicy(
        _OWNER,
        # Library-independent (2026-08-01): identity lives in the hub, so "who
        # am I" is the same answer whichever library is active, and it returns
        # no library content. Without this exemption a token stamped for a
        # non-active library could not even discover why it was being refused.
        library_independent=True,
        justification=(
            "Owner account state (owner username + has_password). F-c hardening "
            "rider (decided 2026-07-21): tightened any_token -> owner_only so a "
            "resource-scoped share token cannot read the owner's account identity. "
            "Gate now rejects scoped tokens; unscoped-READ newly 403'd here too."
        ),
    ),
    ("POST", "/api/v1/users/me/token"): RoutePolicy(
        _OWNER, justification="Mint API token; POST blocked for READ tokens; owner only"
    ),
    ("GET", "/api/v1/users/me/token"): RoutePolicy(
        _OWNER,
        justification="List API tokens; list_tokens rejects token_scope is not None (auth.py:1178), so every scoped/READ token is 403'd; owner only",
    ),
    ("DELETE", "/api/v1/users/me/token/{token_id}"): RoutePolicy(
        _OWNER,
        justification="Revoke API token; DELETE blocked for READ tokens; owner only",
    ),
    ("PATCH", "/api/v1/users/me/token/{token_id}"): RoutePolicy(
        _OWNER,
        justification="Update API token; PATCH blocked for READ tokens; owner only",
    ),
    ("PUT", "/api/v1/users/me/token/{token_id}/libraries"): RoutePolicy(
        _LOCAL,
        justification=(
            "Sets whether a token is pinned to one library or covers every "
            "one (#1787). Widening a credential across libraries is the "
            "owner's decision on the local network: a remote owner session "
            "is refused here, and any token, local or not, by the handler "
            "(_refuse_token_credential). Deliberately NOT library_independent."
        ),
    ),
    ("GET", "/api/v1/users/me/watermark"): RoutePolicy(_ANY),
    ("POST", "/api/v1/users/me/watermark"): RoutePolicy(
        _OWNER,
        justification="Upload watermark; POST blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/users/me/watermark"): RoutePolicy(
        _OWNER,
        justification="Delete watermark; DELETE blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/users/me/shared-resource-ids"): RoutePolicy(
        _OWNER,
        justification="get_shared_resource_ids rejects token_scope is not None (auth.py:1314), so every scoped/READ token is 403'd; owner only",
    ),
    ("POST", "/api/v1/users/me/shared-picture-ids/batch"): RoutePolicy(
        _OWNER, justification="POST not in READ_SAFE; READ tokens blocked; owner only"
    ),
    ("DELETE", "/api/v1/users/me/tokens/by-resource"): RoutePolicy(
        _OWNER,
        justification="Revoke tokens for a resource; DELETE blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/session/context"): RoutePolicy(_ANY),
    ("GET", "/api/v1/workers/progress"): RoutePolicy(_ANY),
    # ── resources.py (VRAM arbitration and the GPU picker) ─────────────────
    ("POST", "/api/v1/resources/leases/{lease_id}/run-anyway"): RoutePolicy(
        _OWNER,
        justification="Starts the owner's own waiting GPU work (a ComfyUI run) now; a lease id names no library object; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/resources/leases/{lease_id}/cancel"): RoutePolicy(
        _OWNER,
        justification="Cancels the owner's own waiting GPU work and the ComfyUI run behind it; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/resources/comfyui/free"): RoutePolicy(
        _OWNER,
        justification="Asks the owner's configured ComfyUI to unload its models, the same reach the run route has; refused while it is busy; owner only",
    ),
    ("GET", "/api/v1/compute/gpus"): RoutePolicy(
        _LOCAL,
        justification="Names this host's GPUs, their memory and what runs on them: host hardware, local owner only (§16.3)",
    ),
    ("PATCH", "/api/v1/compute/gpu"): RoutePolicy(
        _LOCAL,
        justification="Changes which of this host's GPUs the server runs on at its next start: host capability, local owner only (§16.3)",
    ),
    ("GET", "/api/v1/server-config/watch-folders"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner; also READ_BLOCKED; owner only"
    ),
    ("GET", "/api/v1/server-config/filesystem-roots"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner; also READ_BLOCKED; owner only"
    ),
    ("GET", "/api/v1/server-config/snapshots"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("PATCH", "/api/v1/server-config/snapshots"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("GET", "/api/v1/server-config/scrapheap-retention"): RoutePolicy(
        _OWNER,
        justification=(
            "Owner server-config read; returns no per-object data. Sibling of "
            "GET /server-config/snapshots (same owner-settings tier). Not a "
            "host-capability route (§16.3): it neither touches the host "
            "filesystem browser nor spawns a host GUI/shell, so no locality "
            "tier applies."
        ),
    ),
    ("GET", "/api/v1/server-config/scrapheap-retention/impact"): RoutePolicy(
        _OWNER,
        justification=(
            "Owner server-config read; sibling of GET "
            "/server-config/scrapheap-retention. Reports a per-LIBRARY "
            "destruction count (how many scrapheap pictures a retention "
            "reduction would purge), which is exactly the kind of aggregate a "
            "resource-scoped share token must not see, so owner_only rather "
            "than any_token. Pure read: no config write, no purge, no "
            "reduced_at stamp. Not a §16.3 host-capability route."
        ),
    ),
    ("PATCH", "/api/v1/server-config/scrapheap-retention"): RoutePolicy(
        _OWNER,
        justification=(
            "Owner server-config write; PATCH is blocked for READ tokens, so "
            "only an unscoped owner reaches it. Sibling of PATCH "
            "/server-config/snapshots. It sets the auto-purge window but "
            "performs NO destruction itself (the scheduled task is the only "
            "deleter), so the §16.3 host-capability tiers do not apply."
        ),
    ),
    ("GET", "/api/v1/server-config/layout"): RoutePolicy(
        _LOCAL,
        justification=(
            "§16.3 reads back how this library's own picture root is laid out, "
            "and is the control surface of the PATCH beside it - the tier that "
            "alone may decide where the owner's files get written is the tier "
            "that may see the decision. Same reasoning as GET "
            "/model-moves; owner + loopback/LAN/Tailscale, or remote "
            "owner iff allow_remote_host_ops=true (§16.3.1)."
        ),
    ),
    ("PATCH", "/api/v1/server-config/layout"): RoutePolicy(
        _LOCAL,
        justification=(
            "§16.3 decides the folder names PixlStash writes into the library "
            "root from here on, and therefore where a background task later "
            "renames the owner's files to. It writes no file itself and moves "
            "nothing - a layout is true of every path already there - but the "
            "authority it hands out is host-filesystem authority, so it sits "
            "on the tier that grants it. Sibling of POST "
            "/server-config/layout/migration, which acts on what it sets; owner "
            "+ loopback/LAN/Tailscale, or remote owner iff "
            "allow_remote_host_ops=true (§16.3.1)."
        ),
    ),
    ("POST", "/api/v1/library/folders/open"): RoutePolicy(
        _LOOPBACK,
        justification=(
            "§16.3.1 RED LINE (#2448): the Folders tree's Open in File Manager "
            "shows a node's folder in the host file manager (open_in_file_manager "
            "→ os.startfile/open/xdg-open - the same host-GUI spawn as "
            "pictures/{id}/open-location). Takes a path only if GET "
            "/library/folders lists it (a folder pictures are filed in), and "
            "its realpath is contained in the library root. Loopback-only, "
            "allow_remote_host_ops can NOT loosen it"
        ),
    ),
    # #2458: the Folders tree, read from where pictures are filed. Names
    # folders relative to the library root, never a host path.
    ("GET", "/api/v1/library/folders"): RoutePolicy(_OWNER),
    # The sidebar's Recently changed order: a time per person and set id.
    ("GET", "/api/v1/library/changes"): RoutePolicy(_OWNER),
    # #3831: the pictures one Folders-tree folder holds, for its Create set
    # and Create person. Picture ids only, never a host path.
    ("GET", "/api/v1/library/folders/pictures"): RoutePolicy(_OWNER),
    # #2807: the open library's playable video copies, counted and cleared
    # from Settings. Regenerable caches; no host path in either answer.
    ("GET", "/api/v1/library/video-copies"): RoutePolicy(_OWNER),
    ("DELETE", "/api/v1/library/video-copies"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/server-config/captions"): RoutePolicy(
        _LOCAL,
        justification=(
            "§16.3 reads back whether PixlStash writes caption files beside "
            "the pictures in the library's own root and under what filename "
            "suffix, and is the control surface of the PATCH beside it, the "
            "same argument as GET /server-config/layout. Returns no per-object "
            "data and no path; owner + loopback/LAN/Tailscale, or remote owner "
            "iff allow_remote_host_ops=true (§16.3.1)."
        ),
    ),
    ("PATCH", "/api/v1/server-config/captions"): RoutePolicy(
        _LOCAL,
        justification=(
            "§16.3 decides whether, and under what filename, PixlStash writes "
            "a file beside every picture in the library root from here on, and "
            "asks for the root scan that does the first export. The suffix is "
            "appended to picture paths on every later write, so it is validated "
            "to a bare filename fragment here, as PATCH "
            "/reference-folders/{folder_id}'s is; that route is local_owner_only "
            "for these same fields. Owner + loopback/LAN/Tailscale, or remote "
            "owner iff allow_remote_host_ops=true (§16.3.1)."
        ),
    ),
    ("GET", "/api/v1/server-config/layout/migration"): RoutePolicy(
        _LOCAL,
        justification=(
            "§16.3 v1.11 Phase 4c. Counts what moving every file in the "
            "library root onto its layout would do, and is the consent screen "
            "of the POST beside it - the tier that alone may move the owner's "
            "whole tree is the tier that may see the count. It also reads back "
            "host-filesystem facts nothing else exposes: how many files cross "
            "a mount point inside the library, and sample paths relative to "
            "the root. Sibling of GET /server-config/layout; owner + "
            "loopback/LAN/Tailscale, or remote owner iff "
            "allow_remote_host_ops=true (§16.3.1)."
        ),
    ),
    ("POST", "/api/v1/server-config/layout/migration"): RoutePolicy(
        _LOCAL,
        justification=(
            "§16.3 v1.11 Phase 4c, and the most host-filesystem authority any "
            "route in this library exercises: it renames every picture in the "
            "library's own root into the folders the layout renders. It takes "
            "no caller-supplied path - the root is the library's own and every "
            "destination is computed from a layout only this same tier could "
            "have set - and the planner still refuses a source outside the "
            "root, a symlink, or a destination that would escape it. Strictly "
            "above POST /pictures/layout/move-to-match, which is picture-scoped "
            "because the caller names the pictures; here the caller names none "
            "and the scope is the whole library. Sibling of PATCH "
            "/server-config/layout, which grants this authority in the first "
            "place; owner + loopback/LAN/Tailscale, or remote owner iff "
            "allow_remote_host_ops=true (§16.3.1)."
        ),
    ),
    ("GET", "/api/v1/server-config/ghost-retention"): RoutePolicy(
        _OWNER,
        justification=(
            "Owner server-config read; returns no per-object data. Sibling of "
            "GET /server-config/scrapheap-retention (same owner-settings "
            "tier). It reports a PRIVACY position — which thumbnails and "
            "prompts of destroyed pictures this install keeps — so owner_only "
            "rather than any_token. Not a §16.3 host-capability route."
        ),
    ),
    ("PATCH", "/api/v1/server-config/ghost-retention"): RoutePolicy(
        _OWNER,
        justification=(
            "Owner server-config write; PATCH is blocked for READ tokens, so "
            "only an unscoped owner reaches it. Sibling of PATCH "
            "/server-config/scrapheap-retention. It sets which picture ghosts "
            "a purge may keep and performs NO destruction itself, so the §16.3 "
            "host-capability tiers do not apply."
        ),
    ),
    ("DELETE", "/api/v1/server-config/ghost-retention/ghosts"): RoutePolicy(
        _OWNER,
        justification=(
            "Owner privacy erase; DELETE is blocked for READ tokens, so only an "
            "unscoped owner reaches it. Destroys the active library's picture ghosts "
            "(retained thumbnails and prompts of pictures the owner already "
            "destroyed) and nothing on disk, so it is owner data hygiene rather "
            "than a §16.3 host capability."
        ),
    ),
    ("DELETE", "/api/v1/server-config/ghost-retention/model-ghosts"): RoutePolicy(
        _OWNER,
        justification=(
            "Owner privacy purge; DELETE is blocked for READ tokens, so only an "
            "unscoped owner reaches it. Sibling of DELETE "
            "/server-config/ghost-retention/ghosts. Forgets the model filenames "
            "hub recipes keep for models not on the shelf and nothing on disk, "
            "so owner data hygiene rather than a §16.3 host capability."
        ),
    ),
    ("POST", "/api/v1/server-config/open"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3.1 RED LINE: opens the server config path in the host file browser (open_in_file_manager → os.startfile/open/xdg-open - same host-GUI spawn as pictures/open-location and reference-folders/open); loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    # ── libraries.py (the hub/vault split; multi-library plan §11 q3/q4) ─────
    ("GET", "/api/v1/libraries"): RoutePolicy(
        _OWNER,
        # Library-independent: returns the registry, not library content, and
        # cannot reach another library's data. It must keep answering while a
        # token is being refused or a switch is in flight, or the tab could not
        # explain either.
        library_independent=True,
        justification=(
            "Registry read. OWNER_ONLY rather than LOCAL_OWNER_ONLY (CSO ruling "
            "2026-08-01, plan §11 q3) so the Settings tab renders for any owner; "
            "the host information it would otherwise leak (folder paths, the CLI "
            "hint) is omitted for a non-local caller by the handler instead of "
            "the whole route being denied. Returns no per-object data."
        ),
    ),
    # The lifecycle verbs (v1.11 "Your existing library", plan §Phase 1). All
    # four are HUB_ONLY: they read and write the registry, never the active
    # vault, so they need no library lease.
    #
    # HUB_ONLY also exempts them from the switch's 503, and that is deliberate
    # rather than incidental: the registry has to stay answerable when there is
    # no open vault, which is the state an owner recovers from by attaching or
    # switching. `DELETE` is the one that cannot take the exemption - it reads
    # `is_active`, and mid-swap that flag is moving - so its handler refuses
    # while a switch is in flight, in its own words.
    #
    # `library_independent` is a different knob and is left at its safe default
    # False: it governs the token PIN, not the 503, so an ALL token stamped for
    # another library is refused here exactly as it is on a data route. A route
    # is pinned by omission as an undeclared one is denied by omission, and none
    # of these four needs the exemption `GET /libraries` needs.
    ("GET", "/api/v1/libraries/inspect"): RoutePolicy(
        _LOCAL,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="§16.3 takes a caller-supplied host path and walks it to say what the folder is - the same host-filesystem read authority as GET /filesystem/browse, through the same validate_reference_folder_path chokepoint; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/libraries"): RoutePolicy(
        _LOCAL,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="§16.3 takes a caller-supplied host path and, for a folder with no vault, writes a SQLite database into it and restricts the folder to the owner (0700) - write authority inside a host folder, alongside POST /filesystem/folders which is already on this tier. It creates no directory: the folder must already exist, which is what keeps its authority to one named folder. Attaching moves, renames and copies nothing, and never reads the incoming vault's user/user_token rows; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("PATCH", "/api/v1/libraries/{library_uuid}"): RoutePolicy(
        _LOCAL,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="§16.3 tier by consistency, not by capability: renaming writes one hub column, takes no host path and renames nothing on disk. It sits with its siblings because the Settings pane gates the whole management menu on the same can_manage locality answer, and a looser tier here would give that pane two rules to explain while buying no reachability the owner does not already have",
    ),
    ("DELETE", "/api/v1/libraries/{library_uuid}"): RoutePolicy(
        _LOCAL,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="§16.3 tier for the POST /libraries/active reason rather than the path-authority one: it takes a registry uuid, never a host path, and removes no file - it clears the attached flag and keeps the row. What it exercises is authority over other principals' state, because every share link pointing at that library stops working until the folder is added again. The active library is refused by the registry; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/libraries/{library_uuid}/discard"): RoutePolicy(
        _LOCAL,
        library_access=LibraryAccessMode.SWITCH_WRITER,
        justification="§16.3 and the strictest reading of it: it DELETES files inside a host folder - the import's temporary database and the thumbnail cache PixlStash wrote - and closes and reopens the active vault to do it. Both halves are already on this tier (POST /libraries for write authority inside a folder, POST /libraries/active for resetting every client's session). It takes a registry uuid, never a caller-supplied path, and the registry refuses anything but a library still on its first import, so the only files it can reach are ones PixlStash created itself and the owner never kept. No picture file is touched; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/libraries/active"): RoutePolicy(
        _LOCAL,
        library_independent=True,
        library_access=LibraryAccessMode.SWITCH_WRITER,
        justification=(
            "§16.3 locality tier, but NOT for the usual reason: this route takes "
            "a registry uuid, never a caller-supplied host path, so it is not the "
            "path-authority class. It is local-only because switching resets "
            "every connected client's session and takes the outgoing library's "
            "share links offline: authority over OTHER principals' state, which "
            "is what the locality tier is buying. Loopback/LAN/Tailscale all "
            "pass, so a phone on Tailscale is unaffected; a genuinely remote "
            "owner needs allow_remote_host_ops. "
            "NOT a confidentiality pivot (corrected 2026-08-07). The original "
            "CSO ruling of 2026-08-01 and plan §11 q4 justified this tier as "
            "stopping one stolen token from reaching every library by switching. "
            "That was true when written, against a design where owner tokens "
            "were unpinned. The library pin landed afterwards and closes it "
            "independently: a token stamped for a non-active library is refused "
            "on every data route (auth.py), and minting is pinned too, so a "
            "thief who switches locks themselves out of the library they had "
            "and gains nothing in the new one. Keep the tier for the disruption "
            "reason above; do not re-derive it from the pivot."
        ),
    ),
    ("POST", "/api/v1/libraries/active/downgrade"): RoutePolicy(
        _LOOPBACK,
        library_access=LibraryAccessMode.SWITCH_WRITER,
        justification="§16.3 loopback tier, as for server restart: dev and rc builds only, it closes the active library, runs DDL on its database (the newer migrations' downgrades, after a backup copy beside it) and leaves the server with no library open until it stops, so every client loses the server. Takes no body and no path: the library is the active one, resolved from the registry. Only the person at the machine can then start the older release, so nothing off this host has a reason to reach it; allow_remote_host_ops never loosens it",
    ),
    # ── model_shelf.py (the model shelf's reads; shelf plan B5) ──────────────
    # OWNER_ONLY on the DEFAULT library pin. ``library_independent`` is left at
    # False on purpose even though ``model`` lives in the hub: these routes join
    # hub content to the active vault's ``adapter_attachment`` rows, so they DO
    # return library content and a token stamped for another library must not
    # reach them. Scoped by omission, exactly as §16.1 intends.
    #
    # Accepted residual (shelf plan B5, stated in the PR): an owner token pinned
    # to library A sees machine-level model filenames, including ones only ever
    # used in library B. That is inherent to the hub holding models while tokens
    # are pinned per library; there is no cross-principal leak in a single-owner
    # product, and the attachment names stay per-vault.
    ("GET", "/api/v1/adapters"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/adapters/{sha256}"): RoutePolicy(_OWNER),
    # The one shelf read that is NOT on the owner_only tier. Every other one
    # surfaces host paths but takes none, which is why they stayed there; this
    # one returns the **raw bytes** of a file inside a registered model folder,
    # which is the GET .../runs/{run_name}/samples/{filename} class exactly -
    # reads inside a registered host root, writes nothing, and is a new
    # capability rather than a narrower view of the metadata beside it. It takes
    # no host path at all (a sha256 the scanner already registered is the whole
    # input), so it is on this tier for the authority it exercises, not for what
    # it accepts. Loopback/LAN/Tailscale covers the case the route exists for -
    # a generator on the owner's own network - and a genuinely remote one needs
    # allow_remote_host_ops, which is the safe default direction.
    ("GET", "/api/v1/adapters/{sha256}/file"): RoutePolicy(
        _LOCAL,
        justification="§16.3 serves the raw bytes of a model file out of a registered model folder - the same read-inside-a-registered-root authority as model-folders/{folder_id}/runs/{run_name}/samples/{filename}, and a new capability rather than a subset of GET /adapters, which serves metadata only. Takes no host path: the sha256 addresses a row the scanner wrote, the join is contained, and only a `present` copy is served; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("GET", "/api/v1/checkpoints"): RoutePolicy(_OWNER),
    # The assignment path. OWNER_ONLY, same pin: it WRITES the active vault's
    # adapter_attachment rows, so a token stamped for another library must not
    # reach it. Not LOCAL_OWNER_ONLY - it names a hash and two row ids, never a
    # host path, so it is not the §16.3 filesystem-authority class.
    ("PUT", "/api/v1/adapters/{sha256}/attachments"): RoutePolicy(_OWNER),
    # The verb layer (F3). OWNER_ONLY on the same default library pin as the
    # reads above, and NOT the §16.3 locality tier the folder mutators carry:
    # both take a list of hub `model.id`s and write or delete hub rows, they
    # take no host path, and neither touches the filesystem - Forget drops
    # database rows and never unlinks a file. `PATCH /models` is the shelf's
    # only inline non-authz guard (it refuses a correction the hub's CHECK
    # constraints would reject) and that is a data check, not a scope one.
    ("PATCH", "/api/v1/models"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/models/forget"): RoutePolicy(_OWNER),
    # Look up empty base models on Civitai (#1517): writes the same curated
    # column as Set base model, and sends only each file's SHA-256 outbound.
    ("POST", "/api/v1/models/base-model-lookup"): RoutePolicy(_OWNER),
    # Which models the active library hides: a hub row per library, the shelf's
    # tier, the owner's own view of their shelf (as the set hide below).
    ("PUT", "/api/v1/models/hidden"): RoutePolicy(_OWNER),
    # The question in front of Delete (#1314): which support files the models
    # would leave with nothing to serve. Reads hub rows only and changes
    # nothing, so it sits with the shelf reads rather than with the delete's
    # §16.3 tier.
    ("POST", "/api/v1/models/companions"): RoutePolicy(_OWNER),
    # The set grid (#1438): which shelf models a kept picture proves ran
    # together, read off the same `workflow_recipe_asset` self-join as the
    # companions route above. It counts pictures of the ACTIVE library, so it
    # sizes the whole vault the way the shelf's own `used by` counts already do
    # - owner tier for the same reason those are, and no per-object scope to
    # narrow it to: a set is a fact about the machine's models, not about a
    # picture a token was granted.
    ("GET", "/api/v1/models/workflow-sets"): RoutePolicy(_OWNER),
    # The New workflow set picker (#1999, #2001): ComfyUI's public template
    # list matched against the shelf and the hand-made sets. Same tier as the
    # set read above: it names the machine's models and sets, and there is no
    # per-object scope to narrow it to. Reads only.
    ("GET", "/api/v1/models/workflow-templates"): RoutePolicy(_OWNER),
    # Hand-made workflow sets (#1520): the owner's own groupings of shelf
    # models, stored in the hub. They write hub rows only (never a file or a
    # model row) and every answer carries the same whole-library evidence as
    # the read above, so they sit on its tier. Keyed by a hub set id, which no
    # share token is ever scoped to.
    ("POST", "/api/v1/models/workflow-sets"): RoutePolicy(_OWNER),
    ("PATCH", "/api/v1/models/workflow-sets/{set_id}"): RoutePolicy(_OWNER),
    ("DELETE", "/api/v1/models/workflow-sets/{set_id}"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/models/workflow-sets/{set_id}/members"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/models/workflow-sets/{set_id}/members/remove"): RoutePolicy(
        _OWNER
    ),
    # The models removed from a set (#1523, #1972), merging sets on one
    # checkpoint, and the models the owner has seen in a set: same rows, same
    # tier.
    ("PUT", "/api/v1/models/workflow-sets/{set_id}/declines"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/models/workflow-sets/{set_id}/merge"): RoutePolicy(_OWNER),
    ("PUT", "/api/v1/models/workflow-sets/{set_id}/seen"): RoutePolicy(_OWNER),
    # Which sets the active library hides (#1869): a hub row per library, the
    # grid's tier, the owner's own view of their shelf.
    ("PUT", "/api/v1/models/workflow-sets/hidden"): RoutePolicy(_OWNER),
    # The owner's favourites (#1578): hub rows keyed by a model's sha256, a
    # workflow card key or a set key, none of which a share token is ever
    # scoped to. The owner's own view of their shelf and workflows: that tier.
    ("GET", "/api/v1/favourites"): RoutePolicy(_OWNER),
    ("PUT", "/api/v1/favourites"): RoutePolicy(_OWNER),
    # Which workflows each operation's menu lists: hub rows keyed by workflow
    # ids, which no share token is ever scoped to. The favourites' tier.
    ("GET", "/api/v1/workflow-operations"): RoutePolicy(_OWNER),
    ("PUT", "/api/v1/workflow-operations/{operation}"): RoutePolicy(_OWNER),
    # Reads the graph it is sent and which family the owner's shelf gives a
    # model's name. Stores nothing; on the ComfyUI link key's list.
    ("POST", "/api/v1/workflow-operations/{operation}/steps"): RoutePolicy(_OWNER),
    # The owner's verdicts on a set and on its members (workflow-set-verdicts
    # spec). Hub rows keyed by a combination of `model.id`s, which no share
    # token is ever scoped to, and the owner's own judgement about the
    # machine's models: the grid's tier.
    ("PUT", "/api/v1/models/workflow-sets/verdicts/{combo_key}"): RoutePolicy(_OWNER),
    ("DELETE", "/api/v1/models/workflow-sets/verdicts/{combo_key}"): RoutePolicy(
        _OWNER
    ),
    (
        "PUT",
        "/api/v1/models/workflow-sets/verdicts/{combo_key}/members/{model_id}",
    ): RoutePolicy(_OWNER),
    (
        "DELETE",
        "/api/v1/models/workflow-sets/verdicts/{combo_key}/members/{model_id}",
    ): RoutePolicy(_OWNER),
    # The shelf's sixth verb, and the one route on this block that spawns a
    # process on the host's desktop. Same authority - and same red-line tier -
    # as POST /pictures/{id}/open-location: what it can do is bounded by what
    # the file manager can do, which is everything the owner's session can, so
    # a LAN or Tailscale caller must never reach it and no flag may say
    # otherwise. It takes no host path (a hub `model.id`, joined to the folder
    # the scanner recorded and contained), which is why the tier is about the
    # spawn rather than the input.
    ("POST", "/api/v1/models/{model_id}/open-location"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3.1 RED LINE: shows a model's file selected in the host file manager (show_in_file_manager, the helper pictures/open-location uses - the same host-GUI spawn as pictures/open-location and reference-folders/open); loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    # The base-model field's completion list. OWNER_ONLY on the same default
    # pin as the rest of the shelf, and NOT ANY_TOKEN: it returns per-object
    # data - the distinct `base_model` strings recorded on this machine's model
    # rows - even though the shipped labels beside them are a constant.
    ("GET", "/api/v1/models/base-models"): RoutePolicy(_OWNER),
    # ── model_folders.py (shelf plan B5; §16.3 host-capability for the writes)
    # The read is OWNER_ONLY like the rest of the shelf. Every mutator takes - or
    # walks - a caller-supplied host path, which is the reference-folders class
    # exactly, so they carry the §16.3 locality tier. There is no rescan route:
    # folders are scanned in the background (ModelFolderScanFinder).
    ("GET", "/api/v1/model-folders"): RoutePolicy(_OWNER),
    # OWNER_ONLY, not the §16.3 tier the mutators carry, and the difference is
    # deliberate. It takes no caller-supplied path, reads no file content and
    # walks nothing: it stats the folders that are ALREADY registered, whose
    # paths GET /model-folders returns to this same token. What it adds over
    # that is the mount point (a prefix of a path the caller can already read)
    # and the drive's size. Putting it on LOCAL_OWNER_ONLY would strip the
    # capacity meter from a remote owner for no disclosure that route does not
    # already make, and over-blocking is its own regression.
    ("GET", "/api/v1/model-folders/devices"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/model-folders"): RoutePolicy(
        _LOCAL,
        justification="§16.3 model-folder create; takes a caller-supplied host path, same class as reference-folder create; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("PATCH", "/api/v1/model-folders/{folder_id}"): RoutePolicy(
        _LOCAL,
        justification="§16.3 model-folder update; sets the Docker bind host path; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # Renames the registered folder itself on the host (a folder the owner
    # added, never a locked one) and repoints its row: the dirs/move rename,
    # one level up.
    ("POST", "/api/v1/model-folders/{folder_id}/rename"): RoutePolicy(
        _LOCAL,
        justification="§16.3 renames a registered model folder on the host within its own parent and repoints its model_folder row - the rename half of POST /model-folders/{folder_id}/dirs/move, applied to the registered root; one named segment, only per-item folders the owner added, refused in Docker; takes no host path; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("DELETE", "/api/v1/model-folders/{folder_id}"): RoutePolicy(
        _LOCAL,
        justification="§16.3 model-folder delete; drops a registered host path and tombstones its location rows; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # §16.3, not OWNER_ONLY: it reads the names of directories inside a
    # registered host folder, which PixlStash never registered, and the
    # authority is the one GET /api/v1/models/{model_id}/samples exercises (a
    # walk of a registered root, narrowed to one directory level). The folder
    # list above reports what is registered; this reports what is on disk.
    ("GET", "/api/v1/model-folders/{folder_id}/dirs"): RoutePolicy(
        _LOCAL,
        justification="§16.3 lists one directory level inside a registered model folder and reports the names of subdirectories PixlStash never registered, with recursive counts of what sits under them - the authority of models/{model_id}/samples (a walk of a registered root, narrowed); owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # The tier of /dirs: the subpaths it returns name directories inside a
    # registered folder that PixlStash never registered, read off the host
    # ComfyUI's own folder list. It also has this server ask the saved ComfyUI.
    ("GET", "/api/v1/model-folders/comfyui-reads"): RoutePolicy(
        _LOCAL,
        justification="§16.3 asks the saved ComfyUI on this computer where it loads each kind of model from and returns the subdirectories of registered model folders that match, names PixlStash never registered - the authority of model-folders/{folder_id}/dirs; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # The folder verbs (#2206). Both write inside a registered host folder: the
    # create makes one directory there, the move renames or copies a whole
    # directory tree and repoints its rows, which is POST /model-moves' class.
    ("POST", "/api/v1/model-folders/{folder_id}/dirs"): RoutePolicy(
        _LOCAL,
        justification="§16.3 creates a directory inside a registered model folder on the host - POST /filesystem/folders' mkdir authority, narrowed to one named segment contained against a folder the owner registered, and refused in Docker as that route is; takes no host path; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/model-folders/{folder_id}/dirs/move"): RoutePolicy(
        _LOCAL,
        justification="§16.3 moves or renames a directory tree inside or between registered model folders - a rename on one drive, a copy, verify and remove across drives - and repoints the model_file rows under it; POST /model-moves' write-and-unlink authority over a whole subtree, with both ends contained against registered folders; takes no host path; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # Remove a directory inside a model folder (#2207): the delete's unlink
    # authority over a whole subtree, so the same tier as the two above.
    ("POST", "/api/v1/model-folders/{folder_id}/dirs/remove"): RoutePolicy(
        _LOCAL,
        justification="§16.3 moves a directory tree inside a registered model folder to the OS trash (or deletes it on request) and drops the model_file rows under it - POST /model-files/delete's unlink authority over a whole subtree, including files the shelf does not list. Takes no host path: the directory is contained against its registered folder by `resolve_subfolder` (no `..`, no link or dot-name on the way, realpath inside), links inside are removed as links and never walked, only per-item folders whose files the shelf may unlink are eligible, and the removal must match the fingerprint of the dry run that listed it; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # The folder tree's `Open in file manager`: the host-GUI spawn of
    # POST /models/{model_id}/open-location, for a directory rather than a
    # model's, so the same red line.
    ("POST", "/api/v1/model-folders/{folder_id}/open"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3.1 RED LINE: opens a registered model folder, or a directory contained inside it, in the host file manager (open_in_file_manager → os.startfile/open/xdg-open - the same host-GUI spawn as models/{model_id}/open-location and reference-folders/open); loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    ("POST", "/api/v1/model-folders/pick-up"): RoutePolicy(
        _LOCAL,
        justification="§16.3 walks every registered host path and registers the model files it finds by name - the background folder scan's authority, narrowed to the files named; takes no host path; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # ── model_moves.py (shelf plan B7; §16.3 host-capability) ───────────────
    # The strongest filesystem authority the shelf has: this block writes new
    # files into a registered host folder and unlinks files out of another one.
    # The read (GET) is on the same tier rather than OWNER_ONLY because it is
    # the control surface of that operation - how a move is watched, next to the
    # DELETE that stops one - so a caller who may not start a move may not
    # observe or steer one either. It is NOT because the filenames are otherwise
    # unreachable: a remote owner is 200 on GET /adapters, which already serves
    # locations[].folder_path and locations[].relpath for every copy. (The
    # earlier "barred from every route that could produce them" reasoning was
    # false and was corrected in the B7 sign-off.)
    ("POST", "/api/v1/model-moves"): RoutePolicy(
        _LOCAL,
        justification="§16.3 writes model files into a registered host folder and unlinks them from another - strictly more filesystem authority than reference-folders/move-pictures, which is already on this tier; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("GET", "/api/v1/model-moves"): RoutePolicy(
        _LOCAL,
        justification="§16.3 the control surface of an in-flight host-filesystem move - how one is watched, beside the DELETE that stops one - so the tier that alone can start a move is the tier that may observe and steer it; not a secrecy claim about the relpaths, which GET /adapters already serves",
    ),
    ("POST", "/api/v1/model-folders/{folder_id}/relocate"): RoutePolicy(
        _LOCAL,
        justification="§16.3 takes a caller-supplied host path and moves every file a folder PixlStash owns into it, then unlinks the originals - the reference-folders/{folder_id}/relocate class with the file movement of POST /model-moves; the managed store and (since #905) PixlStash's own download folder, whose new location is recorded for every downloader; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("DELETE", "/api/v1/model-moves"): RoutePolicy(
        _LOCAL,
        justification="§16.3 cancels an in-flight host-filesystem move; halting the owner's own file operation is the same authority as starting it; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # ── model_icons.py (shelf plan, the sixth verb) ────────────────────────
    # OWNER_ONLY, not the §16.3 locality tier. The icon store lives beside the
    # hub and is written and read by PixlStash alone: no route here takes,
    # walks or serves a caller-supplied host path. The GET serves bytes, but
    # they are bytes PixlStash put there itself under a name it computed, which
    # is categorically not the ai-toolkit sample route's "read inside a folder
    # the owner registered".
    ("POST", "/api/v1/models/{model_id}/icon"): RoutePolicy(
        _OWNER,
        justification="Stores an uploaded image in the hub's own icon store and points the caller's own model at it; no host path taken; POST blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/model-icons/{sha256}"): RoutePolicy(
        _OWNER,
        justification="Serves one icon PixlStash itself stored, addressed by the content hash it computed; the path segment is validated as a digest and contained against the icon directory; owner only",
    ),
    ("POST", "/api/v1/models/icons/clear"): RoutePolicy(
        _OWNER,
        justification="Clears the icon column on the caller's own models; writes one hub column and no filesystem; POST blocked for READ tokens; owner only",
    ),
    # ── model_stacks.py (shelf plan F5) ────────────────────────────────────
    # OWNER_ONLY and deliberately NOT the §16.3 locality tier its shelf
    # neighbours sit on: not one of these routes touches the host filesystem.
    # Detection reads `model` rows the scan already wrote, and applying, fusing,
    # unstacking, covering and releasing a member write hub columns, so there is
    # no host path taken, walked, written or unlinked. They surface
    # folder ids, never paths - the same reason the shelf's other read routes
    # stayed owner_only while the folder mutators moved to the locality tier.
    ("GET", "/api/v1/model-stacks/proposals"): RoutePolicy(
        _OWNER,
        justification="Dry run over the caller's own shelf; reads hub rows only, writes nothing, takes no host path; owner only",
    ),
    ("POST", "/api/v1/model-stacks"): RoutePolicy(
        _OWNER,
        justification="Collapses the owner's own models into a stack, optionally fusing stacks it absorbs; writes hub columns only, no filesystem access; POST blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/model-stacks/{stack_id}"): RoutePolicy(
        _OWNER,
        justification="Breaks up one of the owner's own stacks; clears two hub columns and deletes the adapter_stack row, touching no file on disk; DELETE blocked for READ tokens; owner only",
    ),
    ("PATCH", "/api/v1/model-stacks/{stack_id}/cover"): RoutePolicy(
        _OWNER,
        justification="Chooses which member covers one of the owner's own stacks; renumbers stack_position in the hub, touching no file on disk; PATCH blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/model-stacks/{stack_id}/members/{model_id}"): RoutePolicy(
        _OWNER,
        justification="Releases one member of one of the owner's own stacks; clears two hub columns and may delete the emptied adapter_stack row, touching no file on disk; DELETE blocked for READ tokens; owner only",
    ),
    # ── model_imports.py (shelf plan B7; §16.3 host-capability) ────────────
    # The listing walks a registered output root; the import writes into one
    # registered folder and may unlink from another. Neither takes a host path:
    # the import names a run *inside* a registered folder and the server joins
    # and contains it.
    ("GET", "/api/v1/model-folders/{folder_id}/runs"): RoutePolicy(
        _LOCAL,
        justification="§16.3 walks a registered ai-toolkit output root and reads every run folder and config under it - the same authority as POST model-folders and reference-folders/detect-sidecars; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    (
        "GET",
        "/api/v1/model-folders/{folder_id}/runs/{run_name}/samples/{filename}",
    ): RoutePolicy(
        _LOCAL,
        justification="§16.3 reads inside a registered ai-toolkit output root and writes nothing - the same authority class as POST model-folders. NOT a subset of the listing beside it: that returns metadata for names matching the sample regex, this returns raw bytes for any allowlisted extension, which is a new capability rather than a narrower one. Both path segments are names joined and contained against the registered path, the samples directory is contained too (a symlinked one would otherwise become its own safe base), and the extension is allowlisted so nothing but an image can be served from our origin; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("DELETE", "/api/v1/model-folders/{folder_id}/runs/{run_name}"): RoutePolicy(
        _LOCAL,
        justification="§16.3 moves one run folder of a registered ai-toolkit output root to the host trash - POST /model-files/delete's authority over a run. Takes no host path: the run is a name joined and contained against the registered root, a link is refused, and so is a folder a training job may still write into; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/model-imports"): RoutePolicy(
        _LOCAL,
        justification="§16.3 copies a run's files into a registered host folder and, when the source folder carries delete_after_import, unlinks them from the output root - the same filesystem authority as POST /model-moves; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # The imported previews, read back off the shelf. NOT owner_only, and the
    # plan that asked for them said owner_only on the grounds that they are
    # addressed by a row id with no host path crossing the wire. That is exactly
    # the argument the matrix records as **not** the argument: GET
    # /adapters/{sha256}/file takes no host path either and is on this tier,
    # because what decides the tier is the authority exercised - reading bytes
    # out of a folder the owner registered - not what the route accepts. The
    # listing walks one directory inside that folder and reports names of files
    # PixlStash never registered, which is the folder scan's authority in miniature; the
    # byte route is the sample route beside it with the run replaced by a shelf
    # row. Both are kept on one tier so a caller who cannot fetch a preview is
    # not handed a list of them.
    ("GET", "/api/v1/models/{model_id}/samples"): RoutePolicy(
        _LOCAL,
        justification="§16.3 lists one directory inside a registered model folder, reporting filenames of files PixlStash never registered - the folder scan's walk-a-registered-root authority, narrowed to one directory; kept on the byte route's tier so a caller who cannot fetch a preview is not handed a list of them; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("GET", "/api/v1/models/{model_id}/samples/{filename}"): RoutePolicy(
        _LOCAL,
        justification="§16.3 serves raw image bytes out of a registered model folder - GET /adapters/{sha256}/file's authority class exactly, and the shelf-side twin of model-folders/{folder_id}/runs/{run_name}/samples/{filename}. Takes no host path (a model.id addresses a row the importer wrote), which per the 2026-08-11 correction is not the argument for owner_only. Two containment joins, not one: the samples directory against the registered folder path, because a symlinked <stem>_samples would otherwise become its own safe base, then the filename against that resolved directory, because a folder-level join alone would let ../alice.safetensors through; the extension is allowlisted so nothing but an image is served from our origin; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # ── model_files.py (shelf plan F6, `Add file`; §16.3 host-capability) ──
    # The one shelf route that READS a caller-supplied host path - the loose
    # file it copies is by definition in a folder nobody registered - and it
    # writes into a registered folder. Both halves are already on this tier
    # (POST /model-folders takes a path, POST /model-moves writes files), so it
    # is on it for both. It never unlinks: the source is the owner's own file.
    ("POST", "/api/v1/model-files"): RoutePolicy(
        _LOCAL,
        justification="§16.3 takes a caller-supplied host path, copies that file into a registered host folder and registers it - the POST /model-folders path-taking class carrying the file writing of POST /model-moves, minus the unlink; the read is bounded to one regular .safetensors file and the write is contained against the destination folder; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # The unlink half (#933), and the shelf's only destructive verb. Takes no
    # host path - the ids address rows the scanner wrote - but it REMOVES the
    # owner's files, which is the unlink of POST /model-moves without the copy
    # that justifies it, so it sits on the same tier as every other shelf route
    # that writes the host filesystem.
    # ── model_downloads.py ────────────────────────────────────────────────
    ("POST", "/api/v1/model-downloads"): RoutePolicy(
        _LOCAL,
        justification="§16.3 fetches a model file and writes it into the registered download folder, registering it - POST /model-files' file-writing class with the read coming off the network instead of the disk; takes no host path and no URL (the link is looked up server-side by file name: in the committed template list, else in the templates the owner's configured ComfyUI serves, taken from there only as https on huggingface.co for a .safetensors or .gguf file, every redirect hop held to Hugging Face before it is asked), the name is contained against the folder and must carry a shelf suffix; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # Stops a download and discards its own partial file; returns nothing but
    # whether one was running.
    ("POST", "/api/v1/model-downloads/{download_id}/cancel"): RoutePolicy(_OWNER),
    # ── plugins.py (Settings > Plugins, #3297) ────────────────────────────
    # The catalogue is the published repository's own text, verbatim, like the
    # plugin lists beside it, and the install it drives is not a READ token's
    # to make, so it carries their owner tier rather than ANY_TOKEN.
    ("GET", "/api/v1/plugins/catalogue"): RoutePolicy(
        _OWNER,
        justification="Lists the plugins published in the PixlStash-plugins repository: third-party text read without importing it, like GET /pictures/plugins and GET /taggers, and the only thing it drives (POST /plugins/install) is not a READ token's; owner only",
    ),
    # Installing runs pip on this host and writes code the server process
    # will import. LOCAL rather than LOOPBACK on purpose, as the maintainer's
    # design for #3297 asks: the body is a catalogue name and nothing else (no
    # path, URL or ref), so what can land is the reviewed repository at main.
    # It is the first LOCAL route that runs third-party code here. The
    # LOOPBACK installs (POST /studio/figures/install, POST
    # /comfyui/pack/install, POST /comfyui/node-packs/{pack_id}/install) are
    # also fixed or curated lists. This one follows the #3297 ruling instead,
    # because the pane must work from a browser on the LAN, over Tailscale and
    # in Docker, where the peer is never loopback. Do not "fix" it to match.
    ("POST", "/api/v1/plugins/install"): RoutePolicy(
        _LOCAL,
        justification="§16.3 runs pip on this host and copies a plugin into the user plugin folder, where the server process imports it; takes a catalogue name and nothing else (no host path, no URL, no ref: the plugin is fetched from the PixlStash-plugins repository at main and refused unless published there), and an install that needs any package stops first, until the owner agrees to exactly the packages pip listed. LOCAL rather than LOOPBACK is deliberate, per the maintainer's #3297 design: the caller only picks among reviewed catalogue names, and the pane must work from the LAN, over Tailscale and in Docker, where the peer is never loopback. The loopback installs (POST /studio/figures/install, POST /comfyui/pack/install, POST /comfyui/node-packs/{pack_id}/install) are not the model for it; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("GET", "/api/v1/plugins/install"): RoutePolicy(
        _LOCAL,
        justification="§16.3 the install's own progress: the plugin name, pip's resolution and pip's error text, which can carry host paths from the server's Python environment; kept on the install's tier so a caller who cannot install is not handed it; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # The delete's undo: the same files back out of the trash, so the same tier.
    ("POST", "/api/v1/model-files/delete/undo"): RoutePolicy(
        _LOCAL,
        justification="§16.3 undo of POST /model-files/delete: moves the files that delete sent to the OS trash back to the paths they were removed from and restores the hub rows it dropped. Takes no host path: the body is the in-memory token the delete answered with, and every path it restores is one that delete itself contained against a registered folder and trashed; nothing at a path is ever replaced; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/model-files/delete"): RoutePolicy(
        _LOCAL,
        justification="§16.3 unlinks the owner's model files (OS trash by default, permanent on request) out of registered host folders - the unlink half of POST /model-moves standing alone, and the shelf's only destructive verb. Takes no host path: the ids address rows the scanner wrote, every path is contained against its registered folder - lexically for the file so a symlinked model loses its link and not the bytes it points at, and by realpath for the directory holding it so no symlinked component can redirect the unlink (`_contained_path`) - and only `user` and `managed` folders are eligible, so PixlStash's own engine roots, the InsightFace packs and the shared HuggingFace cache are refused whole; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # Keep one copy of a duplicated model and remove the rest (#1439). The same
    # unlink as the delete above, narrowed to the copies the caller did NOT name,
    # so it sits on the same tier for the same reason. It destroys fewer bytes
    # and no rows at all - the removed copies keep their `model_file` row at
    # `state = 'removed'` - but "fewer bytes" is not a weaker authority.
    ("POST", "/api/v1/model-files/merge"): RoutePolicy(
        _LOCAL,
        justification="§16.3 unlinks the owner's redundant model copies (OS trash by default, permanent on request) out of registered host folders - POST /model-files/delete's unlink narrowed to the copies of a model other than the one the body names as the keeper, so it is that route's authority class exactly. Takes no host path: the body names a model.id and a (folder_id, relpath) the scanner wrote, every path is contained against its registered folder by the same `_contained_path`, and only the copies being REMOVED need a folder whose contents are the owner's. It also reads the owner's configured ComfyUI for its advertised model list, which is the same outbound read the run pre-flight already makes on the same credential; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # ── filesystem.py (§16.3 host-capability; Step-3 → LOCAL_OWNER_ONLY) ─────
    ("GET", "/api/v1/filesystem/browse"): RoutePolicy(
        _LOCAL,
        justification="§16.3 host FS browse; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true; discharges CSO §16.3 accepted-risk",
    ),
    ("GET", "/api/v1/filesystem/places"): RoutePolicy(
        _LOCAL,
        justification="§16.3 host FS read: names the host's drives, mounted disks and home folders for the folder picker - a fixed, smaller answer than GET /filesystem/browse of the same places, filtered through the same validate_reference_folder_path chokepoint and filesystem_roots; takes no path; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/filesystem/folders"): RoutePolicy(
        _LOCAL,
        justification="§16.3 host FS mkdir; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    # ── folder_structure.py (§16.3 host-capability; v1.11 Phase 2) ──────────
    ("POST", "/api/v1/folder-structure/read"): RoutePolicy(
        _LOCAL,
        justification="§16.3 host FS read: takes a caller-supplied host path and walks it RECURSIVELY, decoding pictures off the disk, so it is GET /filesystem/browse's path-authority class and then some (browse lists one directory) and must not be a second, weaker way to ask what is on the disk. The blocklist runs on the realpath, not the string the caller sent (the same correction GET /libraries/inspect landed), AND again on every directory the walk descends into - a root-only check is a check on one string, and POST {path:'/'} names no restricted directory while walking every one of them. It writes nothing - no row is created, no file is moved or renamed - but what it RETURNS is a map of the owner's folder names and picture counts; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("GET", "/api/v1/folder-structure/read/status"): RoutePolicy(
        _LOCAL,
        justification="§16.3: carries the read's RESULT, which is the folder map itself - the same host information the POST is tiered for, so polling must not be a lower bar than starting; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("DELETE", "/api/v1/folder-structure/read"): RoutePolicy(
        _LOCAL,
        justification="§16.3: cancels the owner's in-flight read - authority over another principal's operation, on the same tier as the route that starts it; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    # ── folder_structure.py commit (§16.3 host-capability; v1.11 Phase 3) ───
    ("POST", "/api/v1/folder-structure/commit"): RoutePolicy(
        _LOCAL,
        justification="§16.3: commits an accepted mapping over the same host path the read already walked - registers it for in-place indexing (the reference-folders/POST write) and creates the projects/people/sets/tags it names. For a library still on its first import it is also the only way that import becomes a library: when the commit finishes it renames the temporary database onto vault.db and closes and reopens the active vault, resetting every client's session - POST /libraries/active's class, which the removed /promote route used to carry; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("GET", "/api/v1/folder-structure/commit/status"): RoutePolicy(
        _LOCAL,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="§16.3: carries the commit's result, the same host-path class as GET .../read/status; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1). HUB_ONLY admission because the state it reports lives on the Server, not in any vault, and it has to keep answering while the library is closed and reopened - which is exactly what the end of a first import does. It keeps the library pin: what it returns is library content.",
    ),
    ("DELETE", "/api/v1/folder-structure/commit"): RoutePolicy(
        _LOCAL,
        library_access=LibraryAccessMode.HUB_ONLY,
        justification="§16.3: stops the owner's in-flight commit (abort, or 'organise later') - authority over another principal's operation, on the same tier as the route that starts it, exactly as DELETE .../read is to POST .../read; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1). HUB_ONLY admission alongside its status sibling: it writes one flag on server-held state and touches no vault, and refusing it mid-swap would leave the owner unable to stop work they can still see running. It keeps the library pin.",
    ),
    # ── import_folders.py (§16.3 host-capability) ───────────────────────────
    (
        "GET",
        "/api/v1/import-folders",
    ): _LIST_AWARE,  # self-filters to empty for scoped tokens
    ("POST", "/api/v1/import-folders"): RoutePolicy(
        _LOCAL,
        justification="§16.3 import-folder create; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("PATCH", "/api/v1/import-folders/{folder_id}"): RoutePolicy(
        _LOCAL,
        justification="§16.3 import-folder update; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("DELETE", "/api/v1/import-folders/{folder_id}"): RoutePolicy(
        _LOCAL,
        justification="§16.3 import-folder delete; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    # ── reference_folders.py (§16.3 host-capability) ────────────────────────
    (
        "GET",
        "/api/v1/reference-folders",
    ): _LIST_AWARE,  # self-filters to empty for scoped tokens
    ("GET", "/api/v1/reference-folders/detect-sidecars"): RoutePolicy(
        _LOCAL,
        justification="§16.3 walks host path; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("POST", "/api/v1/reference-folders"): RoutePolicy(
        _LOCAL,
        justification="§16.3 reference-folder create; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("PATCH", "/api/v1/reference-folders/{folder_id}"): RoutePolicy(
        _LOCAL,
        justification="§16.3 reference-folder update; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("POST", "/api/v1/reference-folders/{folder_id}/relocate"): RoutePolicy(
        _LOCAL,
        justification="§16.3 reference-folder relocate; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("POST", "/api/v1/reference-folders/{folder_id}/move-pictures"): RoutePolicy(
        _LOCAL,
        justification="§16.3 move pictures on host FS; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("POST", "/api/v1/reference-folders/{folder_id}/metadata/export"): RoutePolicy(
        _LOCAL,
        justification="§16.3 write sidecars to host FS; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("POST", "/api/v1/reference-folders/{folder_id}/metadata/import"): RoutePolicy(
        _LOCAL,
        justification="§16.3 read sidecars from host FS; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("DELETE", "/api/v1/reference-folders/{folder_id}"): RoutePolicy(
        _LOCAL,
        justification="§16.3 reference-folder delete; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3)",
    ),
    ("POST", "/api/v1/reference-folders/{folder_id}/open"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3 RED LINE: opens a folder in the host file manager (drives the server's host shell); loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    ("POST", "/api/v1/server/restart"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3 RED LINE: restarts the server process; loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    # ── pictures: single-object reads (enforce_picture_scope) → PICTURE_SCOPED
    ("GET", "/api/v1/pictures/{id}.{ext}"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/{id}/metadata"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/{id}/character_likeness"): RoutePolicy(
        _PIC,
        id_param="id",
        character_query_params=("reference_character_id", "character_id"),
    ),
    ("GET", "/api/v1/pictures/{id}/detections"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/{id}/faces"): RoutePolicy(_PIC, id_param="id"),
    ("POST", "/api/v1/pictures/{id}/faces/detail-boxes"): RoutePolicy(
        _PIC, id_param="id"
    ),
    ("GET", "/api/v1/pictures/{id}/{field}"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/{id}/anomaly_region"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/{id}/text"): RoutePolicy(_PIC, id_param="id"),
    # Re-reads one picture's text: derived data only, nothing the owner wrote is
    # touched. Same class as the other per-picture mutations; READ tokens are
    # refused earlier by the middleware (POST not in READ_SAFE).
    ("POST", "/api/v1/pictures/{id}/text/read"): RoutePolicy(_PIC, id_param="id"),
    # Renders a selection's mask on one picture (the Edit tab's preview):
    # derived from the picture's own pixels, nothing is written.
    ("POST", "/api/v1/pictures/{id}/mask"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/thumbnails/{id}.webp"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/storyboards/{id}.webp"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/waveforms/{id}.json"): RoutePolicy(_PIC, id_param="id"),
    # #2807: a browser-playable copy of the picture's own video. The POST starts
    # an ffmpeg job: one per picture (deduplicated), one at a time server-wide.
    # READ tokens are refused the POST by the middleware (not in READ_SAFE).
    ("GET", "/api/v1/pictures/video-copies/{id}/status"): RoutePolicy(
        _PIC, id_param="id"
    ),
    ("POST", "/api/v1/pictures/video-copies/{id}"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/video-copies/{id}.mp4"): RoutePolicy(_PIC, id_param="id"),
    ("PATCH", "/api/v1/pictures/{id}"): RoutePolicy(_PIC, id_param="id"),
    ("POST", "/api/v1/pictures/{id}/face"): RoutePolicy(_PIC, id_param="id"),
    ("DELETE", "/api/v1/pictures/{id}/face/{index}"): RoutePolicy(_PIC, id_param="id"),
    ("DELETE", "/api/v1/pictures/{id}"): RoutePolicy(_PIC, id_param="id"),
    ("DELETE", "/api/v1/pictures"): RoutePolicy(
        _PIC, body_ids="picture_ids"
    ),  # loops enforce_picture_scope over every id
    # ── pictures: list / search / batch-filter (fetch_scope_allowed) → SCOPED_LIST
    ("GET", "/api/v1/pictures"): _LIST_AWARE,
    ("GET", "/api/v1/pictures/stream"): _LIST_AWARE,
    ("GET", "/api/v1/pictures/count"): _LIST_AWARE,
    ("GET", "/api/v1/pictures/search"): _LIST_AWARE,
    ("GET", "/api/v1/pictures/stats"): _LIST_AWARE,
    ("GET", "/api/v1/pictures/likeness-groups"): _LIST_AWARE,
    ("GET", "/api/v1/pictures/comfyui_models"): _LIST_AWARE,
    ("GET", "/api/v1/pictures/comfyui_loras"): _LIST_AWARE,
    # Workflows behind the in-scope pictures only (#1616); never /workflows*.
    ("GET", "/api/v1/pictures/workflows"): _LIST_AWARE,
    (
        "GET",
        "/api/v1/pictures/export",
    ): _LIST_AWARE,  # generate_zip scope-filters via fetch_scope_allowed
    # The GET with its ids in the body; READ_SAFE.
    ("POST", "/api/v1/pictures/export"): _LIST_AWARE,
    (
        "POST",
        "/api/v1/pictures/thumbnails",
    ): _LIST_AWARE,  # READ_SAFE; scope-filters ids
    (
        "POST",
        "/api/v1/pictures/tags/bulk_fetch",
    ): _LIST_AWARE,  # READ_SAFE; scope-filters ids
    (
        "POST",
        "/api/v1/pictures/tags/summary",
    ): _LIST_AWARE,  # READ_SAFE; scope-filters ids
    (
        "POST",
        "/api/v1/pictures/character_likeness/batch",
    ): _LIST_AWARE,  # drops out-of-scope ids via fetch_scope_allowed
    ("POST", "/api/v1/pictures/plugins/{name}"): _LIST_AWARE,
    ("PATCH", "/api/v1/pictures/project"): _LIST_AWARE,
    ("POST", "/api/v1/pictures/apply-scores"): _LIST_AWARE,
    # The owner's own heart on a picture: a share token never marks one.
    ("POST", "/api/v1/pictures/favourite"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/pictures/detect"): _LIST_AWARE,
    (
        "POST",
        "/api/v1/pictures/face-search",
    ): _LIST_AWARE,  # READ_SAFE; scope-filters ids
    (
        "POST",
        "/api/v1/pictures/likeness-search",
    ): _LIST_AWARE,  # READ_SAFE; scope-filters ids
    ("POST", "/api/v1/pictures/impossible-tags/clear"): _LIST_AWARE,
    ("POST", "/api/v1/pictures/impossible-tags/restore"): _LIST_AWARE,
    ("GET", "/api/v1/tags"): _LIST_AWARE,
    # ── pictures: owner-only surfaces ───────────────────────────────────────
    # Retargeted ANY_TOKEN -> OWNER_ONLY on 2026-08-15 (#326), for the reason
    # its tagger sibling was: every field is verbatim text out of a plugin's
    # own class body, half of them from a .py file the owner dropped in, and
    # the only thing the list drives (POST /pictures/plugins/{name}) a READ
    # token cannot call. Leaving it any_token while retargeting GET /taggers
    # would have been the same argument reaching two answers.
    ("GET", "/api/v1/pictures/plugins"): RoutePolicy(
        _OWNER,
        justification="Image plugin list; third-party plugin text, and the run endpoint beside it is owner-only",
    ),
    ("GET", "/api/v1/sort_mechanisms"): RoutePolicy(_ANY),
    # Import status is NOT ANY_TOKEN: the completed payload carries per-object
    # data (``results[].picture_id``, ``results[].file`` the vault-relative
    # filename, and ``scrapheaped_picture_ids``) for pictures anywhere in the
    # vault. ``ANY_TOKEN``'s contract is that a route returns no per-object
    # resource data, so declaring it there handed a resource-scoped share token
    # the ids and filenames of pictures its own thumbnail route refuses. Both
    # routes serve the owner's own import UI (their POST siblings are already
    # OWNER_ONLY, so nobody who cannot start an import has a task to poll), which
    # makes OWNER_ONLY the correct tier and not a narrowing of any live caller.
    ("GET", "/api/v1/pictures/import/status"): RoutePolicy(
        _OWNER,
        justification=(
            "Import job status; the completed payload names imported/duplicate/"
            "scrapheaped picture ids and vault filenames, so it is per-object "
            "owner data, not a progress counter"
        ),
    ),
    ("GET", "/api/v1/pictures/import/staging/{staging_id}/status"): RoutePolicy(
        _OWNER,
        justification=(
            "Async staging import status; same per-object payload as "
            "GET /pictures/import/status (scrapheaped_picture_ids), and its "
            "open/files/commit siblings are already owner only"
        ),
    ),
    # ANY_TOKEN and it must stay payload-clean to earn that: a share token can
    # legitimately start a ZIP export (GET /pictures/export is scoped_list) and
    # therefore has to be able to poll it, so the tier cannot be raised to match
    # its OTHER sibling, POST /pictures/export/folder (loopback_owner_only).
    # The folder branch used to return that export's absolute host path here,
    # which is owner data in an any_token payload - it no longer does. Do not
    # put a host path, a picture id or a filename in this response.
    # Neither route is an object check the gate can make: both answer only the
    # credential that started the export, checked in the handler against the
    # starter the task records (routes/pictures/_export.py, owned_export).
    ("GET", "/api/v1/pictures/export/status"): RoutePolicy(_ANY),
    ("GET", "/api/v1/pictures/export/download/{task_id}"): RoutePolicy(_ANY),
    ("POST", "/api/v1/pictures/export/cancel/{task_id}"): RoutePolicy(
        _OWNER,
        justification="Stops a running export (Abort) or drops a finished one; POST not in READ_SAFE, so READ tokens are blocked; owner only. The handler still answers only the export's starter (owned_export), so the owner cannot stop a share token's export",
    ),
    ("POST", "/api/v1/pictures/export/folder"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3 RED LINE (#291): writes exported pictures straight onto the host disk and, once done, opens the destination in the host file manager (same host-GUI spawn as pictures/open-location, via pixlstash/utils/host_open.py); loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    ("POST", "/api/v1/pictures/export/folder/selection"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3 RED LINE: POST /pictures/export/folder with the selection's ids in the body (#3496), the same host write and file-manager spawn; loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    ("POST", "/api/v1/pictures/share-copies"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3 host write (#2417): writes picture copies into a staging folder on the host disk and returns their absolute host paths, which only a process on that machine (the desktop app) can use; loopback-only like its sibling export/folder, allow_remote_host_ops can NOT loosen it. Remote and scoped sessions use the ZIP export",
    ),
    # Open with (edit copies): the GET reveals which applications the host has
    # installed, the POST writes an edit copy to the host disk and spawns a host
    # GUI program on it. Both are about the host, not about any row, so they
    # sit on the share-copies / open-location tier.
    ("GET", "/api/v1/open-with"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3 host capability: lists the applications installed on the machine running PixlStash for a picture's file type, which is owner data about the host; loopback-only like its POST sibling, allow_remote_host_ops can NOT loosen it",
    ),
    ("POST", "/api/v1/open-with"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3.1 RED LINE: writes an edit copy of a picture onto the host disk and spawns a host GUI program on it (gio launch / open -a / IAssocHandler.Invoke - the same host-GUI authority as pictures/{id}/open-location); the picture is named by picture_id in the body and the program is only ever one the OS listed for the file type, never one the request names; loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    ("POST", "/api/v1/pictures/import"): RoutePolicy(
        _OWNER,
        justification="Import pictures; POST blocked for READ tokens; owner only",
    ),
    # Async streaming-staging import (#459). These stream client-provided upload
    # bytes into the vault and hand off to a background import task - they do NOT
    # read the host filesystem, so OWNER_ONLY is correct (mirrors POST
    # /pictures/import), NOT the §16.3 LOCAL_OWNER_ONLY host-capability tier.
    ("POST", "/api/v1/pictures/import/staging"): RoutePolicy(
        _OWNER,
        justification="Open async import staging session; upload path; owner only",
    ),
    ("POST", "/api/v1/pictures/import/staging/{staging_id}/files"): RoutePolicy(
        _OWNER,
        justification="Stream upload bytes into a staging session; owner only",
    ),
    ("POST", "/api/v1/pictures/import/staging/{staging_id}/commit"): RoutePolicy(
        _OWNER,
        justification="Hand staging off to the background import task; owner only",
    ),
    ("DELETE", "/api/v1/pictures/import/staging/{staging_id}"): RoutePolicy(
        _OWNER,
        justification="Cancel a staging session or stop its import; owner only",
    ),
    ("POST", "/api/v1/pictures/score_character_likeness"): RoutePolicy(
        _OWNER, justification="Owner scoring op; POST not in READ_SAFE; owner only"
    ),
    ("POST", "/api/v1/pictures/{id}/open-location"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3 RED LINE: opens the file location in the host file manager (drives the server's host shell); loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    ("POST", "/api/v1/pictures/scrapheap/restore"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("DELETE", "/api/v1/pictures/scrapheap"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("POST", "/api/v1/pictures/scrapheap/delete-preview"): RoutePolicy(
        _OWNER,
        justification="Returns protected reference-original file paths; owner only",
    ),
    # PICTURE_SCOPED, like every other per-picture mutation on this surface, and
    # shaped exactly like ("DELETE", "/api/v1/pictures") above. The in-place
    # write is a metadata-only EXIF-orientation splice: the entropy-coded pixel
    # stream is copied through byte for byte, the whole prior state is one
    # enumerated value 1–8, so the operation is exactly reversible by the
    # ordinary undo machinery (§21.5) - and a file on a reference folder is
    # refused at the sink and reported ``unsupported`` rather than rewritten.
    # None of that is a destructive edit of someone else's original, so a
    # write-enabled grant that already reaches the picture is the right level.
    # READ tokens never arrive here at all: the auth middleware refuses a
    # non-GET from a READ token unless the path is in READ_SAFE_POST_PATHS, and
    # this one deliberately is not - that is what makes "write-enabled" the
    # operative condition and leaves the gate to answer "reaches this picture".
    # The gate resolves body_ids element by element and raises on the first id
    # out of scope, before the handler runs, so a mixed batch is refused whole
    # and rotates nothing. (#950)
    # v1.11 Phase 4b. Picture-scoped rather than §16.3 local, and the line is
    # the same one rotate sits on: the caller supplies no host path. It names
    # pictures, and the server computes both the root and the destination from
    # a layout only the LOCAL tier could have set. What moves is a file the
    # library already manages, inside the root it already lives in, and the
    # whole batch is one undo on the operation log.
    ("GET", "/api/v1/pictures/{id}/layout"): RoutePolicy(_PIC, id_param="id"),
    ("POST", "/api/v1/pictures/layout/move-to-match"): RoutePolicy(
        _PIC,
        body_ids="picture_ids",
        justification=(
            "Moves pictures the caller names to the folder this library's own "
            "layout renders for them - no caller-supplied path, no root the "
            "caller chose, and nothing outside the library root (a source that "
            "resolves outside it, or is a symlink, is refused at the planner). "
            "Write-enabled picture-scoped grant, the POST /pictures/rotate "
            "class. READ tokens are refused earlier by the middleware: POST is "
            "not in READ_SAFE. Gate loops enforce_picture_scope over every id."
        ),
    ),
    # Not picture-scoped like DELETE /pictures, whose soft delete is this
    # route's last step: it also WRITES into a second library, and a share
    # grant reaches pictures in one library, never the registry.
    ("POST", "/api/v1/pictures/move-to-library"): RoutePolicy(
        _LOCAL,
        justification=(
            "§16.3 tier for POST /libraries/active's reason, not the "
            "path-authority one: it opens a library that is not the active one "
            "with write authority, runs its pending migrations and holds the "
            "switch lock while it copies, and its refusals carry that "
            "library's host folder path, as the switch's do. It takes a "
            "registry uuid, never a caller-supplied path, and the destination "
            "is that library's own root. The gate pins the credential to the "
            "ACTIVE library; the handler asks the same token_covers_library of "
            "the TARGET, which the gate cannot see because it is named in the "
            "body, so a token good for one library cannot write into another. "
            "READ tokens are refused earlier by the middleware: POST is not in "
            "READ_SAFE; owner + loopback/LAN/Tailscale, or remote owner iff "
            "allow_remote_host_ops=true (§16.3.1)"
        ),
    ),
    ("POST", "/api/v1/pictures/rotate"): RoutePolicy(
        _PIC,
        body_ids="picture_ids",
        justification="In-place rotate splices only the EXIF orientation (pixels byte-identical, exactly reversible, reference-folder files refused at the sink), so a write-enabled picture-scoped grant is the right level. READ tokens are refused earlier by the middleware: POST not in READ_SAFE. Gate loops enforce_picture_scope over every id",
    ),
    # ── tags.py: single-picture tag mutations (enforce_picture_scope) ────────
    ("POST", "/api/v1/pictures/{id}/tags"): RoutePolicy(_PIC, id_param="id"),
    ("GET", "/api/v1/pictures/{id}/tags"): RoutePolicy(_PIC, id_param="id"),
    ("DELETE", "/api/v1/pictures/{id}/tags/{tag_id}"): RoutePolicy(_PIC, id_param="id"),
    ("POST", "/api/v1/pictures/{id}/tags/remove_all"): RoutePolicy(_PIC, id_param="id"),
    ("POST", "/api/v1/pictures/tags/bulk_add"): RoutePolicy(
        _PIC, body_ids="picture_ids"
    ),
    ("POST", "/api/v1/pictures/tags/bulk_remove"): RoutePolicy(
        _PIC, body_ids="picture_ids"
    ),
    ("DELETE", "/api/v1/pictures/{id}/tags"): RoutePolicy(_PIC, id_param="id"),
    # ── tag_predictions.py: #504 mutators (enforce_picture_scope) ────────────
    ("GET", "/api/v1/pictures/{id}/tag_predictions"): RoutePolicy(_PIC, id_param="id"),
    ("POST", "/api/v1/pictures/{id}/tag_predictions/{tag}/confirm"): RoutePolicy(
        _PIC, id_param="id"
    ),
    ("POST", "/api/v1/pictures/{id}/tag_predictions/{tag}/reject"): RoutePolicy(
        _PIC, id_param="id"
    ),
    ("POST", "/api/v1/pictures/{id}/tag_predictions/delete"): RoutePolicy(
        _PIC, id_param="id"
    ),
    ("POST", "/api/v1/pictures/{id}/reset_tags"): RoutePolicy(_PIC, id_param="id"),
    ("POST", "/api/v1/pictures/{id}/reset_description"): RoutePolicy(
        _PIC, id_param="id"
    ),
    ("POST", "/api/v1/pictures/reset_tags"): RoutePolicy(_PIC, body_ids="picture_ids"),
    ("POST", "/api/v1/pictures/reset_description"): RoutePolicy(
        _PIC, body_ids="picture_ids"
    ),
    ("GET", "/api/v1/tagger/label-thresholds"): RoutePolicy(_ANY),
    # ── stacks.py ───────────────────────────────────────────────────────────
    (
        "GET",
        "/api/v1/stacks/{stack_id}",
    ): _LIST_AWARE,  # returns pictures filtered by fetch_scope_allowed
    ("GET", "/api/v1/stacks/{stack_id}/pictures"): _LIST_AWARE,
    ("GET", "/api/v1/pictures/{picture_id}/stack"): _LIST_AWARE,
    ("POST", "/api/v1/stacks"): RoutePolicy(
        _OWNER, justification="Create stack; POST blocked for READ tokens; owner only"
    ),
    ("PATCH", "/api/v1/stacks/{stack_id}/order"): RoutePolicy(
        _OWNER, justification="Reorder stack; PATCH blocked for READ tokens; owner only"
    ),
    ("POST", "/api/v1/stacks/{stack_id}/members"): RoutePolicy(
        _OWNER,
        justification="Add stack members; POST blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/stacks/{stack_id}/members"): RoutePolicy(
        _OWNER,
        justification="Remove stack members; DELETE blocked for READ tokens; owner only",
    ),
    ("PATCH", "/api/v1/stacks/{stack_id}/members/{picture_id}"): RoutePolicy(
        _OWNER,
        justification="Set member position; PATCH blocked for READ tokens; owner only",
    ),
    # ── stacks.py: Keep cover only (docs/design/keep-cover-only.md) ─────────
    ("POST", "/api/v1/stacks/keep-cover-only/preview"): RoutePolicy(
        _OWNER,
        justification=(
            "Dry run over stacks named only by stack or picture id, which can "
            "reach any stack in the vault. It returns per-stack membership, the "
            "names of the locked picture sets freezing a stack and of the "
            "characters a collapse would strand, plus a byte total, none of "
            "which can be narrowed to a share token's scope without either "
            "leaking that out-of-scope members exist or reporting counts "
            "measured over a subset, which would be wrong numbers rather than "
            "narrower ones (the same reasoning as GET /dedup/mixed-stacks). "
            "POST is also blocked for READ tokens"
        ),
    ),
    ("POST", "/api/v1/stacks/keep-cover-only"): RoutePolicy(
        _OWNER,
        justification=(
            "Soft-deletes stack members to the Scrapheap and writes the "
            "metadata union (tags, score, pending character) onto their covers, "
            "across pictures named only by a stack or picture id. Stacks are "
            "set-membership-atomic, so this also changes what collections "
            "effectively contain. Same reasoning as POST /dedup/verdicts/stack "
            "and the mixed-stack mutations; POST is also blocked for READ tokens"
        ),
    ),
    # ── dedup.py (near-duplicate sweep, dry run) ────────────────────────────
    ("GET", "/api/v1/dedup/sweep/policy"): RoutePolicy(
        _OWNER,
        justification=(
            "Sweep policy defaults/bounds for the vault-wide sweep; an "
            "owner-only operator surface returning no per-object data"
        ),
    ),
    ("POST", "/api/v1/dedup/sweep/dry-run"): RoutePolicy(
        _OWNER,
        justification=(
            "Vault-wide near-duplicate plan: counts and picture ids across the "
            "whole library, which cannot be narrowed to a share token's scope "
            "without leaking counts about out-of-scope pictures (same reasoning "
            "as tag_health). POST is also blocked for READ tokens"
        ),
    ),
    # ── dedup.py (v1.9 tiered duplicate queue) ──────────────────────────────
    # Every route on this surface is OWNER_ONLY for one of two reasons, both of
    # which are the tag-health reasoning: a vault-wide aggregate cannot be
    # narrowed to a share token's scope without leaking the existence and count
    # of out-of-scope pictures, and a verdict mutates stacks across arbitrary
    # pictures that a scoped token has no business touching.
    ("GET", "/api/v1/dedup/policy"): RoutePolicy(
        _OWNER,
        justification=(
            "Tier defaults/bounds for the duplicate queue; an owner-only "
            "operator surface returning no per-object data"
        ),
    ),
    ("GET", "/api/v1/dedup/groups"): RoutePolicy(
        _OWNER,
        justification=(
            "Returns duplicate groups with picture ids, dimensions and (for "
            "reference-folder pictures) file paths from anywhere in the vault. "
            "A group is defined by content identity, not by collection "
            "membership, so it routinely spans a share token's scope boundary "
            "and cannot be narrowed without leaking that out-of-scope copies "
            "exist"
        ),
    ),
    ("GET", "/api/v1/dedup/stacks/{stack_id}/members"): RoutePolicy(
        _OWNER,
        justification=(
            "The Duplicates queue's deck expansion: returns every live member "
            "of one existing stack with the same per-picture fields the queue "
            "row carries. It is the lazy half of GET /dedup/groups and is "
            "owner-only for the same reason: a stack folded into a duplicate "
            "group is defined by content identity, not by collection "
            "membership, so its members routinely straddle a share token's "
            "scope boundary and narrowing the list would leak that out-of-scope "
            "siblings exist. Deliberately NOT scoped like GET /stacks/"
            "{stack_id}/pictures, which self-filters for a scoped token: this "
            "surface must report the stack's TRUE depth (that is the whole "
            "point of the deck), and a filtered depth would be a wrong number "
            "rather than a narrower one"
        ),
    ),
    ("POST", "/api/v1/dedup/counts"): RoutePolicy(
        _OWNER,
        justification=(
            "Vault-wide and per-scope duplicate counts. Read-only but POST "
            "because the scope list does not fit a URL; POST is also blocked "
            "for READ tokens. Counts describe pictures outside any token's "
            "scope (same reasoning as tag_health)"
        ),
    ),
    ("POST", "/api/v1/dedup/scan"): RoutePolicy(
        _OWNER,
        justification=(
            "Queues a background scan over the whole vault or a chosen scope; "
            "an owner-only maintenance trigger. POST is also blocked for READ "
            "tokens"
        ),
    ),
    ("POST", "/api/v1/dedup/verdicts/stack"): RoutePolicy(
        _OWNER,
        justification=(
            "Mutates stack membership, tags, project/set membership and scores "
            "across pictures identified only by a content signature, which can "
            "name any picture in the vault. POST is also blocked for READ tokens"
        ),
    ),
    ("POST", "/api/v1/dedup/verdicts/keep-separate"): RoutePolicy(
        _OWNER,
        justification=(
            "Writes a permanent verdict about an arbitrary set of vault "
            "pictures. POST is also blocked for READ tokens"
        ),
    ),
    ("POST", "/api/v1/dedup/verdicts/batch"): RoutePolicy(
        _OWNER,
        justification=(
            "Atomically applies several stack or keep-separate verdicts over "
            "arbitrary vault pictures; same owner-only boundary as the single "
            "verdict routes. POST is also blocked for READ tokens"
        ),
    ),
    ("POST", "/api/v1/dedup/verdicts/reopen"): RoutePolicy(
        _OWNER,
        justification=(
            "Reverses a stored verdict about an arbitrary set of vault "
            "pictures. POST is also blocked for READ tokens"
        ),
    ),
    ("POST", "/api/v1/dedup/auto-stack"): RoutePolicy(
        _OWNER,
        justification=(
            "Bulk stacking across the whole vault under one undo batch; the "
            "most far-reaching mutation on this surface. POST is also blocked "
            "for READ tokens"
        ),
    ),
    # ── dedup.py (v1.9 Mixed stacks, design D5/B5) ──────────────────────────
    # The same two reasons as the rest of this surface. The list is a
    # vault-wide aggregate over every live stack, and the three actions mutate
    # stack membership on pictures named only by a stack id.
    ("GET", "/api/v1/dedup/mixed-stacks"): RoutePolicy(
        _OWNER,
        justification=(
            "Enumerates every live stack in the vault that is not one cluster, "
            "with its member picture ids. Cohesion is a fact about the whole "
            "stack, so the list cannot be narrowed to a share token's scope "
            "without either leaking that out-of-scope members exist or "
            "reporting a component count measured over a subset, a wrong "
            "number rather than a narrower one, the same reasoning that makes "
            "GET /dedup/stacks/{stack_id}/members owner-only"
        ),
    ),
    ("POST", "/api/v1/dedup/mixed-stacks/{stack_id}/split"): RoutePolicy(
        _OWNER,
        justification=(
            "Removes pictures from a stack anywhere in the vault, identified "
            "only by a stack id; stacks are set-membership-atomic, so this "
            "changes what collections effectively contain. POST is also "
            "blocked for READ tokens"
        ),
    ),
    ("POST", "/api/v1/dedup/mixed-stacks/{stack_id}/unstack"): RoutePolicy(
        _OWNER,
        justification=(
            "Dissolves a stack anywhere in the vault, freeing every member. "
            "Same reasoning as the split, at the whole-stack scale. POST is "
            "also blocked for READ tokens"
        ),
    ),
    ("POST", "/api/v1/dedup/mixed-stacks/{stack_id}/keep"): RoutePolicy(
        _OWNER,
        justification=(
            "Writes a durable dismissal against a stack anywhere in the vault. "
            "Changes no picture, but it is owner state on an owner-only "
            "surface and a scoped token has no listing to suppress. POST is "
            "also blocked for READ tokens"
        ),
    ),
    ("DELETE", "/api/v1/dedup/mixed-stacks/{stack_id}/keep"): RoutePolicy(
        _OWNER,
        justification=(
            "Clears the dismissal above; owner-only for the same reason. "
            "DELETE is also blocked for READ tokens"
        ),
    ),
    # ── characters.py ───────────────────────────────────────────────────────
    ("GET", "/api/v1/characters"): _LIST_AWARE,
    ("GET", "/api/v1/characters/{id}"): RoutePolicy(_CHAR, id_param="id"),
    ("GET", "/api/v1/characters/{id}/summary"): RoutePolicy(_CHAR, id_param="id"),
    ("GET", "/api/v1/characters/{id}/reference_pictures"): RoutePolicy(
        _CHAR, id_param="id"
    ),
    ("GET", "/api/v1/characters/{id}/faces"): RoutePolicy(_CHAR, id_param="id"),
    ("GET", "/api/v1/characters/{id}/{field}"): RoutePolicy(_CHAR, id_param="id"),
    ("GET", "/api/v1/projects/{project_name}/characters/{character_name}"): RoutePolicy(
        _CHAR,
        id_param="character_name",
        resolved_inline=True,
        justification=(
            "§N3 name-derived id: (project_name, character_name) -> character id. "
            "The gate cannot resolve name->id without duplicating the handler's "
            "lookup (divergence risk, D2); the inline _require_scope_allows_character "
            "check remains the live enforcement until a shared name->id resolver "
            "exists - do not remove it in Step 5 before then. The {project_name} "
            "half is enforced inline too, by enforce_project_path_scope, which the "
            "query-param chokepoint cannot see (#708 condition 2, §16.6)."
        ),
    ),
    (
        "POST",
        "/api/v1/characters/membership",
    ): _LIST_AWARE,  # READ_SAFE; scope-filters ids
    (
        "POST",
        "/api/v1/characters/likeness-search",
    ): _LIST_AWARE,  # READ_SAFE; fetch_scope_allowed_character_ids
    ("POST", "/api/v1/characters"): RoutePolicy(
        _OWNER,
        justification="Create character; POST blocked for READ tokens; owner only",
    ),
    ("PATCH", "/api/v1/characters/{id}"): RoutePolicy(
        _OWNER,
        justification="Update character; PATCH blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/characters/{id}"): RoutePolicy(
        _OWNER,
        justification="Delete character; DELETE blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/characters/{character_id}/faces"): RoutePolicy(
        _OWNER, justification="Assign face; POST blocked for READ tokens; owner only"
    ),
    ("DELETE", "/api/v1/characters/{character_id}/faces"): RoutePolicy(
        _OWNER, justification="Remove faces; DELETE blocked for READ tokens; owner only"
    ),
    # ── character_face_clusters.py ──────────────────────────────────────────
    ("GET", "/api/v1/face-clusters"): RoutePolicy(
        _OWNER,
        justification=(
            "A person's faces grouped by identity, across every picture of "
            "theirs in the vault and with the owner's ratings; owner only. "
            "Untemplated so it is on READ_BLOCKED_GET_PATHS too"
        ),
    ),
    ("PUT", "/api/v1/characters/{id}/reference-cluster"): RoutePolicy(
        _OWNER,
        justification=(
            "Sets which pictures define a person; PUT blocked for READ tokens; "
            "owner only"
        ),
    ),
    ("PUT", "/api/v1/characters/{id}/reference-set"): RoutePolicy(
        _OWNER,
        justification=(
            "Sets which picture set defines a person; PUT blocked for READ "
            "tokens; owner only"
        ),
    ),
    # ── character_sheets.py ─────────────────────────────────────────────────
    ("POST", "/api/v1/character-sheets/prompt"): RoutePolicy(
        _OWNER,
        justification="Build a sheet prompt; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/characters/{character_id}/sheets/rank"): RoutePolicy(
        _OWNER,
        justification="Rank drawn sheets; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/characters/{character_id}/sheets/use"): RoutePolicy(
        _OWNER,
        justification="Cut sheets into pictures; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/item-sheets/rank"): RoutePolicy(
        _OWNER,
        justification="Rank drawn outfit, location or prop sheets; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/item-sheets/use"): RoutePolicy(
        _OWNER,
        justification="Cut outfit, location or prop sheets into pictures; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/item-sheets/shots/prompt"): RoutePolicy(
        _OWNER,
        justification="Write a location's shots prompt; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/item-sheets/shots"): RoutePolicy(
        _OWNER,
        justification="Take a location's new views out of its shots video; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/item-sheets/prompt/embellish"): RoutePolicy(
        _OWNER,
        justification="Run a workflow's LLM text encoder on the owner's ComfyUI to rewrite a prompt; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/item-sheets/prompt/embellish/{ask_id}/stop"): RoutePolicy(
        _OWNER,
        justification="Stop a prompt rewrite on the owner's ComfyUI; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/item-sheets/shots/things"): RoutePolicy(
        _OWNER,
        justification="Name the things in a location's picture; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/item-sheets/shots/check"): RoutePolicy(
        _OWNER,
        justification="Check a location's restored views; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/item-sheets/turns"): RoutePolicy(
        _OWNER,
        justification="Turn a location's picture left or right and import it; POST blocked for READ tokens; owner only",
    ),
    # ── studio.py ───────────────────────────────────────────────────────────
    ("GET", "/api/v1/studio/overview"): RoutePolicy(
        _OWNER,
        justification="The Studio's scenes, cast, outfits, locations and props; owner only. Under READ_BLOCKED_GET_PREFIXES too",
    ),
    ("POST", "/api/v1/studio/scenes"): RoutePolicy(
        _OWNER,
        justification="Make a scene; POST blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/studio/scenes/{scene_id}"): RoutePolicy(
        _OWNER,
        justification="A scene, its takes and its shoots; owner only. Under READ_BLOCKED_GET_PREFIXES too",
    ),
    ("PATCH", "/api/v1/studio/scenes/{scene_id}"): RoutePolicy(
        _OWNER,
        justification="Change a scene; PATCH blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/studio/scenes/{scene_id}"): RoutePolicy(
        _OWNER,
        justification="Delete a scene; DELETE blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/studio/scenes/{scene_id}/shot"): RoutePolicy(
        _OWNER,
        justification="Write a scene's shot prompt; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/studio/scenes/{scene_id}/runs"): RoutePolicy(
        _OWNER,
        justification="Follow a scene's shoots; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/studio/scenes/{scene_id}/takes"): RoutePolicy(
        _OWNER,
        justification="File finished pictures as a scene's takes; POST blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/studio/scenes/{scene_id}/takes/{picture_id}"): RoutePolicy(
        _OWNER,
        justification="Take a picture out of a scene's takes; DELETE blocked for READ tokens; owner only",
    ),
    ("PUT", "/api/v1/studio/items/{set_id}"): RoutePolicy(
        _OWNER,
        justification="Use a set as an outfit, location or prop; PUT blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/studio/items/{set_id}"): RoutePolicy(
        _OWNER,
        justification="Stop using a set in the Studio; DELETE blocked for READ tokens; owner only",
    ),
    ("PUT", "/api/v1/studio/favourites"): RoutePolicy(
        _OWNER,
        justification="Star a Studio item; PUT blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/studio/figures"): RoutePolicy(
        _OWNER,
        justification="Whether the 3D-figure route's packages are installed; owner only. Under READ_BLOCKED_GET_PREFIXES too",
    ),
    ("POST", "/api/v1/studio/figures/install"): RoutePolicy(
        _LOOPBACK,
        justification="Runs pip on this host to install third-party code (the 3D-figure route's packages, hash-pinned wheels) onto the server's own import path: the host-shell class of POST /comfyui/pack/install, loopback only (§16.3)",
    ),
    ("POST", "/api/v1/studio/scenes/{scene_id}/figure-shoot"): RoutePolicy(
        _OWNER,
        justification="Shoot a scene with the 3D-figure route on the owner's ComfyUI; POST blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/studio/figure-shoots/{job_id}"): RoutePolicy(
        _OWNER,
        justification="How a 3D-figure shoot is going; owner only. Under READ_BLOCKED_GET_PREFIXES too",
    ),
    # ── picture_sets.py ─────────────────────────────────────────────────────
    ("GET", "/api/v1/picture_sets"): _LIST_AWARE,
    ("GET", "/api/v1/picture_sets/locked-members"): _LIST_AWARE,
    ("GET", "/api/v1/picture_sets/{id}"): RoutePolicy(_SET, id_param="id"),
    ("GET", "/api/v1/picture_sets/{id}/thumbnail"): RoutePolicy(_SET, id_param="id"),
    ("GET", "/api/v1/picture_sets/{id}/members"): RoutePolicy(_SET, id_param="id"),
    (
        "GET",
        "/api/v1/projects/{project_name}/picture_sets/{picture_set_name}",
    ): RoutePolicy(
        _SET,
        id_param="picture_set_name",
        resolved_inline=True,
        justification=(
            "§N3 name-derived id: (project_name, picture_set_name) -> set id. The "
            "gate cannot resolve name->id without duplicating the handler's lookup "
            "(divergence risk, D2); the inline _require_scope_allows_picture_set "
            "check remains the live enforcement until a shared name->id resolver "
            "exists - do not remove it in Step 5 before then. The {project_name} "
            "half is enforced inline too, by enforce_project_path_scope, which the "
            "query-param chokepoint cannot see (#708 condition 2, §16.6)."
        ),
    ),
    (
        "POST",
        "/api/v1/picture_sets/membership",
    ): _LIST_AWARE,  # READ_SAFE; scope-filters ids
    ("POST", "/api/v1/picture_sets"): RoutePolicy(
        _OWNER, justification="Create set; POST blocked for READ tokens; owner only"
    ),
    ("PATCH", "/api/v1/picture_sets/{id}"): RoutePolicy(
        _OWNER, justification="Update set; PATCH blocked for READ tokens; owner only"
    ),
    ("DELETE", "/api/v1/picture_sets/{id}"): RoutePolicy(
        _OWNER, justification="Delete set; DELETE blocked for READ tokens; owner only"
    ),
    ("POST", "/api/v1/picture_sets/{id}/members/{picture_id}"): RoutePolicy(
        _OWNER, justification="Add set member; POST blocked for READ tokens; owner only"
    ),
    ("DELETE", "/api/v1/picture_sets/{id}/members/{picture_id}"): RoutePolicy(
        _OWNER,
        justification="Remove set member; DELETE blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/picture_sets/{id}/members"): RoutePolicy(
        _OWNER,
        justification="Bulk add set members; POST blocked for READ tokens; owner only",
    ),
    ("PUT", "/api/v1/picture_sets/{id}/members"): RoutePolicy(
        _OWNER,
        justification="Bulk replace set members; PUT blocked for READ tokens; owner only",
    ),
    # ── projects.py ─────────────────────────────────────────────────────────
    ("GET", "/api/v1/projects"): _LIST_AWARE,
    ("GET", "/api/v1/projects/{id_or_name}"): RoutePolicy(
        _PROJ,
        id_param="id_or_name",
        resolved_inline=True,
        justification=(
            "§N3 id-or-name: {id_or_name} may be a numeric id OR a project name. "
            "The gate cannot resolve it without duplicating the handler's "
            "int-or-name lookup (divergence risk, D2); the inline check remains the "
            "live enforcement until a shared resolver exists - do not remove it in "
            "Step 5 before then. It is enforce_project_path_scope, NOT "
            "_require_scope_allows_project: the refusal must be identical whether "
            "the project exists or not, or the route is an existence oracle "
            "(#708 condition 2, §16.6)."
        ),
    ),
    ("GET", "/api/v1/projects/{id_or_name}/picture_sets"): RoutePolicy(
        _PROJ,
        id_param="id_or_name",
        resolved_inline=True,
        justification=(
            "§N3 id-or-name: {id_or_name} may be a numeric id OR a project name. "
            "The gate cannot resolve it without duplicating the handler's "
            "int-or-name lookup (divergence risk, D2); the inline check remains the "
            "live enforcement until a shared resolver exists - do not remove it in "
            "Step 5 before then. It is enforce_project_path_scope, NOT "
            "_require_scope_allows_project: the refusal must be identical whether "
            "the project exists or not, or the route is an existence oracle "
            "(#708 condition 2, §16.6)."
        ),
    ),
    ("GET", "/api/v1/projects/{project_id}/summary"): RoutePolicy(
        _PROJ, id_param="project_id"
    ),
    ("GET", "/api/v1/projects/{project_id}/export"): RoutePolicy(
        _PROJ, id_param="project_id"
    ),
    ("GET", "/api/v1/projects/{project_id}/attachments"): RoutePolicy(
        _PROJ, id_param="project_id"
    ),
    ("GET", "/api/v1/projects/{project_id}/attachments/{attachment_id}"): RoutePolicy(
        _PROJ, id_param="project_id"
    ),
    (
        "POST",
        "/api/v1/projects/membership",
    ): _LIST_AWARE,  # READ_SAFE; scope-filters ids
    ("POST", "/api/v1/projects"): RoutePolicy(
        _OWNER, justification="Create project; POST blocked for READ tokens; owner only"
    ),
    ("PUT", "/api/v1/projects/{project_id}"): RoutePolicy(
        _OWNER, justification="Update project; PUT blocked for READ tokens; owner only"
    ),
    ("DELETE", "/api/v1/projects/{project_id}"): RoutePolicy(
        _OWNER,
        justification="Delete project; DELETE blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/projects/{project_id}/attachments"): RoutePolicy(
        _OWNER,
        justification="Upload attachment; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/projects/{project_id}/attachments/url"): RoutePolicy(
        _OWNER,
        justification="Add URL attachment; POST blocked for READ tokens; owner only",
    ),
    (
        "DELETE",
        "/api/v1/projects/{project_id}/attachments/{attachment_id}",
    ): RoutePolicy(
        _OWNER,
        justification="Delete attachment; DELETE blocked for READ tokens; owner only",
    ),
    # ── guest_scores.py (share-token guest scoring; READ_SAFE) ──────────────
    ("GET", "/api/v1/pictures/guest-scores"): _LIST_AWARE,
    (
        "DELETE",
        "/api/v1/pictures/guest-scores/session",
    ): _LIST_AWARE,  # READ_SAFE; scope + guest session
    (
        "POST",
        "/api/v1/pictures/guest-scores",
    ): _LIST_AWARE,  # READ_SAFE; scope-filters ids
    # ── comfyui.py ──────────────────────────────────────────────────────────
    # Every stored workflow file by name, whatever the Workflows view hides, so
    # it sits on that view's tier rather than open to share tokens.
    ("GET", "/api/v1/comfyui/workflows"): RoutePolicy(
        _OWNER,
        justification="Names every stored workflow file, hidden workflows included; owner only like GET /workflows",
    ),
    ("DELETE", "/api/v1/comfyui/workflows/{workflow_name}"): RoutePolicy(
        _OWNER,
        justification="Delete workflow; DELETE blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/comfyui/workflows/{workflow_name}/card"): RoutePolicy(
        _OWNER,
        justification="File a stored workflow on its Workflows card and return the key; writes the hub like the import beside it; owner only",
    ),
    ("GET", "/api/v1/comfyui/pixlstash-node"): RoutePolicy(
        _OWNER,
        justification="Whether the owner's ComfyUI has the ComfyUI-PixlStash node; reaches the owner's ComfyUI; owner only",
    ),
    ("GET", "/api/v1/comfyui/link"): RoutePolicy(
        _OWNER,
        justification="Whether the owner's ComfyUI is linked and through which URL; owner only",
    ),
    ("POST", "/api/v1/comfyui/link"): RoutePolicy(
        _LOCAL,
        justification="Mints a ComfyUI-scope token and has this server push it to whatever answers at the saved ComfyUI address on its own network: the server's network position is the authority, so a local owner only (§16.3, #1810)",
    ),
    ("DELETE", "/api/v1/comfyui/link"): RoutePolicy(
        _LOCAL,
        justification="Revokes the ComfyUI link token and has this server write into the saved ComfyUI's settings on its own network; a local owner only, like the link it undoes (§16.3, #1810)",
    ),
    ("POST", "/api/v1/comfyui/pack/install"): RoutePolicy(
        _LOOPBACK,
        justification="Writes code (the ComfyUI-PixlStash nodes) into a ComfyUI custom_nodes folder on this machine, trashes an older copy and restarts ComfyUI: the host-shell class, loopback only (§16.3)",
    ),
    ("POST", "/api/v1/comfyui/node-packs/{pack_id}/install"): RoutePolicy(
        _LOOPBACK,
        justification="Has ComfyUI-Manager install third-party code (a pack from node_packs.KNOWN_PACKS, at its pinned version) into the saved ComfyUI and restarts it: the host-shell class, loopback only (§16.3, #2054)",
    ),
    ("GET", "/api/v1/comfyui/node-packs/{pack_id}"): RoutePolicy(
        _OWNER,
        justification="Whether the saved ComfyUI lists a known pack's node classes; no per-object data; owner only",
    ),
    ("POST", "/api/v1/comfyui/probe"): RoutePolicy(
        _OWNER,
        justification="Makes this server fetch an address the owner names; the same reach comfyui_url already has; owner only",
    ),
    ("GET", "/api/v1/comfyui/connections"): RoutePolicy(
        _OWNER,
        justification="Names every ComfyUI address the owner saved and what its card is; owner config like GET /users/me/config; owner only",
    ),
    ("POST", "/api/v1/comfyui/connections"): RoutePolicy(
        _OWNER,
        justification="Saves an address the owner names for this server to fetch once chosen; the same reach comfyui_url already has; owner only",
    ),
    ("POST", "/api/v1/comfyui/connections/cloud"): RoutePolicy(
        _LOCAL,
        justification="Stores the owner's Comfy Cloud API key on this machine, where every later run spends that account's credits; no route reads it back; a local owner only, like POST /comfyui/link (§16.3)",
    ),
    ("GET", "/api/v1/comfyui/connections/cloud/credits"): RoutePolicy(
        _OWNER,
        justification="Asks the owner's connected Comfy Cloud account for its balance and answers one number, never the key; names no address; owner only",
    ),
    ("POST", "/api/v1/comfyui/connections/cloud/loras"): RoutePolicy(
        _OWNER,
        justification="Reads one LoRA file off the owner's shelf and sends it to the Comfy Cloud account the owner connected; the body is a digest looked up on the shelf, never a path or an address; writes nothing on this host; owner only, as a run that uploads its pictures there is",
    ),
    ("POST", "/api/v1/comfyui/connections/cloud/loras/{upload_id}/cancel"): RoutePolicy(
        _OWNER,
        justification="Stops an upload to the owner's own Comfy Cloud account; returns only whether one was running; owner only",
    ),
    ("PATCH", "/api/v1/comfyui/connections/{connection_id}"): RoutePolicy(
        _LOCAL,
        justification="Renames a ComfyUI connection or moves it, and moving a linked one revokes its key and has this server write into that ComfyUI's settings on its own network; a local owner only, like DELETE /comfyui/link (§16.3, #2194)",
    ),
    ("DELETE", "/api/v1/comfyui/connections/{connection_id}"): RoutePolicy(
        _LOCAL,
        justification="Removes a ComfyUI connection, revoking its link key and having this server write into that ComfyUI's settings on its own network; a local owner only, like DELETE /comfyui/link (§16.3, #2194)",
    ),
    ("POST", "/api/v1/comfyui/connections/{connection_id}/link"): RoutePolicy(
        _LOCAL,
        justification="Mints a ComfyUI-scope token and has this server push it to whatever answers at that connection's address on its own network: the server's network position is the authority, so a local owner only, like POST /comfyui/link (§16.3, #2194)",
    ),
    ("DELETE", "/api/v1/comfyui/connections/{connection_id}/link"): RoutePolicy(
        _LOCAL,
        justification="Revokes a connection's ComfyUI link token and has this server write into that ComfyUI's settings on its own network; a local owner only, like DELETE /comfyui/link (§16.3, #2194)",
    ),
    ("POST", "/api/v1/comfyui/abort"): RoutePolicy(
        _OWNER,
        justification="Abort generation; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/comfyui/workflows/import"): RoutePolicy(
        _OWNER,
        justification="Import workflow; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/comfyui/workflows/convert"): RoutePolicy(
        _OWNER,
        justification="Store ComfyUI's API conversion of an editor workflow beside its stored file, storing the file first as an import would; writes stored workflow files like the import beside it; owner only",
    ),
    # The templates the owner's ComfyUI serves (#2000): reads that make this
    # server ask the owner's ComfyUI, and a write that stores workflows.
    ("GET", "/api/v1/comfyui/templates"): RoutePolicy(
        _OWNER,
        justification="Makes this server read the owner's ComfyUI template list and says which model files the shelf holds; owner only like GET /comfyui/pixlstash-node",
    ),
    ("GET", "/api/v1/comfyui/templates/thumbnail"): RoutePolicy(
        _OWNER,
        justification="Passes through a picture from the owner's ComfyUI for a template the list holds, never a caller-made path; owner only like the list",
    ),
    ("POST", "/api/v1/comfyui/templates/add"): RoutePolicy(
        _OWNER,
        justification="Stores templates read from the owner's ComfyUI as manual workflows, the authority POST /comfyui/workflows/import already has; owner only",
    ),
    ("GET", "/api/v1/comfyui/pictures/{picture_id}/workflow"): RoutePolicy(
        _PIC, id_param="picture_id"
    ),
    ("GET", "/api/v1/comfyui/pictures/{picture_id}/recipe"): RoutePolicy(
        _PIC, id_param="picture_id"
    ),
    # ── snapshots.py (all require_unscoped_owner) ───────────────────────────
    ("GET", "/api/v1/snapshots"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("GET", "/api/v1/snapshots/status"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("POST", "/api/v1/snapshots"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("PATCH", "/api/v1/snapshots/{snapshot_id}"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("DELETE", "/api/v1/snapshots/{snapshot_id}"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("GET", "/api/v1/snapshots/{snapshot_id}/restore/preview"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    (
        "GET",
        "/api/v1/snapshots/{snapshot_id}/restore/{resource_type}/{resource_id}/preview",
    ): RoutePolicy(_OWNER, justification="require_unscoped_owner"),
    ("POST", "/api/v1/snapshots/{snapshot_id}/restore/preview/batch"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("POST", "/api/v1/snapshots/{snapshot_id}/restore"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("POST", "/api/v1/snapshots/{snapshot_id}/restore/batch"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    ("POST", "/api/v1/snapshots/{snapshot_id}/hash-compare"): RoutePolicy(
        _OWNER, justification="require_unscoped_owner"
    ),
    (
        "POST",
        "/api/v1/snapshots/{snapshot_id}/restore/{resource_type}/{resource_id}",
    ): RoutePolicy(_OWNER, justification="require_unscoped_owner"),
    # ── reviews.py (bespoke "reject resource-scoped" gate; owner surface) ────
    # NEEDS REVIEW: the inline _token_scope_ids gate also admits an unscoped-READ
    # token (owner-equivalent read-all); OWNER_ONLY would newly deny that at the
    # Step-3 flip. Confirm no unscoped-READ token is minted/relied on before Step 3.
    ("POST", "/api/v1/reviews"): RoutePolicy(
        _OWNER,
        justification="Owner-only review surface (inline rejects scoped tokens); write",
    ),
    ("GET", "/api/v1/reviews"): RoutePolicy(
        _OWNER, justification="Owner-only review queue (inline rejects scoped tokens)"
    ),
    ("DELETE", "/api/v1/reviews"): RoutePolicy(
        _OWNER, justification="Owner-only review surface; write"
    ),
    ("GET", "/api/v1/reviews/preview"): RoutePolicy(
        _OWNER, justification="Owner-only review preview (inline rejects scoped tokens)"
    ),
    ("GET", "/api/v1/reviews/{review_id}"): RoutePolicy(
        _OWNER, justification="Owner-only review read (inline rejects scoped tokens)"
    ),
    ("DELETE", "/api/v1/reviews/{review_id}"): RoutePolicy(
        _OWNER, justification="Owner-only review surface; write"
    ),
    ("POST", "/api/v1/reviews/{review_id}/refresh"): RoutePolicy(
        _OWNER, justification="Owner-only review surface; write"
    ),
    ("POST", "/api/v1/reviews/{review_id}/archive"): RoutePolicy(
        _OWNER, justification="Owner-only review surface; write"
    ),
    ("POST", "/api/v1/reviews/{review_id}/abort"): RoutePolicy(
        _OWNER, justification="Owner-only review surface; write"
    ),
    ("GET", "/api/v1/reviews/{review_id}/suggestions"): RoutePolicy(
        _OWNER, justification="Owner-only review read (inline rejects scoped tokens)"
    ),
    # ── operations.py (the append-only operation log: history + undo/redo) ──
    # Vault-wide change history and the undo/redo stack. OWNER_ONLY across the
    # board: the log enumerates every change to the whole library (a scoped
    # share token must not read it), and undo/redo write metadata back onto
    # arbitrary pictures across the vault, which no scoped grant can bound. The
    # handlers carry NO authz code - the gate is the only enforcement (§16.1).
    ("GET", "/api/v1/operations"): RoutePolicy(
        _OWNER, justification="Vault-wide change history; owner-only read"
    ),
    ("GET", "/api/v1/operations/undo-state"): RoutePolicy(
        _OWNER, justification="Vault-wide undo/redo availability; owner-only read"
    ),
    ("GET", "/api/v1/operations/{operation_id}"): RoutePolicy(
        _OWNER,
        justification=(
            "One operation incl. the recorded before/after metadata of its "
            "targets (arbitrary vault pictures); owner-only read"
        ),
    ),
    ("GET", "/api/v1/operations/{operation_id}/pictures"): RoutePolicy(
        _OWNER,
        justification=(
            "Counts and picture ids of one undo step (arbitrary vault "
            "pictures); owner-only read"
        ),
    ),
    ("POST", "/api/v1/operations/undo"): RoutePolicy(
        _OWNER, justification="Reverts metadata across the vault; owner-only write"
    ),
    ("POST", "/api/v1/operations/redo"): RoutePolicy(
        _OWNER, justification="Re-applies metadata across the vault; owner-only write"
    ),
    ("POST", "/api/v1/operations/{operation_id}/undo"): RoutePolicy(
        _OWNER, justification="Reverts metadata across the vault; owner-only write"
    ),
    ("POST", "/api/v1/operations/batches/{batch_id}/undo"): RoutePolicy(
        _OWNER,
        justification="Reverts a whole bulk action across the vault; owner-only write",
    ),
    # ── insights.py (v1.11 "About your library"; read-only findings) ────────
    ("GET", "/api/v1/insights"): RoutePolicy(
        _OWNER,
        justification=(
            "Vault-wide findings: folder names and picture counts from anywhere "
            "in the library, plus the absolute path of the folder each finding "
            "points at. Same reasoning as tag_health and the dedup queue - the "
            "numbers ARE the aggregate, so narrowing them to a share token's "
            "scope would either leak the existence of out-of-scope pictures or "
            "report a wrong total. Reads only; queues no work and writes no row"
        ),
    ),
    # ── moves.py (v1.11 Phase 5, reconciling moves made outside PixlStash) ───
    # Vault-wide, like operations.py: the queue enumerates moves across the
    # whole library and apply/dismiss write project/set/person membership onto
    # arbitrary pictures, none of it boundable to a single resource-scoped
    # grant.
    ("GET", "/api/v1/moves/pending"): RoutePolicy(
        _OWNER,
        justification="Vault-wide reconciliation queue; owner-only read",
    ),
    ("POST", "/api/v1/moves/apply"): RoutePolicy(
        _OWNER,
        justification="Writes project/set/person membership across the vault; owner-only write",
    ),
    ("POST", "/api/v1/moves/dismiss"): RoutePolicy(
        _OWNER,
        justification="Clears rows from the vault-wide reconciliation queue; owner-only write",
    ),
    # ── tag_health.py (bespoke "reject resource-scoped" gate; owner-only) ────
    # Same unscoped-READ nuance as reviews (see NEEDS REVIEW above).
    ("GET", "/api/v1/tag_health"): RoutePolicy(
        _OWNER,
        justification="Vault-wide aggregates; inline _reject_scoped_tokens; owner/full only",
    ),
    ("POST", "/api/v1/tag_health/rebuild"): RoutePolicy(
        _OWNER,
        justification="Vault-wide rebuild; inline _reject_scoped_tokens; owner/full only",
    ),
    # ── tag_predictions.py: the label ledger in bulk (#2675; owner-only) ────
    ("GET", "/api/v1/tag_predictions/labels"): RoutePolicy(
        _OWNER,
        justification="Library-wide label ledger, paged: every picture id that carries a tag verdict. Lists picture ids across the whole library and a total, so narrowing it to a share token's scope would be a second query, not a filter (same reasoning as tag_health and the reviews reads); owner only",
    ),
    # ── tag_groups.py (library-wide tag name -> group map; owner-only) ──────
    ("GET", "/api/v1/tag_groups"): RoutePolicy(
        _OWNER,
        justification="Library-wide tag vocabulary (tag name -> group), not a picture fact; a share token's scope cannot narrow it meaningfully (same reasoning as tag_health); owner only",
    ),
    ("GET", "/api/v1/tag_groups/tags"): RoutePolicy(
        _OWNER,
        justification="Library-wide tag vocabulary, paged (filed tags and library tags with picture counts); not a picture fact, so a share token's scope cannot narrow it meaningfully (same reasoning as tag_health); owner only",
    ),
    ("POST", "/api/v1/tag_groups"): RoutePolicy(
        _OWNER,
        justification="Library-wide tag vocabulary (tag name -> group), not a picture fact; a share token's scope cannot narrow it meaningfully (same reasoning as tag_health); owner only",
    ),
    ("PUT", "/api/v1/tag_groups/order"): RoutePolicy(
        _OWNER,
        justification="Library-wide tag vocabulary (tag name -> group), not a picture fact; a share token's scope cannot narrow it meaningfully (same reasoning as tag_health); owner only",
    ),
    ("POST", "/api/v1/tag_groups/assign"): RoutePolicy(
        _OWNER,
        justification="Library-wide tag vocabulary (tag name -> group), not a picture fact; a share token's scope cannot narrow it meaningfully (same reasoning as tag_health); owner only",
    ),
    ("POST", "/api/v1/tag_groups/import"): RoutePolicy(
        _OWNER,
        justification="Library-wide tag vocabulary: files a whole tag table into the tag-name -> group map; not a picture fact, so a share token's scope cannot narrow it meaningfully (same reasoning as tag_health); owner only",
    ),
    # ── tag_suggestions.py ──────────────────────────────────────────────────
    ("GET", "/api/v1/tag_suggestions"): _LIST_AWARE,
    (
        "POST",
        "/api/v1/tag_suggestions/bulk-accept",
    ): _LIST_AWARE,  # _resolve_review_picture_ids scope-filters
    ("POST", "/api/v1/tag_suggestions/scan"): RoutePolicy(
        _OWNER,
        justification="Rebuild suggestions for a tag; POST blocked for READ tokens; owner only",
    ),
    # Carry-forward (F2): single-item mutators shipped without enforce_picture_scope;
    # plan mandates PICTURE_SCOPED. Today reachable only by owner (POST blocked for
    # READ tokens). §N4: the path id is a suggestion_id, so the gate uses the
    # ``tag_suggestion`` id_resolver (TagSuggestion.picture_id) to reach the picture
    # before the membership check. Latent end-state - a scoped token cannot reach
    # these POSTs today (not in READ_SAFE_POST_PATHS).
    ("POST", "/api/v1/tag_suggestions/{suggestion_id}/accept"): RoutePolicy(
        _PIC, id_param="suggestion_id", id_resolver="tag_suggestion"
    ),
    ("POST", "/api/v1/tag_suggestions/{suggestion_id}/reopen"): RoutePolicy(
        _PIC, id_param="suggestion_id", id_resolver="tag_suggestion"
    ),
    ("POST", "/api/v1/tag_suggestions/{suggestion_id}/fix-twin"): RoutePolicy(
        _PIC, id_param="suggestion_id", id_resolver="tag_suggestion"
    ),
    ("POST", "/api/v1/tag_suggestions/{suggestion_id}/swap"): RoutePolicy(
        _PIC, id_param="suggestion_id", id_resolver="tag_suggestion"
    ),
    ("POST", "/api/v1/tag_suggestions/{suggestion_id}/skip"): RoutePolicy(
        _PIC, id_param="suggestion_id", id_resolver="tag_suggestion"
    ),
    ("POST", "/api/v1/tag_suggestions/{suggestion_id}/dismiss"): RoutePolicy(
        _PIC, id_param="suggestion_id", id_resolver="tag_suggestion"
    ),
    # Highest-risk carry-forward: bulk-reopen takes a body id list and has no
    # handler-level scope filter at all. §N4: body_ids names the list of
    # SUGGESTION ids; the gate resolves each to its picture (tag_suggestion
    # resolver) and membership-checks every one - not just the first.
    ("POST", "/api/v1/tag_suggestions/bulk-reopen"): RoutePolicy(
        _PIC, body_ids="ids", id_resolver="tag_suggestion"
    ),
    # ── tagger_runs.py ──────────────────────────────────────────────────────
    # NEEDS REVIEW: the plan carry-forward lists "tagger_runs -> PICTURE_SCOPED",
    # but these endpoints carry NO picture id (global model-eval stats). Declared
    # by actual behaviour: ingest is an owner write; list is reachable by READ
    # tokens today (GET, not READ_BLOCKED) and exposes model-eval stats.
    ("POST", "/api/v1/tagger-runs"): RoutePolicy(
        _OWNER,
        justification="Ingest tagger eval run; POST blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/tagger-runs"): RoutePolicy(_ANY),
    # ── taggers.py ──────────────────────────────────────────────────────────
    # Retargeted ANY_TOKEN -> OWNER_ONLY on 2026-08-15 (#326). Two reasons, and
    # the first is the owner's own data: `settings` is this user's saved
    # tagger_settings run through fill_defaults, so a plugin declaring a
    # "string" parameter - which the plugin guide blesses - puts whatever the
    # owner typed into it (a model path, a prompt) in front of every share-link
    # holder. The second is that every other field is verbatim third-party text
    # from a plugin's own class body. Nothing is lost: tagging and captioning
    # are POSTs, which a READ token cannot make, so the list only ever rendered
    # controls a non-owner could not use.
    ("GET", "/api/v1/taggers"): RoutePolicy(
        _OWNER,
        justification="Plugin list + the caller's own tagger_settings; owner only - a scoped or READ token cannot run a tagger anyway",
    ),
    # The plugin folders and the load failures both came off GET /taggers so
    # this tier could hold them: the folders are host paths under the owner's
    # home directory, a load-failure message is exception text from third-party
    # code that can carry any path it was reaching for, and that route is
    # ANY_TOKEN, so every share-link holder was reading both. Local, not merely
    # owner, because a host path is the §16.3 disclosure class - and nothing is
    # lost remotely, since acting on either means editing a file in that folder.
    ("GET", "/api/v1/taggers/plugin-diagnostics"): RoutePolicy(
        _LOCAL,
        justification="§16.3 host-path disclosure: names the scanned tagger-plugin folders on the server's disk and returns plugin import errors carrying host paths; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/taggers/face-crop-retag"): RoutePolicy(
        _OWNER,
        justification="Library-wide face-crop retag (or its dry-run count); POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/taggers/{name}/download"): RoutePolicy(
        _OWNER,
        justification="Download tagger plugin; POST blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/taggers/{name}/artifacts/{artifact_id}"): RoutePolicy(
        _OWNER,
        justification="Delete tagger artifact; DELETE blocked for READ tokens; owner only",
    ),
    # ── workflows.py (workflow implementation plan §F1/§F2, the library view) ─
    # OWNER_ONLY throughout, and it is a decision rather than a default. The
    # grid (`GET /workflows`, one entry per workflow since #1623) is
    # `variant_activity` and a `ROW_NUMBER()` window over every non-deleted
    # picture in the vault, so it hands out whole-library counts AND the
    # picture ids of every workflow's cover strip; the detail adds the default
    # recipe the owner's best pictures were made with, read out of stored
    # instance documents. A picture-, set- or project-scoped token holding any
    # of it would learn the size of the whole library, one workflow at a time,
    # which is the whole-library disclosure class §16 exists for. Nothing here is a host path or a host
    # capability, so none of it climbs to the §16.3 tier; nothing here mutates.
    ("GET", "/api/v1/workflows"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/workflows/{workflow_id}"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/workflows/{workflow_id}/pictures"): RoutePolicy(_OWNER),
    # The workflow writes (#1623). OWNER_ONLY throughout and, unlike the reads
    # above it, this tier is not even a judgement about disclosure: every one
    # of them is the owner editing their own library - what a workflow is
    # called, what its default recipe is, which topologies belong together -
    # and none of it is scoped to a picture, a set, a character or a project,
    # so there is no narrower policy that could describe it. The verbs carry
    # their own belt as well: the READ-token middleware refuses PATCH, PUT and
    # POST before the gate reads a declaration.
    #
    # Several answer with the workflow they changed, which is the same
    # whole-library disclosure `GET /workflows/{workflow_id}` is owner only
    # for. Nothing here is a host path or a host capability.
    ("PATCH", "/api/v1/workflows/{workflow_id}"): RoutePolicy(
        _OWNER,
        justification="Name, notes and hidden on one workflow; PATCH blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/thumbnail"): RoutePolicy(
        _OWNER,
        justification="Upload a workflow's custom thumbnail into the hub's icon store; POST blocked for READ tokens; owner only",
    ),
    # The workflow's LoRAs counted over the whole vault.
    ("GET", "/api/v1/workflows/{workflow_id}/lora-summary"): RoutePolicy(
        _OWNER,
        justification="Which LoRAs a workflow's pictures share and which change, counted over the whole library; owner only",
    ),
    ("PUT", "/api/v1/workflows/{workflow_id}/model-fix"): RoutePolicy(
        _OWNER,
        justification="Replace a missing model in a workflow's base graph, which re-keys the cards of its topology; PUT blocked for READ tokens; owner only",
    ),
    ("PUT", "/api/v1/workflows/{workflow_id}/default-lora"): RoutePolicy(
        _OWNER,
        justification="Puts one LoRA in or out of a workflow's default recipe; PUT blocked for READ tokens; owner only",
    ),
    ("PUT", "/api/v1/workflows/{workflow_id}/defaults"): RoutePolicy(
        _OWNER,
        justification="A workflow's default-recipe parameters; PUT blocked for READ tokens; owner only",
    ),
    ("PUT", "/api/v1/workflows/{workflow_id}/pins"): RoutePolicy(
        _OWNER,
        justification="A workflow's pinned parameters; PUT blocked for READ tokens; owner only",
    ),
    # Expose a parameter: the literal inputs of the workflow's graph, resolved
    # out of the whole library like the LoRA chain's, with ComfyUI's options.
    ("GET", "/api/v1/workflows/{workflow_id}/form-inputs"): RoutePolicy(
        _OWNER,
        justification="A workflow's graph inputs and their values, resolved from the whole library; owner only",
    ),
    ("PUT", "/api/v1/workflows/{workflow_id}/inputs"): RoutePolicy(
        _OWNER,
        justification="A workflow's picture-input setup, which names a Fixed picture by content; PUT blocked for READ tokens; owner only",
    ),
    # The file gestures (v1.12 B8). Every one of them resolves the base graph
    # the way the run route does - from the linked file, from the whole
    # library's best picture, or from a stored instance document - so each one
    # discloses a workflow assembled out of the library rather than out of any
    # one object a scoped token could hold. The export is the sharpest of them:
    # it hands back a graph in full, and the scrub that keeps the prompt and
    # the forgotten model names out of it is a privacy measure for the file's
    # READER, never a reason a scoped token could be allowed to ask.
    ("GET", "/api/v1/workflows/{workflow_id}/export"): RoutePolicy(
        _OWNER,
        justification="Export a workflow's graph with its default recipe, resolved from the whole library; owner only",
    ),
    ("GET", "/api/v1/workflows/{workflow_id}/graph"): RoutePolicy(
        _OWNER,
        justification="A workflow's graph unscrubbed, for the owner's own ComfyUI; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/duplicate"): RoutePolicy(
        _OWNER,
        justification="Write a copy of a workflow's graph to disk; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/inpaint-copy"): RoutePolicy(
        _OWNER,
        justification="Store a Crop & Stitch inpaint copy of a workflow's graph; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/face-detailer-copy"): RoutePolicy(
        _OWNER,
        justification="Store a face detailer copy of a workflow's graph; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/sheet-copy"): RoutePolicy(
        _OWNER,
        justification="Store a copy of a workflow's graph that draws at a canvas size of its own; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/outpaint-copy"): RoutePolicy(
        _OWNER,
        justification="Store an outpaint copy of a workflow's graph; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/fixed-copy"): RoutePolicy(
        _OWNER,
        justification="Write a copy of a workflow's graph with this ComfyUI's repairs applied; POST blocked for READ tokens; owner only",
    ),
    # The LoRA chain editor (#1478). The read resolves the base graph out of
    # the whole library like its siblings, names the shelf LoRA each loader
    # loads, and reaches the owner's ComfyUI for object_info; the write is the
    # insertion above generalised to the whole chain: a new workflow, or with
    # `overwrite` this workflow's next version.
    ("GET", "/api/v1/workflows/{workflow_id}/lora-chain"): RoutePolicy(
        _OWNER,
        justification="A workflow's LoRA loaders and the shelf LoRAs they load, resolved from the whole library; owner only",
    ),
    ("PUT", "/api/v1/workflows/{workflow_id}/lora-chain"): RoutePolicy(
        _OWNER,
        justification="Write a workflow's graph with its LoRA chain edited, as a copy or over the workflow itself; PUT blocked for READ tokens; owner only",
    ),
    # Clone with new models: the read names the shelf's checkpoints, VAEs and
    # text encoders and what recipes have run together, which is the whole
    # shelf and the whole hub; the write is a Duplicate with filenames replaced.
    ("GET", "/api/v1/workflows/{workflow_id}/model-swap"): RoutePolicy(
        _OWNER,
        justification="A workflow's model files, the shelf's models and the recipes' co-occurrence, all whole-library; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/set-clone-plans"): RoutePolicy(
        _OWNER,
        justification="What a workflow's clone onto each shelf workflow set would write: its graph and the whole shelf; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/clone-with-models"): RoutePolicy(
        _OWNER,
        justification="Write a copy of a workflow's graph with model files replaced; POST blocked for READ tokens; owner only",
    ),
    # Saving over a workflow (#1849). The changes that wait on a workflow name
    # its loaders and shelf models; a save resolves the base graph out of the
    # whole library as a run does and writes a version of it; the versions are
    # the owner's own history of one workflow; and the people read names every
    # person a LoRA is attached to. None is one object a scoped token holds.
    ("GET", "/api/v1/workflows/{workflow_id}/changes"): RoutePolicy(
        _OWNER,
        justification="A workflow's unsaved changes and which save is open for them, read against the whole shelf; owner only",
    ),
    ("PUT", "/api/v1/workflows/{workflow_id}/changes"): RoutePolicy(
        _OWNER,
        justification="Replace a workflow's unsaved changes; PUT blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/workflows/{workflow_id}/changes"): RoutePolicy(
        _OWNER,
        justification="Discard a workflow's unsaved changes; DELETE blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/save"): RoutePolicy(
        _OWNER,
        justification="Write a workflow's changes over it as its next version; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/save-as-new"): RoutePolicy(
        _OWNER,
        justification="Write a workflow's graph with its changes as a new workflow; POST blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/workflows/{workflow_id}/versions"): RoutePolicy(
        _OWNER,
        justification="The versions kept of a workflow's graph; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/versions/{version}/restore"): RoutePolicy(
        _OWNER,
        justification="Make an earlier version of a workflow's graph its newest; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/versions/{version}/opening"): RoutePolicy(
        _OWNER,
        justification="Hold an earlier version of a workflow's graph, resolved out of the whole library as Open in ComfyUI does, for ComfyUI to open; POST blocked for READ tokens; owner only",
    ),
    ("PUT", "/api/v1/workflows/{workflow_id}/graph"): RoutePolicy(
        _OWNER,
        justification="Store a whole graph over a workflow as its next version, or as a new workflow; PUT blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/cloud-copy"): RoutePolicy(
        _OWNER,
        justification="Save a copy of a workflow to the owner's own Comfy Cloud account; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/{workflow_id}/cloud-copy/bring-back"): RoutePolicy(
        _OWNER,
        justification="Store the owner's Comfy Cloud copy of a workflow as its next version; POST blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/workflows/{workflow_id}/people"): RoutePolicy(
        _OWNER,
        justification="Every person with a LoRA for a workflow's base model, read across the whole library and shelf; owner only",
    ),
    ("DELETE", "/api/v1/workflows/{workflow_id}"): RoutePolicy(
        _OWNER,
        justification="Send a workflow's imported file to the trash; DELETE blocked for READ tokens; owner only",
    ),
    # Its undo: puts back what that delete took, spending the token it answered.
    ("POST", "/api/v1/workflows/{workflow_id}/restore"): RoutePolicy(
        _OWNER,
        justification="Undo of DELETE /workflows/{workflow_id}: takes its file back out of the trash and restores the hub rows the delete dropped, named by the in-memory token that delete answered with; writes the machine-wide workflow store, so owner only",
    ),
    # The run route and its dry run (v1.12 B7). OWNER_ONLY, which is NARROWER
    # than the PICTURE_SCOPED run routes in comfyui.py it will eventually
    # replace, and deliberately so: those replay one named picture's own
    # embedded graph, so a picture-scoped token asking to re-run a picture it
    # holds is asking about its own object. This one runs a WORKFLOW, a
    # whole-library identity - the graph it submits is resolved from the
    # library's best picture or its stored instances whatever the caller was
    # scoped to, with a default recipe read off the whole library, the body
    # names LoRAs by shelf digest, and the answer reports every workflow a
    # selection groups into along with the model filenames it is missing.
    # There is no per-object check that could describe any of that, so it is
    # the owner's route or nobody's. The pre-flight carries exactly the same
    # disclosure as the run and is declared identically rather than one tier
    # down: a dry run that told a scoped token which models the library has
    # would be the whole leak with none of the generation.
    ("POST", "/api/v1/workflows/run"): RoutePolicy(
        _OWNER,
        justification="Run a workflow; resolves a graph from the whole library; owner only",
    ),
    ("POST", "/api/v1/workflows/run/preflight"): RoutePolicy(
        _OWNER,
        justification="Dry run of the above; same disclosure, submits nothing; owner only",
    ),
    ("POST", "/api/v1/workflows/run/opening"): RoutePolicy(
        _OWNER,
        justification="Build the graph a run would submit and hold it for the owner's ComfyUI to open; resolves a graph from the whole library and may upload its pictures to ComfyUI; POST blocked for READ tokens; owner only",
    ),
    # Upscale… (#1868): the pictures named go to the owner's ComfyUI, and the
    # results are stacked on them; owner only, as a run is.
    ("POST", "/api/v1/workflows/upscale"): RoutePolicy(
        _OWNER,
        justification="Upscale pictures in the owner's ComfyUI, uploading them and stacking each result on its picture; POST blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/upscale/preflight"): RoutePolicy(
        _OWNER,
        justification="Dry run of the above: each picture's size and whether its own run upscaled it; submits nothing; owner only",
    ),
    ("GET", "/api/v1/workflows/runs/{prompt_id}"): RoutePolicy(
        _OWNER,
        justification="How a run the owner started ended: ComfyUI's error text and the ids of the pictures it added, whichever part of the library they landed in; owner only",
    ),
    # The Tasks tab's Finished group (#2050): forgetting the owner's own
    # finished runs, and with one of them the changes its workflow kept from
    # it. A run id names no library object a token could be scoped to.
    ("DELETE", "/api/v1/workflows/runs"): RoutePolicy(
        _OWNER,
        justification="Forget the owner's finished runs and the changes their workflows kept from them; DELETE blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/workflows/runs/{run_id}"): RoutePolicy(
        _OWNER,
        justification="Forget one finished run and the changes its workflow kept from it; DELETE blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/workflows/runs/{run_id}/stop"): RoutePolicy(
        _OWNER,
        justification="Stop one run the owner started, and no other; POST blocked for READ tokens; owner only",
    ),
    # ── recipes.py (saved recipes, plan §5.5 / step B6) ─────────────────────
    # OWNER_ONLY throughout, and a decision rather than a default. A saved
    # recipe holds the owner's prompt and names the models they run, and the
    # listing's credit counts kept pictures across a whole stack of workflows,
    # which is the same whole-library disclosure the reads above are owner-only
    # for. The writes are the owner editing their own library; nothing here is a
    # host path or a host capability, so none of it climbs to the §16.3 tier.
    ("GET", "/api/v1/recipes"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/recipes"): RoutePolicy(
        _OWNER,
        justification="Save a recipe; POST blocked for READ tokens; owner only",
    ),
    ("PUT", "/api/v1/recipes/order"): RoutePolicy(
        _OWNER,
        justification="Reorder saved recipes; PUT blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/recipes/used"): RoutePolicy(
        _OWNER,
        justification=(
            "The looks the stack's own pictures carry, prompts in full. A "
            "SUPERSET of the credit figure on GET /recipes, which counts these "
            "same rows: that route says how many pictures a saved recipe "
            "accounts for, this one says what every one was made with, and "
            "whether a saved recipe keeps it. "
            "Owner only for the reason the listing is, and more so"
        ),
    ),
    ("PATCH", "/api/v1/recipes/{recipe_id}"): RoutePolicy(
        _OWNER,
        justification="Edit a saved recipe; PATCH blocked for READ tokens; owner only",
    ),
    ("DELETE", "/api/v1/recipes/{recipe_id}"): RoutePolicy(
        _OWNER,
        justification="Delete a saved recipe; DELETE blocked for READ tokens; owner only",
    ),
    # Export (v1.12 B8) shares the listing's reasoning and adds one of its own:
    # it returns the prompt the owner wrote in full, which is the single thing
    # the workflow export exists to strip.
    ("GET", "/api/v1/recipes/{recipe_id}/export"): RoutePolicy(
        _OWNER,
        justification="Export a saved recipe, prompt included; owner only",
    ),
    # Builds the recipe's graph the way a run does, out of the whole library,
    # and stores it as a new manual workflow: a hub write of the owner's own.
    ("POST", "/api/v1/recipes/{recipe_id}/extract-workflow"): RoutePolicy(
        _OWNER,
        justification=(
            "Store a saved recipe's run graph as a manual workflow; POST "
            "blocked for READ tokens; owner only"
        ),
    ),
    # ── test_hooks.py (mounted ONLY when enable_test_hooks=True) ─────────────
    # Conditionally mounted, but ALWAYS declared: the gate resolves declarations
    # against the routes actually mounted at startup, so an undeclared
    # conditional route aborts boot the moment its flag is on - which is exactly
    # what killed the Playwright e2e backend. The mirror image (a declaration
    # with no mounted route) is a "dead declaration" and also aborts, so this
    # route is additionally listed in CONDITIONALLY_MOUNTED_ROUTES below, which
    # waives ONLY that absence complaint.
    ("POST", "/api/v1/test-hooks/ws-event"): RoutePolicy(
        _LOOPBACK,
        justification=(
            "E2E-only hook that calls vault.notify with a caller-supplied "
            "payload, i.e. it SYNTHESISES arbitrary grid WebSocket events "
            "(CHANGED_PICTURES / PICTURE_IMPORTED / CHANGED_TAGS / ...) that are "
            "broadcast to every connected client. That is a capability to drive "
            "OTHER clients' state, not merely to read or write the caller's own "
            "data, so it is classed with the host-shell red line rather than as "
            "an ordinary owner write. Loopback is free here and permanent: the "
            "router is mounted only when enable_test_hooks=True, which only "
            "frontend/e2e/serve_e2e_backend.py sets, and that backend binds "
            "127.0.0.1 with Playwright's webServer running the test on the same "
            "host - there is no legitimate remote caller, ever, by construction. "
            "LOOPBACK rather than LOCAL_OWNER_ONLY specifically because "
            "allow_remote_host_ops (a filesystem-operations flag) must never be "
            "able to expose a test hook. Net effect: if enable_test_hooks were "
            "ever switched on in a real, network-reachable deployment, the hook "
            "is still unreachable remotely for any correctly-configured "
            "deployment. Do NOT over-read that: it inherits the pre-existing "
            "proxy caveat shared by all loopback routes (docs §16.3.1, CSO "
            "Condition 2) - a reverse proxy that sets no X-Forwarded-For, or "
            "passes an inbound one through, makes a remote caller resolve to "
            "loopback. So safety depends on the flag being off OR the proxy "
            "being configured correctly, not on the tier alone. (Container "
            "port-mapping is not a bypass: Docker bridge / slirp present "
            "172.17.x / 10.0.2.x, which are not loopback.) Strictly stronger "
            "than the handler's existing inline require_unscoped_owner, which "
            "remains as defence in depth."
        ),
    ),
    ("POST", "/api/v1/test-hooks/reference-folders/{folder_id}/rescan"): RoutePolicy(
        _LOOPBACK,
        justification=(
            "E2E-only hook that marks a reference folder due for a rescan, "
            "exactly as the filesystem watcher does when a file in it changes "
            "(Vault._on_reference_folder_fs_changed). Returns no resource data: "
            "only the folder id, or 404 when there is no such folder. Loopback for the same reasons as "
            "/test-hooks/ws-event above: mounted only when enable_test_hooks is "
            "true, which only frontend/e2e/serve_e2e_backend.py sets on a "
            "127.0.0.1 backend, and allow_remote_host_ops must never expose a "
            "test hook. The handler's inline require_unscoped_owner stays as "
            "defence in depth."
        ),
    ),
    ("POST", "/api/v1/test-hooks/file-pictures"): RoutePolicy(
        _LOOPBACK,
        justification=(
            "E2E-only hook that files pictures on a workflow "
            "(Picture.run_workflow_id), as a ComfyUI run's import does, or "
            "unfiles them; the e2e Workflows specs need a deletable workflow "
            "with pictures, and every product writer of the field is "
            "background work the e2e backend leaves off. Returns no resource "
            "data. Loopback for the same reasons as /test-hooks/ws-event "
            "above: mounted only when enable_test_hooks is true, which only "
            "frontend/e2e/serve_e2e_backend.py sets on a 127.0.0.1 backend, and "
            "allow_remote_host_ops must never expose a test hook. The handler's "
            "inline require_unscoped_owner stays as defence in depth."
        ),
    ),
    # ── routes/training.py (ai-toolkit LoRA training; owner-only, see the router docstring)
    ("GET", "/api/v1/training/jobs"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/training/jobs/{job_id}"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/training/jobs/{job_id}/status"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/training/jobs/{job_id}/live"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/training/jobs/{job_id}/snapshot"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/training/jobs/{job_id}/snapshot/export"): RoutePolicy(_OWNER),
    ("PUT", "/api/v1/training/jobs/{job_id}/cover"): RoutePolicy(
        _OWNER,
        justification="Chooses which checkpoint covers one of the owner's own trained runs; renumbers stack_position in the hub and moves the set's or character's LoRA attachment in the vault, touching no file on disk; PUT blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/training/jobs/{job_id}/train-longer"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/training/jobs/{job_id}/train-longer"): RoutePolicy(
        _LOCAL,
        justification="§16.3 renames and moves checkpoints in the run's host folder and queues the ai-toolkit trainer process to run again on the host; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("GET", "/api/v1/training/presets"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/training/presets/check"): RoutePolicy(
        _OWNER,
        justification="Fetches the recipe list from the fixed pixlstash.dev URL and writes verified recipes into the app's own cache beside the hub; takes no URL or path from the caller and returns no per-object data; POST blocked for READ tokens; owner only",
    ),
    ("GET", "/api/v1/training/sample-prompts"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/training/dataset"): RoutePolicy(_OWNER),
    ("GET", "/api/v1/training/character_set_suggestion"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/training/resolve"): RoutePolicy(_OWNER),
    ("POST", "/api/v1/training/jobs"): RoutePolicy(
        _LOCAL,
        justification="§16.3 starts an ai-toolkit trainer process on the host and writes the job's dataset and output under the image root; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/training/jobs/{job_id}/cancel"): RoutePolicy(
        _LOCAL,
        justification="§16.3 signals the host process group of a running trainer; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/training/jobs/{job_id}/quit-comfyui"): RoutePolicy(
        _LOCAL,
        justification="§16.3 lets PixlStash end the owner's local ComfyUI process (terminate) to make room for a queued run; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("DELETE", "/api/v1/training/jobs/{job_id}"): RoutePolicy(
        _LOCAL,
        justification="§16.3 removes a job's host work folder and dataset snapshot and its rows; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("GET", "/api/v1/training/ai-toolkit/discover"): RoutePolicy(
        _LOCAL,
        justification="§16.3 discloses host paths: it searches the owner's home directory and the shelf's folders for an ai-toolkit checkout and returns the paths it found and tried; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("POST", "/api/v1/training/ai-toolkit/check"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3 RED LINE (#2295): chooses argv[0] of a host process and runs it at once (a torch/CUDA probe and run.py --help), at least as powerful as server/restart; loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    ("GET", "/api/v1/training/ai-toolkit/status"): RoutePolicy(
        _LOCAL,
        justification="§16.3 discloses host paths: the configured checkout, its interpreter, its datasets folder and the run folder, with their run counts; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1)",
    ),
    ("GET", "/api/v1/training/output-folder"): RoutePolicy(
        _LOCAL,
        justification="§16.3 discloses a host path: the folder every trained LoRA lands in, and PixlStash's own folder beside the hub; owner + loopback/LAN/Tailscale, or remote owner iff allow_remote_host_ops=true (§16.3.1), like ai-toolkit/status (#4581)",
    ),
    ("PUT", "/api/v1/training/output-folder"): RoutePolicy(
        _LOCAL,
        justification="§16.3 chooses a host folder every later training run writes into, and makes the shelf's other training folders ordinary ones; it moves and deletes nothing; a local owner only (#4581)",
    ),
    ("PUT", "/api/v1/training/ai-toolkit/config"): RoutePolicy(
        _LOOPBACK,
        justification="§16.3 RED LINE (#2295): stores the Python that is argv[0] of every later trainer process and the checkout it runs in, both checked on this host; loopback-only, allow_remote_host_ops can NOT loosen it",
    ),
    # ── routes/training_computers.py (the computer training runs on, Vast.ai; #4581)
    ("GET", "/api/v1/training/computers"): RoutePolicy(_OWNER),
    ("PUT", "/api/v1/training/computers/default"): RoutePolicy(
        _OWNER,
        justification="Chooses which computer the owner's next training run is quoted for (this one or Vast.ai); writes one choice beside the hub and spends nothing; PUT blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/training/computers/vastai/key"): RoutePolicy(
        _LOCAL,
        justification="Stores the owner's Vast.ai API key on this machine, which every later rental spends that account's credit with; no route reads it back; a local owner only, like the other host credentials (§16.3)",
    ),
    ("DELETE", "/api/v1/training/computers/vastai/key"): RoutePolicy(
        _LOCAL,
        justification="Deletes the owner's stored Vast.ai API key; a local owner only, as storing it is (§16.3)",
    ),
    ("PATCH", "/api/v1/training/computers/vastai/settings"): RoutePolicy(
        _LOCAL,
        justification="Changes the countries, preference and per-run spending limit PixlStash rents on with the owner's Vast.ai key; a local owner only, as the key is (§16.3)",
    ),
    ("POST", "/api/v1/training/computers/vastai/quote"): RoutePolicy(
        _OWNER,
        justification="Searches Vast.ai's offers with the owner's stored key and answers one estimated machine and price; rents nothing, never answers the key, takes no address from the caller; owner only",
    ),
    ("POST", "/api/v1/training/huggingface/token"): RoutePolicy(
        _LOCAL,
        justification="Stores the owner's HuggingFace token on this machine, given to local training runs as HF_TOKEN; no route reads it back; a local owner only, like the other host credentials (§16.3)",
    ),
    ("POST", "/api/v1/training/huggingface/licences"): RoutePolicy(
        _OWNER,
        justification="Asks HuggingFace, with the owner's stored token, whether each gated model a recipe downloads may be downloaded; never answers the token, takes no URL; POST blocked for READ tokens; owner only (#4581)",
    ),
    ("DELETE", "/api/v1/training/huggingface/token"): RoutePolicy(
        _LOCAL,
        justification="Deletes the owner's stored HuggingFace token; a local owner only, as storing it is (§16.3)",
    ),
    # ── routes/skin_detail.py (skin detail: a person's layers and sets) ─────
    ("GET", "/api/v1/characters/{character_id}/skin-detail"): RoutePolicy(
        _CHAR, id_param="character_id"
    ),
    ("POST", "/api/v1/characters/{character_id}/skin-detail/sets"): RoutePolicy(
        _OWNER,
        justification="Make a skin-detail set; POST blocked for READ tokens; owner only",
    ),
    (
        "PATCH",
        "/api/v1/characters/{character_id}/skin-detail/sets/{set_id}",
    ): RoutePolicy(
        _OWNER,
        justification="Change a skin-detail set; PATCH blocked for READ tokens; owner only",
    ),
    (
        "DELETE",
        "/api/v1/characters/{character_id}/skin-detail/sets/{set_id}",
    ): RoutePolicy(
        _OWNER,
        justification="Delete a skin-detail set and, optionally, its layers; DELETE blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/characters/{character_id}/skin-detail/layers"): RoutePolicy(
        _OWNER,
        justification="Make a skin-detail layer; POST blocked for READ tokens; owner only",
    ),
    (
        "PATCH",
        "/api/v1/characters/{character_id}/skin-detail/layers/{layer_id}",
    ): RoutePolicy(
        _OWNER,
        justification="Change a skin-detail layer; PATCH blocked for READ tokens; owner only",
    ),
    (
        "POST",
        "/api/v1/characters/{character_id}/skin-detail/layers/{layer_id}/copy",
    ): RoutePolicy(
        _OWNER,
        justification="Copy a skin-detail layer, with its map file; POST blocked for READ tokens; owner only",
    ),
    (
        "DELETE",
        "/api/v1/characters/{character_id}/skin-detail/layers/{layer_id}",
    ): RoutePolicy(
        _OWNER,
        justification="Delete a skin-detail layer and its map file; DELETE blocked for READ tokens; owner only",
    ),
    ("POST", "/api/v1/pictures/{picture_id}/skin-detail/preview"): RoutePolicy(
        _PIC,
        id_param="picture_id",
    ),
    ("POST", "/api/v1/pictures/{picture_id}/skin-detail/face-map"): RoutePolicy(
        _PIC,
        id_param="picture_id",
    ),
    ("GET", "/api/v1/pictures/{picture_id}/skin-detail/paint"): RoutePolicy(
        _PIC,
        id_param="picture_id",
    ),
    (
        "PUT",
        "/api/v1/pictures/{picture_id}/skin-detail/paint/{character_id}",
    ): RoutePolicy(
        _OWNER,
        justification="Save a person's body freckles on a picture; PUT blocked for READ tokens; owner only",
    ),
    (
        "DELETE",
        "/api/v1/pictures/{picture_id}/skin-detail/paint/{character_id}",
    ): RoutePolicy(
        _OWNER,
        justification="Delete a person's body freckles on a picture; DELETE blocked for READ tokens; owner only",
    ),
    # Lists nothing to a token scoped to a resource: the stack may hold pictures outside its scope.
    ("GET", "/api/v1/pictures/{picture_id}/skin-detail/versions"): RoutePolicy(
        _PIC,
        id_param="picture_id",
    ),
    # Returns the original's id only when that picture is in the token's scope too.
    ("GET", "/api/v1/pictures/{picture_id}/skin-detail/original"): RoutePolicy(
        _PIC,
        id_param="picture_id",
    ),
}


# Routes that exist only when a server-config flag is set. They are declared in
# ROUTE_POLICIES above so the gate admits them WHEN mounted (an undeclared route
# is denied at runtime and aborts boot), but they must not be reported as "dead
# declarations" in the normal configuration where they are absent.
#
# This set only ever SUPPRESSES a dead-declaration complaint. It cannot admit an
# undeclared route - ``undeclared`` is computed from the mounted set against the
# registry and never consults this - and it cannot weaken the policy applied to
# the route when it IS mounted. The cost is narrow and explicit: a declaration
# listed here will not be flagged as rot if its route is deleted outright, so
# keep the set tiny and justified.
CONDITIONALLY_MOUNTED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        # routes/test_hooks.py - mounted only when ``enable_test_hooks`` is true,
        # which only frontend/e2e/serve_e2e_backend.py sets.
        ("POST", "/api/v1/test-hooks/ws-event"),
        ("POST", "/api/v1/test-hooks/reference-folders/{folder_id}/rescan"),
        ("POST", "/api/v1/test-hooks/file-pictures"),
    }
)

# A conditional route must still be DECLARED: this set is an absence waiver, not
# a coverage waiver. Asserted at import so it can never be used to smuggle an
# undeclared route past the matrix.
_undeclared_conditionals = CONDITIONALLY_MOUNTED_ROUTES - set(ROUTE_POLICIES)
if _undeclared_conditionals:  # pragma: no cover - import-time invariant
    raise RuntimeError(
        "CONDITIONALLY_MOUNTED_ROUTES entries must also appear in ROUTE_POLICIES "
        f"(these do not): {sorted(_undeclared_conditionals)}"
    )
del _undeclared_conditionals

# WS routes: see authn/websocket.py - the HTTP authz gate does NOT cover
# WebSockets; their chokepoint is authenticate_websocket (plan §6). The one WS
# route (/api/v1/ws/updates) is acknowledged in the coverage
# matrix (tests/test_architecture_guardrails.py::test_websocket_routes_are_acknowledged)
# and is deliberately absent from ROUTE_POLICIES.

__all__ = ["ROUTE_POLICIES", "CONDITIONALLY_MOUNTED_ROUTES"]
