"""Architecture guardrail tests.

These tests enforce structural invariants that protect the refactored
architecture from regressing.  Most run in "audit mode" with an explicit
allowlist of known transitional violations; the allowlist shrinks as the
codebase migrates.
"""

import ast
import gc
import json
import os
import re
import shlex
import tempfile
import warnings
from pathlib import Path

import pytest

from tests.network_vectors import LAN_IPV4, PRIVATE_10_IPV4, PRIVATE_172_IPV4

REPO_ROOT = Path(__file__).parent.parent
PIXLSTASH_DIR = REPO_ROOT / "pixlstash"
ROUTES_DIR = REPO_ROOT / "pixlstash" / "routes"
TASKS_DIR = REPO_ROOT / "pixlstash" / "tasks"
SERVICES_DIR = REPO_ROOT / "pixlstash" / "services"
SERVER_PY = REPO_ROOT / "pixlstash" / "server.py"

# The picture-set lock guards (see pixlstash/services/set_lock_service.py). Any of
# these names appearing in a handler's source proves it consults the lock state.
_LOCK_GUARD_TOKENS = (
    "enforce_set_not_locked",
    "enforce_pictures_not_locked",
    "locked_picture_ids",
    "_assert_set_scope_not_locked",
)


# ---------------------------------------------------------------------------
# Guardrail 1: No private vault access from route handlers
# ---------------------------------------------------------------------------


def _iter_python_files(directory: Path):
    return directory.rglob("*.py")


def _has_private_vault_access(source: str) -> list[tuple[int, str]]:
    """Return (lineno, snippet) for any private attribute access on vault.

    Detects patterns like ``vault._attr`` or ``server.vault._attr``.
    """
    hits = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        if re.search(r"vault\._[a-zA-Z]", line):
            hits.append((lineno, line.strip()))
    return hits


def test_no_private_vault_access_from_routes():
    violations = []
    for path in sorted(_iter_python_files(ROUTES_DIR)):
        source = path.read_text(encoding="utf-8")
        hits = _has_private_vault_access(source)
        for lineno, snippet in hits:
            violations.append(
                f"{path.relative_to(REPO_ROOT).as_posix()}:{lineno}: {snippet}"
            )
    assert not violations, (
        "Private vault attribute access detected in route handlers.\n"
        "Add a public method to Vault instead:\n" + "\n".join(violations)
    )


# ---------------------------------------------------------------------------
# Guardrail 2: Direct DB calls from routes (audit mode with allowlist)
#
# The allowed set shrinks as routes are migrated to service functions.
# Remove a file from the allowlist once its direct db calls are refactored.
# ---------------------------------------------------------------------------

_DB_CALL_PATTERN = re.compile(r"vault\.db\.run_(task|immediate_read_task)")

# Known transitional files that still call vault.db.run_* directly.
# Remove each file from this set once it is migrated to a service function.
_DIRECT_DB_CALL_ALLOWLIST = {
    "pixlstash/routes/characters.py",
    "pixlstash/routes/characters_faces.py",
    "pixlstash/routes/comfyui.py",
    "pixlstash/routes/config.py",
    "pixlstash/routes/guest_scores.py",
    "pixlstash/routes/import_folders.py",
    "pixlstash/routes/picture_sets.py",
    "pixlstash/routes/pictures/_character_likeness.py",
    "pixlstash/routes/pictures/_crud.py",
    "pixlstash/routes/pictures/_export.py",
    "pixlstash/routes/pictures/_faces.py",
    "pixlstash/routes/pictures/_helpers.py",
    "pixlstash/routes/pictures/_import.py",
    "pixlstash/routes/pictures/_listing.py",
    "pixlstash/routes/pictures/_misc.py",
    "pixlstash/routes/pictures/_search.py",
    "pixlstash/routes/pictures/_serving.py",
    "pixlstash/routes/pictures/_thumbnails.py",
    "pixlstash/routes/projects.py",
    "pixlstash/routes/reference_folders.py",
    "pixlstash/routes/stacks.py",
    "pixlstash/routes/tags.py",
    "pixlstash/routes/training.py",
}


def test_no_new_direct_db_calls_from_routes():
    """Fail if a route file that is NOT in the allowlist calls vault.db directly."""
    unlisted_violations = []
    for path in sorted(_iter_python_files(ROUTES_DIR)):
        # as_posix(): the allowlist uses "/" separators, but relative_to()
        # yields "\" on Windows - str() would never match the allowlist there.
        rel = path.relative_to(REPO_ROOT).as_posix()
        if not _DB_CALL_PATTERN.search(path.read_text(encoding="utf-8")):
            continue
        if rel not in _DIRECT_DB_CALL_ALLOWLIST:
            unlisted_violations.append(rel)
    assert not unlisted_violations, (
        "New direct vault.db calls found in route file(s) not in the allowlist.\n"
        "Add a service function in pixlstash/services/ instead:\n"
        + "\n".join(unlisted_violations)
    )


# ---------------------------------------------------------------------------
# Guardrail 3: Services must not call vault.db directly
# ---------------------------------------------------------------------------


def test_services_no_direct_db_calls():
    # See docs/backend_architecture.md §10.1 for the rule and what to do on failure.
    # Known transitional service files that still call vault.db.run_* directly
    # (inside a thin wrapper around their *_in_session functions).
    # Add a new such file here WITH a justification; remove each file from this
    # set once it is migrated to accept a Session.
    _direct_db_call_service_allowlist = {
        "pixlstash/services/studio_db.py",  # thin wrapper: runs the Studio routes' units of work (each takes a session) on the vault's db
        "pixlstash/services/config_service.py",  # vault-injection pattern
        # vault-injection pattern; a watcher-thread orchestrator with one read
        # (the edit's original) beside an import that is import_derived_outputs'
        "pixlstash/services/edit_copies.py",
        # vault-injection pattern; owns the register -> wait-for-scan -> assign
        # commit lifecycle across separate transactions over time (the
        # scan-status poll cannot share a session with the later write), so no
        # single caller-supplied session would fit every stage.
        "pixlstash/services/folder_structure_commit_service.py",
        "pixlstash/services/dedup_sweep_service.py",  # vault-injection pattern; read-only wrapper around plan_sweep_in_session
        "pixlstash/services/dedup_tier_service.py",  # vault-injection pattern; thin wrappers around the *_in_session queue reads and the scan request
        "pixlstash/services/dedup_verdict_service.py",  # vault-injection pattern; thin wrappers around the *_in_session verdict writers
        "pixlstash/services/e2e_seed_service.py",  # vault-injection pattern; e2e-only start-up seed around register_seed_folder_in_session
        "pixlstash/services/e2e_workflow_seed.py",  # vault-injection pattern; e2e-only start-up seed and the file-pictures hook, writes through add_pictures_in_session and file_pictures_in_session
        "pixlstash/services/impossible_tag_clear_service.py",  # vault-injection pattern; bulk impossible-tag clear/undo
        "pixlstash/services/keep_cover_only_service.py",  # vault-injection pattern; thin wrappers around the *_in_session keep-cover-only preview and collapse
        "pixlstash/services/library_insights_service.py",  # vault-injection pattern; read-only wrapper around build_insights_in_session
        "pixlstash/services/mixed_stack_service.py",  # vault-injection pattern; thin wrappers around the *_in_session mixed-stack list, actions and Keep
        "pixlstash/services/model_shelf_service.py",  # vault-injection pattern; the adapter_attachment reads are the vault half of a hub/vault join no session can span
        "pixlstash/services/picture_stats.py",  # pending session injection refactor
        "pixlstash/services/search_query_service.py",  # vault-injection pattern; DB queries for search endpoints
        "pixlstash/services/share_service.py",  # vault-injection pattern
        "pixlstash/services/character_sheet.py",  # vault-injection pattern; thin wrappers around the sheet-face read and the panel filing, beside the import of the cut panels
        "pixlstash/services/location_angles.py",  # vault-injection pattern; thin wrappers around pictures_in_session and the frame filing, beside the import of the video's frames
        "pixlstash/services/face_clusters.py",  # vault-injection pattern; thin wrappers around read_person_in_session and the reference-cluster write, the clustering run outside the reader
        "pixlstash/services/tag_prediction_service.py",  # vault-injection pattern
        "pixlstash/services/tag_suggestion_service.py",  # vault-injection pattern; review-queue writeback
        "pixlstash/services/tagger_run_service.py",  # vault-injection pattern; tagger run history upsert
        "pixlstash/services/workflow_library_service.py",  # vault-injection pattern; read-only wrappers around the session-level workflow counts
        "pixlstash/services/workflow_set_verdicts.py",  # vault-injection pattern; fetch_set_checks is a read-only wrapper around recipe_evidence(session), the vault half of a hub/vault join no session can span
        "pixlstash/services/tag_scan_service.py",  # vault-injection pattern; sync near-neighbour tag scan
        "pixlstash/services/review_service.py",  # vault-injection pattern; orchestrates scan + review lifecycle
        "pixlstash/services/saved_recipe_service.py",  # vault-injection pattern; thin wrappers around the *_in_session saved-recipe reads and writes
        "pixlstash/services/tag_health_service.py",  # vault-injection pattern; background cache rebuild dispatch
        "pixlstash/services/snapshot_service.py",  # vault-injection pattern; owns snapshot lifecycle
        # restore_service.py was decomposed into the restore/ package (plan §4.4);
        # the DB-swap / upsert / preview modules keep the vault-injection pattern.
        "pixlstash/services/restore/full_restore.py",  # vault-injection pattern; owns DB-swap lifecycle
        "pixlstash/services/restore/resource_restore.py",  # vault-injection pattern; per-resource upsert
        "pixlstash/services/restore/preview.py",  # vault-injection pattern; restore previews + hash compare
        "pixlstash/services/restore/schema_upgrade.py",  # vault-injection pattern; two reads of where the live files and folders are, for the scratch copy every restore and preview reads
        "pixlstash/services/comfyui_service.py",  # vault-injection pattern; owns ComfyUI output-import orchestration
        "pixlstash/services/scrapheap_service.py",  # vault-injection pattern; thin wrappers around the *_in_session purge/retention functions
        # The op-log's whole point is that capture -> mutation -> capture ->
        # record run in ONE queued task; the wrapper owning that submission is
        # the atomicity guarantee, not transitional debt.
        "pixlstash/services/operation_log_service.py",  # vault-injection pattern; atomic record-with-mutation task
        "pixlstash/services/picture_changes_service.py",  # vault-injection pattern; thin read-only wrappers around entity_changes and folder_changes
        # v1.11 Phase 4b. The two vault-taking entry points (picture_layout,
        # move_to_match) exist so the routes do not, and move_to_match owes the
        # same atomicity the op-log wrapper above does: plan, move the files,
        # capture and record inside ONE queued task, or a write landing between
        # the plan and the record is attributed to this move.
        "pixlstash/services/layout_move_service.py",  # vault-injection pattern; atomic plan-move-record task
        # v1.11 Phase 5. pending_moves(vault) is the canonical thin
        # *_in_session wrapper (pending_summary_in_session); apply_reviews
        # owes run_recorded_metadata_task the same atomicity layout_move_service
        # owes it above - capture, mutate and record in ONE queued task.
        "pixlstash/services/move_reconciliation_service.py",
        # v1.11 Phase 4c. run_migration_pass owes exactly the atomicity
        # move_to_match owes above - plan, move the files, capture and record
        # in ONE queued task - and preview_migration is its read half, which
        # walks the whole library's paths and must see one consistent snapshot
        # of them.
        "pixlstash/services/layout_migration_service.py",
    }

    violations = []
    for path in sorted(_iter_python_files(SERVICES_DIR)):
        # as_posix(): allowlist uses "/" separators (see note above).
        rel = path.relative_to(REPO_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        if not _DB_CALL_PATTERN.search(source):
            continue
        if rel in _direct_db_call_service_allowlist:
            continue
        for lineno, line in enumerate(source.splitlines(), start=1):
            if _DB_CALL_PATTERN.search(line):
                violations.append(f"{rel}:{lineno}: {line.strip()}")
    assert not violations, (
        "Service files must receive a pre-opened session, not call vault.db directly.\n"
        "Either (a) refactor the function to take `session: Session` (the *_in_session "
        "pattern), or (b) if this is a thin wrapper around an *_in_session function, add "
        "the file to _direct_db_call_service_allowlist above with a one-line justification.\n"
        "See docs/backend_architecture.md §10.1.\n" + "\n".join(violations)
    )


# ---------------------------------------------------------------------------
# Guardrail 4: All finder depends_on() values resolve to registered TaskType members
# ---------------------------------------------------------------------------


def _extract_tasktype_attrs_from_return(func_node: ast.FunctionDef) -> list[str]:
    """Collect every TaskType.<ATTR> attribute name returned directly by a function."""
    results = []
    for node in ast.walk(func_node):
        if isinstance(node, ast.Return) and node.value is not None:
            for child in ast.walk(node.value):
                if (
                    isinstance(child, ast.Attribute)
                    and isinstance(child.value, ast.Name)
                    and child.value.id == "TaskType"
                ):
                    results.append(child.attr)
    return results


def _collect_finder_info() -> tuple[set[str], set[str]]:
    """Return (all_finder_names, all_depends_on_tasktype_attrs) from task finder files."""
    finder_names: set[str] = set()
    depends_on_attrs: set[str] = set()

    for path in sorted(TASKS_DIR.glob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for item in node.body:
                if not isinstance(item, ast.FunctionDef):
                    continue
                if item.name == "finder_name":
                    for child in ast.walk(item):
                        if isinstance(child, ast.Return) and child.value is not None:
                            for grandchild in ast.walk(child.value):
                                if isinstance(grandchild, ast.Constant) and isinstance(
                                    grandchild.value, str
                                ):
                                    finder_names.add(grandchild.value)
                elif item.name == "depends_on":
                    depends_on_attrs.update(_extract_tasktype_attrs_from_return(item))

    return finder_names, depends_on_attrs


def test_finder_dependencies_resolve_to_registered_finders():
    from pixlstash.tasks.task_type import TaskType
    from pixlstash.work_planner import WorkPlanner

    finder_names, depends_on_attrs = _collect_finder_info()
    assert finder_names, (
        "Expected to find at least one finder_name() - check task file paths"
    )

    # Verify all TaskType attrs referenced in depends_on() exist on the enum.
    valid_task_type_attrs = {tt.name for tt in TaskType}
    unknown_attrs = depends_on_attrs - valid_task_type_attrs
    assert not unknown_attrs, (
        "Finder depends_on() references TaskType attributes that don't exist:\n"
        f"{sorted(unknown_attrs)}"
    )

    # Verify that at runtime every TaskType in depends_on() resolves to a registered finder.
    all_task_types = {
        task_type for task_type in TaskType if task_type.name in depends_on_attrs
    }
    try:
        from pixlstash.utils.path_mapper import PathMapper

        finders_dict = WorkPlanner.work_finders(
            database=None,
            engine_getter=lambda: None,
            path_mapper=PathMapper(),
            library_picture_path=lambda stored: None,
        )
        for task_type in all_task_types:
            assert task_type in finders_dict, (
                f"depends_on() references {task_type!r} but no finder is registered for it"
            )
    except Exception as exc:
        # If we can't instantiate finders (e.g. missing DB), skip the runtime
        # check - but surface why, so a silently broken setup is visible in the
        # test warning summary rather than passing unnoticed.
        warnings.warn(
            f"Skipped runtime finder-resolution check: {exc!r}",
            stacklevel=2,
        )


def test_work_finders_refuse_to_build_without_the_contained_resolver():
    """The thumbnail sweep renders a bitmap anyone with scope is served, so it
    reads only through ``Vault.library_picture_path``. A caller that forgets it
    must fail here, not leave every thumbnail failing one picture at a time."""
    from pixlstash.utils.path_mapper import PathMapper
    from pixlstash.work_planner import WorkPlanner

    with pytest.raises(TypeError, match="library_picture_path"):
        WorkPlanner.work_finders(
            database=None, engine_getter=lambda: None, path_mapper=PathMapper()
        )


# ---------------------------------------------------------------------------
# Guardrail 5: Every EventType is classified for WebSocket broadcast
# ---------------------------------------------------------------------------


def test_event_types_fully_classified():
    from pixlstash.event_types import EventType
    from pixlstash.ws.broadcaster import WsBroadcasterMixin

    all_event_types = {et.name for et in EventType}

    # EventTypes broadcast to WebSocket clients (from _should_send_ws_update).
    broadcast_types = frozenset(
        {
            EventType.CHANGED_PICTURES.name,
            EventType.PICTURE_IMPORTED.name,
            EventType.PLUGIN_PROGRESS.name,
            EventType.CHANGED_TAGS.name,
            EventType.CLEARED_TAGS.name,
            EventType.CHANGED_CHARACTERS.name,
            EventType.CHANGED_FACES.name,
            # The active library was replaced underneath every client. Sent to
            # all of them regardless of grid filters, because their picture ids
            # now name different pictures.
            EventType.LIBRARY_SWITCHED.name,
            # The GPU ran out of memory. A fact about the machine, so it goes to
            # every client regardless of grid filters.
            EventType.VRAM_OOM.name,
            # A VRAM lease changed state or work was paused to make room: the
            # machine's GPU again, so no grid filter applies.
            EventType.RESOURCE_LEASE.name,
            # Vault-wide reconciliation queue nudge (v1.11 Phase 5), like
            # VRAM_OOM: not a grid view a client's filters could exclude it from.
            EventType.EXTERNAL_MOVES_PENDING.name,
            # A workflow card changed (v1.12 B4). A card is not a picture, so
            # no grid filter says anything about whether a client wants it.
            EventType.CHANGED_WORKFLOWS.name,
            # Models moved onto the shelf from the Downloads folder. The shelf
            # is machine-wide, so no grid filter applies.
            EventType.MODELS_ARRIVED.name,
            # Captions changed; carries the picture ids.
            EventType.CHANGED_DESCRIPTIONS.name,
            # Snapshot and restore lifecycle: they carry snapshot or restore
            # details rather than picture ids.
            EventType.SNAPSHOT_CREATED.name,
            EventType.SNAPSHOT_DELETED.name,
            EventType.RESTORE_STARTED.name,
            EventType.RESTORE_COMPLETED.name,
            EventType.RESTORE_FAILED.name,
        }
    )

    # EventTypes explicitly NOT broadcast (silently drop or stats-only).
    # Extend this set when a new event type is intentionally excluded.
    non_broadcast_types = frozenset(
        {
            EventType.QUALITY_UPDATED.name,  # used only to invalidate the stats cache
        }
    )

    classified = broadcast_types | non_broadcast_types
    unclassified = all_event_types - classified

    assert not unclassified, (
        "New EventType member(s) added without broadcast classification.\n"
        "Add each to broadcast_types in _should_send_ws_update (ws/broadcaster.py) OR "
        "to non_broadcast_types in this test with an explanatory comment:\n"
        + str(sorted(unclassified))
    )

    unknown_in_broadcast = broadcast_types - all_event_types
    assert not unknown_in_broadcast, (
        f"broadcast_types references EventType(s) that no longer exist: {unknown_in_broadcast}"
    )

    unknown_in_non_broadcast = non_broadcast_types - all_event_types
    assert not unknown_in_non_broadcast, (
        f"non_broadcast_types references EventType(s) that no longer exist: {unknown_in_non_broadcast}"
    )

    sent = {
        et.name
        for et in EventType
        if WsBroadcasterMixin._should_send_ws_update(None, et, {})
    }
    assert sent == broadcast_types, (
        "broadcast_types disagrees with _should_send_ws_update: "
        f"sent but not listed {sorted(sent - broadcast_types)}, "
        f"listed but not sent {sorted(broadcast_types - sent)}"
    )


# ---------------------------------------------------------------------------
# Guardrail 6: Workers start via lifecycle, not at import / __init__ time
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Guardrail 7: Every label/curation SINK is lock-guarded or explicitly exempt
#
# A locked picture set is a hard freeze of its members' label/curation data. The
# recurring failure mode (CSO audit) is a NEW mutation path reaching a picture
# with no lock guard. A handler-list test only catches what its author remembered
# to list; this test is SINK-BASED instead: it enumerates every place the code
# writes label/curation data - Tag rows, the human-label ledger, the soft-delete
# flip, and a picture's description/score - and asserts the ENCLOSING function
# either carries a lock-guard token OR is on an explicit, justified exempt list.
# A guardrail that lists what you remembered cannot catch what you forgot; this
# one fails the moment an unguarded sink appears in a non-exempt function.
# See docs/reviews/2026-07-picture-set-locking-plan.md §7 and the CSO coverage audit.
# ---------------------------------------------------------------------------

VAULT_PY = REPO_ROOT / "pixlstash" / "vault.py"

# Label/curation write sinks. Matching one of these on a source line means that
# line mutates a picture's frozen-when-locked data.
_LABEL_SINK_RE = re.compile(
    r"(?:add\(Tag\("  # create a confirmed Tag row
    r"|delete\(Tag\)"  # delete confirmed Tag rows
    r"|record_human_label(?:_if_relevant)?\("  # write the human POS/NEG ledger
    r"|clear_human_label\("  # clear a human ledger entry
    r"|\.deleted\s*=\s*True"  # soft-delete a picture
    r"|\.(?:description|score)\s*=\s(?!=))"  # overwrite description / user score
)

# The description/score sink is only a *picture* label sink when the receiver is a
# picture. Drop writes to other models' description/score so they aren't flagged.
_NON_PICTURE_ATTR_RE = re.compile(
    r"\b(?:metadata|character|project|picture_set|row|self)\.(?:description|score)\s*="
)

# {(relative_path, enclosing_function_name): justification}. An exemption is a
# decision someone owns, per deny-by-default - each entry says why the sink is NOT
# a locked-set concern. Keep this list tight; a real mutation path belongs guarded.
_LABEL_SINK_EXEMPT = {
    # --- Internal chokepoints: every caller enforces/skips locked pics first ---
    ("pixlstash/services/tag_suggestion_service.py", "_set_tag"): (
        "internal suggestion Tag chokepoint; all callers (accept/dismiss/fix_twin/"
        "swap/_resolve/bulk_accept) enforce or skip locked pictures"
    ),
    ("pixlstash/services/tag_suggestion_service.py", "_reverse_review"): (
        "internal undo chokepoint; callers reopen_suggestion (enforce) and "
        "bulk_reopen (skip) guard locked pictures before invoking"
    ),
    ("pixlstash/services/impossible_tag_clear_service.py", "_clear_tags_in_session"): (
        "internal clear chokepoint; sole caller clear_in_session skips locked "
        "pictures via locked_picture_ids before invoking"
    ),
    # --- Machine-derived / rule-4-exempt background writes ---
    # NB: description regeneration is NOT rule-4 exempt (rule 3 freezes the
    # description). description_task._generate_descriptions_batch /
    # update_descriptions now SKIP locked pics (and MissingDescriptionFinder
    # excludes them), so they are guarded, not exempt.
    ("pixlstash/tasks/text_embedding_task.py", "_run_task"): (
        "in-memory carry-over of the existing description onto a fresh fetch to "
        "compute an embedding; no persistent label change"
    ),
    # --- New-picture ingest: a not-yet-imported picture cannot be in a locked set ---
    ("pixlstash/routes/pictures/_library_move.py", "_copy_into"): (
        "score and description carried onto the copy of a picture that is being "
        "created in ANOTHER library (new pic there); the source's own lock is "
        "honoured by the route, which skips locked pictures before copying"
    ),
    ("pixlstash/routes/pictures/_library_move.py", "persist"): (
        "tags of that same new picture in the other library (new pic)"
    ),
    ("pixlstash/services/comfyui_service.py", "import_task"): (
        "sentinel Tag on freshly-imported ComfyUI pictures (new pics)"
    ),
    ("pixlstash/vault.py", "import_default_data"): (
        "logo / default-data import (new pictures)"
    ),
    # --- Per-resource restore: the guard lives in its only caller ---
    ("pixlstash/services/restore/resource_restore.py", "_upsert_rows"): (
        "reached only from _restore_resource_from_snapshot, whose writer task "
        "calls _refuse_changes_to_locked_sets (enforce_pictures_not_locked, "
        "enforce_set_not_locked) before it restores any parent or row"
    ),
    # NB: characters.py::alter_char now SKIPS the description clear for locked pics
    # (keeps character reassignment + text_embedding invalidation), so it is
    # guarded, not exempt.
    # --- Op-log undo/redo: the guard lives at the single restore sink ---
    ("pixlstash/services/operation_log_service.py", "_apply_tags"): (
        "module-private tag reconciliation reached only from "
        "apply_state_in_session, which calls enforce_pictures_not_locked over "
        "the whole recorded state (every facet) before dispatching"
    ),
    # --- CSO-named, documented NON-sinks (no Tag/ledger/label write reaches a
    # picture here). Kept for the record; excluded from the stale-prune below
    # because the scanner never flags them (they don't match a sink pattern). ---
    ("pixlstash/services/tag_prediction_service.py", "delete_tag_predictions"): (
        "deletes machine TagPrediction rows only (rule 4); no confirmed Tag/ledger"
    ),
    ("pixlstash/services/tag_suggestion_service.py", "skip_suggestion"): (
        "sets status SKIPPED only; writes no Tag row and no ledger entry"
    ),
}

# CSO-named documented non-sinks: present in _LABEL_SINK_EXEMPT for the record but
# they never match a sink pattern, so the stale-prune must not expect them used.
_DOCUMENTED_NON_SINKS = frozenset(
    {
        ("pixlstash/services/tag_prediction_service.py", "delete_tag_predictions"),
        ("pixlstash/services/tag_suggestion_service.py", "skip_suggestion"),
    }
)

_SINK_SCAN_FILES = [ROUTES_DIR, SERVICES_DIR, TASKS_DIR]


def _innermost_enclosing_functions(tree: ast.AST, lineno: int) -> list[ast.AST]:
    """Return the function nodes spanning ``lineno``, outermost→innermost."""
    chain = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.lineno <= lineno <= (node.end_lineno or node.lineno)
    ]
    chain.sort(key=lambda n: n.lineno)
    return chain


def _iter_sink_files():
    for directory in _SINK_SCAN_FILES:
        yield from sorted(directory.rglob("*.py"))
    yield VAULT_PY


def _scan_label_sinks():
    """Yield (rel_path, lineno, enclosing_func_name, guarded, line) for each sink."""
    for path in _iter_sink_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        func_src = {
            node: (ast.get_source_segment(source, node) or "")
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        rel = path.relative_to(REPO_ROOT).as_posix()
        for lineno, raw in enumerate(source.splitlines(), start=1):
            stripped = raw.strip()
            if stripped.startswith(("#", "from ", "import ")):
                continue
            if not _LABEL_SINK_RE.search(raw):
                continue
            # description/score writes to non-picture models are not label sinks.
            if _NON_PICTURE_ATTR_RE.search(raw):
                continue
            chain = _innermost_enclosing_functions(tree, lineno)
            name = chain[-1].name if chain else "<module>"
            guarded = any(
                token in func_src[node]
                for node in chain
                for token in _LOCK_GUARD_TOKENS
            )
            yield rel, lineno, name, guarded, stripped


def test_label_mutation_sinks_are_lock_guarded():
    unguarded = []
    used_exemptions = set()
    for rel, lineno, name, guarded, line in _scan_label_sinks():
        if guarded:
            continue
        if (rel, name) in _LABEL_SINK_EXEMPT:
            used_exemptions.add((rel, name))
            continue
        unguarded.append(f"{rel}:{lineno} in '{name}': {line[:80]}")

    assert not unguarded, (
        "Label/curation sink(s) reach a picture with NO picture-set lock guard and "
        "no justified exemption (deny-by-default - each is a bug).\n"
        "Add `enforce_pictures_not_locked(session, ids, action)` (or a skip via "
        "`locked_picture_ids`) in the enclosing function, or, if it is genuinely "
        "not a locked-set concern, add a justified entry to _LABEL_SINK_EXEMPT:\n"
        + "\n".join(unguarded)
    )

    # Keep the exempt list honest: a stale entry (sink moved/guarded/removed) must
    # be pruned so the list never silently grows past what it still covers. The
    # documented non-sinks are exempt from this - they intentionally match no sink.
    stale = sorted(set(_LABEL_SINK_EXEMPT) - used_exemptions - _DOCUMENTED_NON_SINKS)
    assert not stale, (
        "Stale _LABEL_SINK_EXEMPT entries no longer match any unguarded sink "
        "(prune them):\n" + "\n".join(f"{r} :: {n}" for r, n in stale)
    )


def test_label_sink_guardrail_detects_a_removed_guard():
    """Meta-check: the sink scanner must FAIL a function whose guard is removed.

    Proves the guardrail has teeth - that it would catch a regression, not just
    pass vacuously. We take a known-guarded sink function, strip its guard tokens
    from the scanned source in-memory, and assert it flips to unguarded.
    """
    guarded_now = [
        (rel, name) for rel, _ln, name, guarded, _line in _scan_label_sinks() if guarded
    ]
    assert guarded_now, "expected at least one guarded label sink to exist"
    # Every currently-guarded sink function must rely on a guard token - remove the
    # tokens and it can no longer be considered guarded. Verify the scanner's guard
    # detection is token-driven (not incidental) for a representative sink.
    sample_rel, sample_name = guarded_now[0]
    path = REPO_ROOT / sample_rel
    source = path.read_text(encoding="utf-8")
    stripped = source
    for token in _LOCK_GUARD_TOKENS:
        stripped = stripped.replace(token, "REMOVED_GUARD")
    tree = ast.parse(stripped, filename=str(path))
    func_src = {
        node: (ast.get_source_segment(stripped, node) or "")
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == sample_name
    }
    assert func_src, f"could not re-locate {sample_name} after stripping guards"
    assert not any(
        token in seg for seg in func_src.values() for token in _LOCK_GUARD_TOKENS
    ), "stripping the guard tokens must leave the function unguarded"


# Internal Tag/ledger chokepoints in tag_suggestion_service. They are exempt from
# the sink scan above (they carry the actual Tag/ledger writes but are only ever
# reached from guarded/skipping callers). That exemption is ONLY safe while every
# caller guards - the test below enforces exactly that, so a suggestion action
# (swap / fix-twin / reopen / bulk-accept / bulk-reopen / accept) that writes via a
# chokepoint but drops its lock guard fails CI even though it has no direct sink.
_LOCK_TAG_CHOKEPOINTS = ("_set_tag", "_reverse_review", "_resolve", "_apply_writeback")


def test_lock_chokepoint_callers_are_guarded():
    path = SERVICES_DIR / "tag_suggestion_service.py"
    rel = path.relative_to(REPO_ROOT).as_posix()
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    call_res = [re.compile(rf"\b{re.escape(cp)}\s*\(") for cp in _LOCK_TAG_CHOKEPOINTS]

    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name in _LOCK_TAG_CHOKEPOINTS:
            continue  # a chokepoint calling another chokepoint is fine
        seg = ast.get_source_segment(source, node) or ""
        # Only consider a *direct* call in this function's own body, not calls made
        # by nested functions (those nested functions are their own nodes and are
        # checked independently). Strip nested function bodies before testing.
        own_body = seg
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                child_seg = ast.get_source_segment(source, child) or ""
                own_body = own_body.replace(child_seg, "")
        if not any(rx.search(own_body) for rx in call_res):
            continue
        if not any(tok in seg for tok in _LOCK_GUARD_TOKENS):
            violations.append(node.name)

    assert not violations, (
        "Function(s) call a Tag/ledger chokepoint (_set_tag/_reverse_review/"
        "_resolve/_apply_writeback) but carry no picture-set lock guard - a "
        "suggestion action could write frozen label data. Guard the caller "
        "(enforce_pictures_not_locked / locked_picture_ids skip):\n"
        f"  {rel}: " + ", ".join(sorted(violations))
    )


def test_workers_not_started_at_vault_init():
    """Vault.__init__ must not start worker threads; Vault.start() must."""
    from pixlstash.vault import Vault

    with tempfile.TemporaryDirectory() as tmp:
        with Vault(image_root=tmp, disable_background_workers=False) as vault:
            assert vault._task_runner is not None, (
                "_task_runner should be created in __init__"
            )
            assert not vault._task_runner.is_running(), (
                "TaskRunner must NOT be running after Vault.__init__() - "
                "workers should only start when Vault.start() is called"
            )
            assert not vault._work_planner.is_running(), (
                "WorkPlanner must NOT be running after Vault.__init__()"
            )

            vault.start()

            assert vault._task_runner.is_running(), (
                "TaskRunner must be running after Vault.start()"
            )
            assert vault._work_planner.is_running(), (
                "WorkPlanner must be running after Vault.start()"
            )


# ---------------------------------------------------------------------------
# Guardrail 8: Every mounted route is inventoried (authz-declaration scaffolding)
#
# Phase 0 of the backend authorization refactor (see the backend refactor plan
# §3.4/§6 and docs/backend_architecture.md §16.2). This is the safety net Phase 1
# builds on: it enumerates every ``(method, path_template)`` HTTP endpoint the
# built app actually exposes - the ground truth for the coverage matrix - and
# checks it against a declaration set. Today the declaration set is EMPTY (the
# ``authz`` registry does not exist yet), so this runs in AUDIT MODE with the
# full current-route allowlist below: it denies nothing and enforces no access
# policy - it only observes the route inventory. In Phase 1 the registry becomes
# the declaration set and entries burn down out of this allowlist as each route
# is declared, exactly like the direct-DB-call allowlist above.
#
# The enumeration uses pixlstash.route_inventory, which flattens FastAPI's lazy
# router inclusion via the framework's own resolver. Two fail-loud tests below
# guarantee the enumeration cannot silently under-count (which would fake
# "complete coverage") if a FastAPI upgrade changes the internal route model.
# ---------------------------------------------------------------------------

# The audit-mode allowlist of routes not yet declared in the authz registry.
# Phase 1 Step 2 back-filled ALL mounted routes into ``ROUTE_POLICIES``
# (pixlstash/authz/registry.py), so this set has burned down to EMPTY: the
# registry is now the sole coverage matrix. A newly added data route must be
# declared in the registry (no longer parked here); the two assertions below then
# keep the matrix arithmetic - an undeclared route can't merge, and a stale
# allowlist entry can't rot. Do NOT re-populate this to silence a new route:
# declare it in the registry instead.
_CURRENT_ROUTE_ALLOWLIST: frozenset[tuple[str, str]] = frozenset()


# The route modules that must each contribute at least one endpoint. This is the
# decisive cross-check that a whole router has not silently disappeared behind a
# FastAPI internal change - it is independent of the endpoint total. (test_hooks
# is intentionally absent: it is mounted only when enable_test_hooks=True.)
_EXPECTED_ROUTE_MODULES = frozenset(
    {
        "pixlstash.routes.characters",
        "pixlstash.routes.characters_faces",
        "pixlstash.routes.comfyui",
        "pixlstash.routes.config",
        "pixlstash.routes.filesystem",
        "pixlstash.routes.guest_scores",
        "pixlstash.routes.import_folders",
        "pixlstash.routes.operations",
        "pixlstash.routes.picture_sets",
        "pixlstash.routes.pictures._anomaly",
        "pixlstash.routes.pictures._character_likeness",
        "pixlstash.routes.pictures._crud",
        "pixlstash.routes.pictures._export",
        "pixlstash.routes.pictures._faces",
        "pixlstash.routes.pictures._face_search",
        "pixlstash.routes.pictures._import",
        "pixlstash.routes.pictures._likeness_search",
        "pixlstash.routes.pictures._listing",
        "pixlstash.routes.pictures._misc",
        "pixlstash.routes.pictures._search",
        "pixlstash.routes.pictures._serving",
        "pixlstash.routes.pictures._thumbnails",
        "pixlstash.routes.projects",
        "pixlstash.routes.reference_folders",
        "pixlstash.routes.reviews",
        "pixlstash.routes.share",
        "pixlstash.routes.snapshots",
        "pixlstash.routes.stacks",
        "pixlstash.routes.tag_health",
        "pixlstash.routes.tag_predictions",
        "pixlstash.routes.tag_suggestions",
        "pixlstash.routes.tagger_runs",
        "pixlstash.routes.taggers",
        "pixlstash.routes.tags",
    }
)

# WebSocket routes are acknowledged in the coverage matrix but are NOT covered by
# the HTTP authz gate - their chokepoint is authenticate_websocket (plan §6). The
# included WS route's effective prefix is not resolved by the FastAPI resolver,
# so its declared (unprefixed) path is recorded. Keyed by handler name so the
# entry is stable regardless of that prefix-resolution quirk.
_KNOWN_WEBSOCKET_ROUTES = frozenset(
    {
        ("websocket_updates", "/api/v1/ws/updates"),
    }
)

# Floor for the HTTP endpoint count. Well below the current total (207); its only
# job is to trip LOUD if the enumeration mechanism regresses and collapses to the
# ~14 app-level routes (which would fake "complete coverage"). Bump deliberately.
_EXPECTED_MIN_ENDPOINTS = 190


@pytest.fixture(scope="module")
def built_app():
    """Build the real Server app once for the route-inventory guardrails.

    Mirrors the construction used across the API test suite (see
    tests/test_api_coverage.py::_setup): a temp image root + minimal server
    config. Module-scoped so the (heavier) app build happens once.
    """
    from pixlstash.server import Server

    temp_dir = tempfile.TemporaryDirectory()
    image_root = os.path.join(temp_dir.name, "images")
    os.makedirs(image_root, exist_ok=True)
    server_config_path = os.path.join(temp_dir.name, "server-config.json")
    with open(server_config_path, "w") as fh:
        fh.write(json.dumps({"port": 8000}))
    server = Server(server_config_path)
    try:
        yield server.api
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_all_routes_declare_access_policy(built_app):
    """AUDIT MODE: every mounted route is inventoried against a declaration set.

    Phase 0 has no authz registry, so the declaration set is empty and the full
    current route set lives in _CURRENT_ROUTE_ALLOWLIST - this test denies
    nothing and enforces no access policy. It is the scaffolding Phase 1 grows
    into: when the registry lands, ``declared`` becomes the registry's keys and
    each declared route burns down out of the allowlist. Failing in EITHER
    direction keeps the coverage matrix arithmetic (docs/backend_architecture.md
    §16.2): a new undeclared route can't merge unnoticed, and a stale allowlist
    entry can't rot.
    """
    from pixlstash.authz.registry import ROUTE_POLICIES
    from pixlstash.route_inventory import api_endpoint_set

    # Phase 1 wires ``declared`` to the authz registry's declared (method, path)
    # keys. It is empty in Step 1 (the registry back-fill is Step 2), so the full
    # current route set still lives in _CURRENT_ROUTE_ALLOWLIST; as Step 2 fills
    # ROUTE_POLICIES each declared route burns down out of the allowlist.
    declared: frozenset[tuple[str, str]] = frozenset(ROUTE_POLICIES)

    live = api_endpoint_set(built_app)

    undeclared = live - declared - _CURRENT_ROUTE_ALLOWLIST
    assert not undeclared, (
        "Mounted route(s) are neither declared in the authz registry nor in the "
        "Phase-0 audit allowlist. A new data route must declare an access policy "
        "(Phase 1) or, during Phase 0, be added to _CURRENT_ROUTE_ALLOWLIST as a "
        "reviewed coverage-matrix change:\n"
        + "\n".join(f"  {m} {p}" for m, p in sorted(undeclared))
    )

    stale = _CURRENT_ROUTE_ALLOWLIST - live - declared
    assert not stale, (
        "Allowlist entr(y/ies) no longer correspond to any mounted route (route "
        "removed/renamed, or already declared in the registry). Prune them so the "
        "allowlist keeps shrinking honestly:\n"
        + "\n".join(f"  {m} {p}" for m, p in sorted(stale))
    )


# ---------------------------------------------------------------------------
# Guardrail: READ_BLOCKED_GET_PATHS names no route that is not an owner-class
# GET in the registry (issue #831)
# ---------------------------------------------------------------------------


def test_read_blocked_get_paths_name_declared_owner_class_gets():
    """No entry in ``READ_BLOCKED_GET_PATHS`` may be a path nothing declares.

    The frozenset is matched against the routed path exactly, so a typo, a
    removed route or a route since loosened leaves a string that silently
    protects nothing while reading as protection. Derived from
    ``ROUTE_POLICIES`` one class wider than the §16.3 locality tier, because the
    set legitimately also covers a few ``OWNER_ONLY`` config GETs.

    The forward direction - every locality-tier GET is *on* the belt - is
    ``tests/test_authz_host_capability_16_3.py``
    ``::test_every_untemplated_owner_class_get_is_on_the_read_blocked_belt``, and it
    is not repeated here: exact matching cannot express a templated path such as
    ``/models/{model_id}/samples`` at all, so that test asserts the rule for the
    untemplated routes and pins the templated ones as a known gap. A copy here
    without that distinction would only demand dead strings be added.

    The gate's own ``_enforce_unscoped_owner`` is the live enforcement for these
    routes and refuses the same tokens (pinned by
    ``tests/test_authz_gate_step3.py::test_local_owner_only_get_refused_at_the_gate``);
    the frozenset is the pre-routing layer that also survives an
    ``AUTHZ_GATE_ENFORCING = False`` rollback, which is why it still earns its
    keep rather than being deleted in favour of the single chokepoint.
    """
    from pixlstash.auth import READ_BLOCKED_GET_PATHS
    from pixlstash.authz.gate import OWNER_CLASS_POLICIES
    from pixlstash.authz.registry import ROUTE_POLICIES

    owner_class_gets = {
        path
        for (method, path), route_policy in ROUTE_POLICIES.items()
        if method == "GET" and route_policy.policy in OWNER_CLASS_POLICIES
    }

    stale = sorted(READ_BLOCKED_GET_PATHS - owner_class_gets)
    assert not stale, (
        "READ_BLOCKED_GET_PATHS entr(y/ies) do not name a GET route declared "
        "OWNER_ONLY/LOCAL_OWNER_ONLY/LOOPBACK_OWNER_ONLY in the authz registry - "
        "a typo, a removed route, or a route deliberately loosened. Fix the path "
        "or drop the entry:\n" + "\n".join(f"  {p}" for p in stale)
    )


def test_read_blocked_get_prefixes_cover_only_owner_class_gets():
    """A prefix on the belt may never swallow a route a share token may read.

    ``READ_BLOCKED_GET_PREFIXES`` refuses every scoped-token GET under a prefix,
    so one that also covered a scoped or public GET would break share links
    outright, and one that covers nothing protects nothing while reading as
    protection. Both directions are derived from ``ROUTE_POLICIES``.
    """
    from pixlstash.auth import READ_BLOCKED_GET_PREFIXES
    from pixlstash.authz.gate import OWNER_CLASS_POLICIES
    from pixlstash.authz.registry import ROUTE_POLICIES

    problems = []
    for prefix in READ_BLOCKED_GET_PREFIXES:
        assert prefix.endswith("/"), f"{prefix!r} would also match sibling names"
        under = {
            path: route_policy.policy
            for (method, path), route_policy in ROUTE_POLICIES.items()
            if method == "GET" and path.startswith(prefix)
        }
        if not under:
            problems.append(f"  {prefix} covers no declared GET")
        problems.extend(
            f"  {prefix} swallows {path} ({policy.name})"
            for path, policy in sorted(under.items())
            if policy not in OWNER_CLASS_POLICIES
        )
    assert not problems, "\n".join(problems)


# ---------------------------------------------------------------------------
# Guardrail: the written coverage matrix matches the registry, row for row
# ---------------------------------------------------------------------------

# Lives in docs/ rather than docs/reviews/ on purpose: docs/reviews/ is
# gitignored so review write-ups stay local, and a blocking CI gate must not
# read a file that a fresh checkout is not guaranteed to have.
COVERAGE_MATRIX_MD = REPO_ROOT / "docs" / "authz-coverage-matrix.md"

# Sections of the matrix document whose tables carry one row per declared route.
# The main table plus the conditionally-mounted waiver table together must
# account for every key in ROUTE_POLICIES.
_MATRIX_ROW_SECTIONS = (
    "## The matrix (one row per route)",
    "## Conditionally-mounted routes",
)

# | METHOD | `/effective/path` | policy | ... |. The policy cell may be wrapped in
# ** or ` for emphasis, which carries no meaning and is stripped.
_MATRIX_ROW_RE = re.compile(
    r"^\|\s*(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s*\|"
    r"\s*`([^`]+)`\s*\|"
    r"\s*([^|]*?)\s*\|"
)


def _parse_coverage_matrix_rows() -> list[tuple[str, str, str, int]]:
    """Extract (method, path, policy, line_no) from the matrix document's tables.

    Only lines inside the row-bearing sections are considered, so the many
    narrative tables elsewhere in the document (policy meanings, sign-off
    findings) cannot contribute phantom rows.
    """
    text = COVERAGE_MATRIX_MD.read_text(encoding="utf-8")
    lines = text.splitlines()

    rows: list[tuple[str, str, str, int]] = []
    sections_found = 0
    inside = False
    for lineno, line in enumerate(lines, start=1):
        if line.startswith("## "):
            inside = any(line.startswith(h) for h in _MATRIX_ROW_SECTIONS)
            if inside:
                sections_found += 1
            continue
        if not inside:
            continue
        match = _MATRIX_ROW_RE.match(line)
        if match:
            method, path, policy = match.groups()
            rows.append(
                (method, path, policy.replace("*", "").replace("`", "").strip(), lineno)
            )

    # FAIL-LOUD anti-vacuity: this test's whole value is that it actually reads
    # the document. A renamed heading or a reformatted table would otherwise
    # silently reduce it to comparing two empty sets and passing.
    assert sections_found == len(_MATRIX_ROW_SECTIONS), (
        f"Expected to find {len(_MATRIX_ROW_SECTIONS)} row-bearing section heading(s) in "
        f"{COVERAGE_MATRIX_MD.relative_to(REPO_ROOT).as_posix()} but found {sections_found}. "
        "A heading was renamed; update _MATRIX_ROW_SECTIONS so the rows are still parsed."
    )
    assert len(rows) >= 200, (
        f"Parsed only {len(rows)} route row(s) from the coverage matrix. The document "
        "declares well over 200, so the row regex has stopped matching the table format. "
        "Fix _MATRIX_ROW_RE rather than letting this comparison go vacuous."
    )
    return rows


def test_coverage_matrix_document_matches_the_registry():
    """The written matrix is machine-checked against ROUTE_POLICIES, both ways.

    docs/authz-coverage-matrix.md is the human-readable coverage matrix
    the security process depends on ("completeness must be arithmetic, not
    judgement"). Before this test nothing read it: the sibling
    test_all_routes_declare_access_policy compares the registry against the
    *live app* and never opens the markdown, so the document was free to drift
    from the code it claims to document, and it did: six declared routes had no
    row at all and one row was duplicated.

    Failing in BOTH directions is the point. A new route that lands a registry
    declaration but no row leaves the matrix incomplete, which is exactly the
    BOLA-by-omission mechanism this repo has shipped three times; a row with no
    declaration means the document asserts coverage that does not exist. The
    policy check catches the subtler drift: a row that exists but names the
    wrong access level is worse than a missing row, because it reads as
    reviewed.
    """
    from pixlstash.authz.registry import ROUTE_POLICIES

    rows = _parse_coverage_matrix_rows()

    seen: dict[tuple[str, str], int] = {}
    duplicated: list[str] = []
    for method, path, _policy, lineno in rows:
        key = (method, path)
        if key in seen:
            duplicated.append(f"  {method} {path} (lines {seen[key]} and {lineno})")
        else:
            seen[key] = lineno

    assert not duplicated, (
        "Route(s) appear more than once in the coverage matrix. Duplicated rows break the "
        "'one row per route' arithmetic and let two rows disagree about a policy:\n"
        + "\n".join(duplicated)
    )

    tabled = set(seen)
    declared = set(ROUTE_POLICIES)

    missing_rows = declared - tabled
    assert not missing_rows, (
        "Route(s) are declared in ROUTE_POLICIES but have no row in "
        f"{COVERAGE_MATRIX_MD.relative_to(REPO_ROOT).as_posix()}. The matrix is the "
        "artefact the security review reads; a declaration with no row is coverage that "
        "was never written down:\n"
        + "\n".join(f"  {m} {p}" for m, p in sorted(missing_rows))
    )

    orphan_rows = tabled - declared
    assert not orphan_rows, (
        "Coverage-matrix row(s) name a route that is not declared in ROUTE_POLICIES "
        "(route removed or renamed, or the path is mistyped). The document is claiming "
        "coverage that does not exist:\n"
        + "\n".join(f"  {m} {p}" for m, p in sorted(orphan_rows))
    )

    policy_drift: list[str] = []
    for method, path, policy, lineno in rows:
        actual = ROUTE_POLICIES[(method, path)].policy.name.lower()
        if policy.lower() != actual:
            policy_drift.append(
                f"  line {lineno}: {method} {path}: document says {policy!r}, "
                f"registry says {actual!r}"
            )

    assert not policy_drift, (
        "Coverage-matrix row(s) name a different access policy than the registry enforces. "
        "A row that reads as reviewed but states the wrong access level is worse than a "
        "missing row:\n" + "\n".join(policy_drift)
    )


# ---------------------------------------------------------------------------
# Guardrail: the ComfyUI token scope admits exactly what the pack calls (#1811)
# ---------------------------------------------------------------------------

COMFYUI_PACK_DIR = REPO_ROOT / "integrations" / "ComfyUI-PixlStash"
_COMFYUI_SCOPE_SECTION = "## The ComfyUI scope"
_HTTP_VERBS = {"get", "post", "put", "patch", "delete"}

# Paths the pack names away from the call that sends them (a constant, a
# table, a variable), so the method cannot be read off the source and is
# stated here. A path found that way and missing from this map fails the test.
_COMFYUI_PACK_INDIRECT_CALLS = {
    "/api/v1/pictures/thumbnails/1.webp": "GET",
    "/api/v1/model-icons/1": "GET",
    "/api/v1/characters/1/thumbnail": "GET",
    "/api/v1/picture_sets/1/thumbnail": "GET",
    "/api/v1/comfyui/workflows/convert": "POST",
    "/api/v1/workflow-operations/1/steps": "POST",
    "/api/v1/pictures/likeness-search": "POST",
    "/api/v1/pictures/face-search": "POST",
    "/api/v1/workflows/1/graph": "PUT",
}


def _comfyui_pack_calls(pack_dir: Path) -> set[tuple[str, str]]:
    """``(method, path)`` for every PixlStash API path the pack's code names.

    A path is a whole string or f-string under ``/api/v1/``; every
    interpolated value and ``{}`` placeholder is written as ``1``. The method
    is the HTTP verb of the call the path is an argument of (``client.get(...)``,
    or ``_proxy_get`` in the proxy), else the one ``_COMFYUI_PACK_INDIRECT_CALLS``
    states.
    """
    calls: set[tuple[str, str]] = set()
    unstated: list[str] = []
    for source in sorted(pack_dir.rglob("*.py")):
        relative = source.relative_to(pack_dir)
        if relative.parts[0] in {"tests", "vendor"}:
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"))
        verb_of: dict[int, str] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            verb = "get" if name == "_proxy_get" else name
            if verb in _HTTP_VERBS:
                for argument in node.args:
                    verb_of[id(argument)] = verb.upper()
        inside_fstring = {
            id(part)
            for node in ast.walk(tree)
            if isinstance(node, ast.JoinedStr)
            for part in node.values
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                text = "".join(
                    part.value if isinstance(part, ast.Constant) else "1"
                    for part in node.values
                )
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in inside_fstring
            ):
                text = node.value
            else:
                continue
            # A path and nothing else: prose that mentions one has spaces.
            if not re.fullmatch(r"/api/v1/\S+", text):
                continue
            path = re.sub(r"{[^}]*}", "1", text)
            method = verb_of.get(id(node)) or _COMFYUI_PACK_INDIRECT_CALLS.get(path)
            if method is None:
                unstated.append(f"  {relative.as_posix()}:{node.lineno}: {path}")
            else:
                calls.add((method, path))
    assert not unstated, (
        "The ComfyUI-PixlStash pack names PixlStash path(s) away from the call "
        "that sends them, so the method cannot be read from the source. State "
        "it in _COMFYUI_PACK_INDIRECT_CALLS:\n" + "\n".join(unstated)
    )
    return calls


def _route_template(app, method: str, path: str):
    """The effective template of the route ``method path`` resolves to: the
    first one mounted that matches, which is the router's own rule."""
    from starlette.routing import compile_path

    from pixlstash.route_inventory import iter_api_route_contexts

    for route_method, template, _route in iter_api_route_contexts(app):
        if route_method == method and compile_path(template)[0].match(path):
            return template
    return None


def test_the_comfyui_scope_admits_every_route_the_pack_calls(built_app):
    """The link key's allow-list and the pack's calls are the same set (#1811).

    The ComfyUI link key reaches only ``auth.COMFYUI_SCOPE_ROUTES``. A route
    the pack starts calling without an entry there is a node that fails with
    a 403 in somebody's ComfyUI; an entry the pack no longer calls is access
    the key has no reason to hold. Both directions fail here.
    """
    from pixlstash.auth import COMFYUI_SCOPE_ROUTES
    from pixlstash.authz.registry import ROUTE_POLICIES

    undeclared = COMFYUI_SCOPE_ROUTES - set(ROUTE_POLICIES)
    assert not undeclared, (
        "COMFYUI_SCOPE_ROUTES names route(s) the registry does not declare, so "
        f"the scope admits nothing for them: {sorted(undeclared)}"
    )

    if not (COMFYUI_PACK_DIR / "proxy_routes.py").is_file():
        message = (
            "integrations/ComfyUI-PixlStash is not checked out "
            "(git submodule update --init), so the pack's calls cannot be read."
        )
        if os.getenv("GITHUB_ACTIONS") == "true":
            pytest.fail(message + " The CI checkout must set `submodules: true`.")
        pytest.skip(message)

    calls = _comfyui_pack_calls(COMFYUI_PACK_DIR)
    assert len(calls) >= 20, (
        f"Read only {len(calls)} PixlStash call(s) out of the pack; it makes "
        "well over 20, so the reader has stopped finding them."
    )
    called: dict[tuple[str, str], str] = {}
    unresolved: list[str] = []
    for method, path in sorted(calls):
        template = _route_template(built_app, method, path)
        if template is None or template == "/{full_path:path}":
            unresolved.append(f"  {method} {path}")
        else:
            called[(method, template)] = path
    assert not unresolved, (
        "The pack calls PixlStash path(s) no route answers:\n" + "\n".join(unresolved)
    )

    refused = set(called) - COMFYUI_SCOPE_ROUTES
    assert not refused, (
        "The ComfyUI-PixlStash pack calls route(s) the ComfyUI token scope does "
        "not admit, so a linked ComfyUI is refused there. Add them to "
        "COMFYUI_SCOPE_ROUTES in pixlstash/auth.py (and the matrix section), "
        "after checking the nodes really need them:\n"
        + "\n".join(
            f"  {m} {t}  (called as {called[(m, t)]})" for m, t in sorted(refused)
        )
    )
    unused = COMFYUI_SCOPE_ROUTES - set(called)
    assert not unused, (
        "COMFYUI_SCOPE_ROUTES admits route(s) the pack no longer calls. Remove "
        "them: the link key should reach nothing the nodes do not use:\n"
        + "\n".join(f"  {m} {t}" for m, t in sorted(unused))
    )


def test_the_pack_call_reader_has_teeth(tmp_path):
    """The reader finds a direct call, a proxied one, an f-string and a
    stated indirect one, and refuses an indirect path nobody stated."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text('"/api/v1/ignored"\n')
    (tmp_path / "nodes.py").write_text(
        "def run(client, picture_id):\n"
        '    """/api/v1/in-a-docstring is prose."""\n'
        '    client.post("/api/v1/pictures/import", is_write=True)\n'
        '    client.get(f"/api/v1/pictures/{picture_id}/metadata")\n'
        '    _proxy_get(request, "/api/v1/projects")\n'
        '    path = "/api/v1/comfyui/workflows/convert"\n'
        '    table = {"set": "/api/v1/picture_sets/{}/thumbnail"}\n'
    )
    assert _comfyui_pack_calls(tmp_path) == {
        ("POST", "/api/v1/pictures/import"),
        ("GET", "/api/v1/pictures/1/metadata"),
        ("GET", "/api/v1/projects"),
        ("POST", "/api/v1/comfyui/workflows/convert"),
        ("GET", "/api/v1/picture_sets/1/thumbnail"),
    }
    (tmp_path / "more.py").write_text('NEW = "/api/v1/users/me/token"\n')
    with pytest.raises(AssertionError, match="more.py:1: /api/v1/users/me/token"):
        _comfyui_pack_calls(tmp_path)


def test_the_comfyui_scope_section_of_the_matrix_matches_the_code():
    """The written list of what the ComfyUI key reaches is the code's list."""
    from pixlstash.auth import COMFYUI_SCOPE_ROUTES
    from pixlstash.authz.registry import ROUTE_POLICIES

    rows: dict[tuple[str, str], str] = {}
    inside = False
    for line in COVERAGE_MATRIX_MD.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            inside = line.startswith(_COMFYUI_SCOPE_SECTION)
            continue
        match = _MATRIX_ROW_RE.match(line) if inside else None
        if match:
            method, path, policy = match.groups()
            rows[(method, path)] = policy
    assert set(rows) == COMFYUI_SCOPE_ROUTES, (
        f"The '{_COMFYUI_SCOPE_SECTION}' table in "
        f"{COVERAGE_MATRIX_MD.relative_to(REPO_ROOT).as_posix()} and "
        "auth.COMFYUI_SCOPE_ROUTES disagree. Only in the document: "
        f"{sorted(set(rows) - COMFYUI_SCOPE_ROUTES)}; only in the code: "
        f"{sorted(COMFYUI_SCOPE_ROUTES - set(rows))}"
    )
    drift = {
        key: policy
        for key, policy in rows.items()
        if policy != ROUTE_POLICIES[key].policy.name.lower()
    }
    assert not drift, f"Rows name a policy the registry does not: {drift}"


def test_route_enumeration_is_not_silently_undercounting(built_app):
    """FAIL-LOUD: the enumeration cannot collapse and fake complete coverage.

    The security value of the whole authz phase rests on the inventory being
    COMPLETE. The installed FastAPI resolves lazily-included routers through an
    internal helper; a future upgrade could change that model and make a naive
    walk under-count silently. These two independent tripwires make that loud:
    an absolute floor on the endpoint count, and - the decisive one - a check
    that every expected route module still contributes at least one endpoint.
    """
    from pixlstash.route_inventory import api_endpoint_set, route_module_names

    live = api_endpoint_set(built_app)
    assert len(live) >= _EXPECTED_MIN_ENDPOINTS, (
        f"Route enumeration returned only {len(live)} endpoints "
        f"(floor {_EXPECTED_MIN_ENDPOINTS}). The flattening of lazily-included "
        "routers has likely regressed (FastAPI upgrade?). Fix "
        "pixlstash/route_inventory.py before trusting any coverage claim."
    )

    live_modules = route_module_names(built_app)
    missing_modules = _EXPECTED_ROUTE_MODULES - live_modules
    assert not missing_modules, (
        "Route module(s) contribute ZERO endpoints to the inventory - a whole "
        "router has silently vanished from the enumeration (or was unmounted). "
        "This is exactly the false-coverage failure the inventory must catch:\n"
        + "\n".join(f"  {m}" for m in sorted(missing_modules))
    )


def test_websocket_routes_are_acknowledged(built_app):
    """WebSocket routes are recorded in the matrix but gated by their own path.

    WS is outside the HTTP authz gate (plan §6 - authenticate_websocket is the
    chokepoint). Enumerating them explicitly stops the registry from implying a
    false sense of WS coverage. A new WS route must be consciously acknowledged
    here, which prompts confirming its own auth path.
    """
    from pixlstash.route_inventory import websocket_endpoint_set

    live_ws = websocket_endpoint_set(built_app)
    assert live_ws == _KNOWN_WEBSOCKET_ROUTES, (
        "WebSocket route inventory changed. Update _KNOWN_WEBSOCKET_ROUTES and "
        "confirm each WS route authenticates via authenticate_websocket (the WS "
        "chokepoint - the HTTP authz gate does not cover WebSockets).\n"
        f"  added:   {sorted(live_ws - _KNOWN_WEBSOCKET_ROUTES)}\n"
        f"  removed: {sorted(_KNOWN_WEBSOCKET_ROUTES - live_ws)}"
    )


# ---------------------------------------------------------------------------
# The project-filter chokepoint's coverage is arithmetic, not remembered (§16.6)
# ---------------------------------------------------------------------------
#
# `authz.membership.enforce_project_filter_scope` runs on every declared route
# and refuses a `project_id` filter a scoped token may not name (#708). It reads
# `request.query_params` and matches against the fixed tuple
# `PROJECT_FILTER_QUERY_PARAMS`, so a route that spells the parameter any other
# way is silently uncovered - the omission class §16.2 exists to abolish.
#
# Anything whose *name* mentions a project is treated as a candidate filter, not
# just the two spellings already listed: the point is to catch a NEW spelling
# (`projects`, `filter_project`, `project_id_in`), which a narrow
# `^project_ids?$` match would sail straight past.
_PROJECT_PARAM_RE = re.compile(r"project", re.IGNORECASE)

# Query parameters whose name mentions a project but which are NOT a filter over
# the project space (so the gate must not refuse them). Every entry needs a
# reason; an empty mapping is the healthy state, and a new entry is a deliberate,
# reviewable claim rather than a loosened regex.
_NON_PROJECT_FILTER_QUERY_PARAMS: dict[str, str] = {}

# A query parameter that names a picture set: ``set`` or ``sets`` as a whole
# word of the snake_case name (``set_id``, ``picture_set_id``, ``source_set_id``,
# ``set_mode``), never inside one (``offset``, ``asset_id``, ``preset``).
_SET_PARAM_RE = re.compile(r"(?:^|_)sets?(?:_|$)", re.IGNORECASE)

# Query parameters that name a set but are NOT the set filter the gate checks
# (``authz.membership.SET_FILTER_QUERY_PARAMS``). Every entry needs a reason.
_NON_SET_FILTER_QUERY_PARAMS: dict[str, str] = {
    "source_set_id": (
        "POST /pictures/likeness-search's query set; the handler refuses a set "
        "the token cannot see with enforce_set_scope before reading it"
    ),
    "exclude_set_id": (
        "POST /pictures/likeness-search's excluded set; checked by the same "
        "enforce_set_scope call as source_set_id"
    ),
    "base_set_id": (
        "only reorders the ids already named in set_id / set_ids for the "
        "difference mode, and is ignored unless it is one of them"
    ),
    "set_mode": "how the named sets combine (union, intersection, ...); no id",
}

# A query parameter that names a folder of the server's disk: ``folder`` or
# ``path`` as a whole word (``reference_folder_id``, ``file_path_prefix``), never
# inside one (``subpath``).
_FOLDER_PARAM_RE = re.compile(r"(?:^|_)(?:folder|path)s?(?:_|$)", re.IGNORECASE)

# Query parameters that name a folder but do NOT filter pictures by it
# (``authz.membership.FOLDER_FILTER_QUERY_PARAMS``). Every entry needs a reason.
_NON_FOLDER_FILTER_QUERY_PARAMS: dict[str, str] = {
    "path": (
        "the folder an owner-only route acts on (folder picker, libraries, "
        "library layout, model folders); no picture listing takes it"
    ),
}

# Routes that take a project in a request BODY or FORM field **and declare it in
# the annotation**, so introspection can see it. `_iter_body_project_refs` reads
# each body parameter's declared type: it enumerates a *typed* body (a Pydantic
# request model, a `project_id: int | None = Form(...)`) exactly, and it sees
# NOTHING inside a body declared `payload: dict = Body(...)`. The opaque half is
# a real and acknowledged blind spot - see _PROJECT_REFS_IN_OPAQUE_BODY below.
# This set is therefore **not** the complete list of routes that take a project
# in a body; it is the complete list of the ones a machine can find.
#
# All of them are outside `enforce_project_filter_scope` (which reads the query
# string only), and nothing else checks the payload half. Today every one is a
# write, and a resource-scoped token can only be minted READ, so `auth.py`'s
# "block non-GET for a READ token" refuses them before the payload is ever read -
# unless the path is in `auth.READ_SAFE_POST_PATHS`, which none of these is. That
# argument is what the READ-reachability assertion below actually tests; the
# enumeration exists so a NEW typed body field has to be looked at.
# See docs/backend_architecture.md §16.6.
_PROJECT_REFS_IN_TYPED_BODY = frozenset(
    {
        ("POST", "/api/v1/pictures/import", "project_id"),
        ("POST", "/api/v1/pictures/import/staging", "payload.project_id"),
        ("POST", "/api/v1/reviews", "payload.project_id"),
        ("POST", "/api/v1/tag_suggestions/bulk-accept", "payload.project_id"),
        ("POST", "/api/v1/tag_suggestions/scan", "payload.project"),
        # v1.12 B7. `destination` says where a run with no source picture
        # files its output, so the project is the owner naming a destination
        # rather than a filter to narrow by. Both are OWNER_ONLY POSTs and
        # neither is in `READ_SAFE_POST_PATHS`, so no resource-scoped token
        # reaches either one - which is assertion 2 below, not a claim made
        # here.
        ("POST", "/api/v1/workflows/run", "body.destination.project_id"),
        ("POST", "/api/v1/workflows/run/preflight", "body.destination.project_id"),
        # The same body again, held for ComfyUI to open: `destination` is read
        # by nothing there, and the route is OWNER_ONLY like the two above.
        ("POST", "/api/v1/workflows/run/opening", "body.destination.project_id"),
        # The Studio (#2819): the project a scene is made in or moved to. Both
        # OWNER_ONLY, neither in READ_SAFE_POST_PATHS.
        ("POST", "/api/v1/studio/scenes", "payload.project_id"),
        ("PATCH", "/api/v1/studio/scenes/{scene_id}", "payload.project_id"),
    }
)

# Routes whose body is an OPAQUE mapping (`payload: dict = Body(...)`) and which
# read a project id out of it.
#
# **This list is hand-made, and no test can tell you it is complete.** A `dict`
# annotation declares no keys, so nothing about the payload of these routes is
# visible to introspection; the set was built by reading the handlers on
# 2026-08-04 and it will go stale silently as handlers change. It is written down
# so the known cases are known, NOT so the set can be treated as exhaustive. Do
# not build an argument that rests on this being everything.
#
# (A source grep for `project_id` over the opaque-bodied handlers was tried as a
# machine substitute and rejected: on the current tree it returns 8 routes, of
# which 3 - POST /characters/{id}/faces, POST+PUT /picture_sets/{id}/members -
# never read a project from the body at all and only mention the word while
# reconciling membership they derive themselves. A check with a 38% false-positive
# rate that still cannot prove absence buys the appearance of coverage, not
# coverage.)
_PROJECT_REFS_IN_OPAQUE_BODY = frozenset(
    {
        ("PATCH", "/api/v1/pictures/project", "payload.project_id"),
        ("POST", "/api/v1/characters", "payload.project_ids|payload.project_id"),
        ("POST", "/api/v1/picture_sets", "payload.project_ids|payload.project_id"),
        (
            "PATCH",
            "/api/v1/picture_sets/{id}",
            "payload.project_ids|payload.project_id",
        ),
    }
)

# The one thing about opaque bodies that IS arithmetic: which routes have one,
# and which of those a READ (resource-scoped) token can actually reach. For a
# route a READ token cannot reach, "we cannot see inside the body" costs nothing -
# the payload is never read. For a route it CAN reach, the blind spot is live, so
# every such route is hand-vetted here with what its handler actually reads. The
# intersection is enumerable even though the payloads are not, which is what keeps
# the blind spot bounded instead of open-ended.
_READ_REACHABLE_OPAQUE_BODY_ROUTES: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/pictures/thumbnails"): (
        "reads payload['ids'] only - a picture id list, narrowed by the gate's "
        "picture-scope policy. Names no project. Hand-checked 2026-08-04."
    ),
}


def _models_in(annotation):
    """Return EVERY Pydantic model reachable in ``annotation``, in no order.

    Returning only the *first* model made unions order-dependent: a stack-based
    walk of ``WithProject | Plain`` popped ``Plain`` first and stopped, so the
    project field on the other branch was never visited, while
    ``Plain | WithProject`` was caught. A caller may send either branch, so every
    branch has to be walked.
    """
    import typing

    from pydantic import BaseModel

    found = []
    pending = [annotation]
    while pending:
        current = pending.pop()
        if current is None:
            continue
        args = typing.get_args(current)
        if args:
            pending.extend(args)
        elif isinstance(current, type) and issubclass(current, BaseModel):
            if current not in found:
                found.append(current)
    return found


def _iter_body_project_refs(app):
    """Yield ``(method, path, dotted_field)`` for project-ish TYPED body fields.

    Walks each route's flattened body parameters, descending into every Pydantic
    model reachable from the declared annotation so a field on a request schema is
    found under its dotted path. Only the leaf name is matched against
    :data:`_PROJECT_PARAM_RE`, so a model merely *called* ``ProjectFoo`` does not
    trip it - only a field that names a project.

    **What it cannot see.** It reads ``field_info.annotation`` and nothing else, so
    a body declared ``payload: dict = Body(...)`` (or ``Any``, or ``list[dict]``)
    contributes nothing at all: the annotation declares no keys, so a project id
    read as ``payload["project_id"]`` is invisible here. That is the blind spot
    recorded in :data:`_PROJECT_REFS_IN_OPAQUE_BODY`, and it is why the
    exact-equality assertion below is scoped to *typed* bodies rather than claimed
    over all of them.

    Nesting is unbounded (recursion terminates on models already open on the
    current path, so a self-referential schema is safe). An earlier ``depth <= 4``
    cap descended through at most five nested models and silently dropped anything
    below that; a ``project_id`` six models down was measured as missed.
    """
    from pixlstash.route_inventory import (
        flatten_dependant_fields,
        iter_api_route_contexts,
    )

    def _walk(name, annotation, out, seen=frozenset()):
        descended = False
        for model in _models_in(annotation):
            if model in seen:
                continue
            descended = True
            for sub_name, sub_field in model.model_fields.items():
                _walk(
                    f"{name}.{sub_name}" if name else sub_name,
                    sub_field.annotation,
                    out,
                    seen | {model},
                )
        if descended:
            return
        if _PROJECT_PARAM_RE.search(name.rsplit(".", 1)[-1]):
            out.append(name)

    for method, path, route in iter_api_route_contexts(app):
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        found: list[str] = []
        for field in flatten_dependant_fields(dependant, "body_params"):
            annotation = getattr(getattr(field, "field_info", None), "annotation", None)
            _walk(getattr(field, "alias", None) or field.name, annotation, found)
        for dotted in sorted(set(found)):
            yield (method, path, dotted)


def _iter_opaque_body_routes(app):
    """Yield ``(method, path)`` for routes whose body admits keys nothing declares.

    A body parameter annotated ``dict`` / ``dict[...]`` / ``Any`` (directly or
    inside a container or union) carries arbitrary keys, so
    :func:`_iter_body_project_refs` can say nothing about its contents. Which
    *routes* are in that state is still perfectly enumerable, and that is what this
    yields.
    """
    import typing

    from pixlstash.route_inventory import (
        flatten_dependant_fields,
        iter_api_route_contexts,
    )

    def _is_opaque(annotation):
        pending = [annotation]
        while pending:
            current = pending.pop()
            if current is None:
                continue
            if current is typing.Any or current is dict:
                return True
            if typing.get_origin(current) is dict:
                return True
            pending.extend(typing.get_args(current))
        return False

    for method, path, route in iter_api_route_contexts(app):
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        for field in flatten_dependant_fields(dependant, "body_params"):
            annotation = getattr(getattr(field, "field_info", None), "annotation", None)
            if _models_in(annotation):
                continue
            if _is_opaque(annotation):
                yield (method, path)
                break


def test_project_filter_params_are_declared(built_app):
    """Every project-ish QUERY parameter is known to the project-filter gate.

    ``enforce_project_filter_scope`` can only refuse a filter it can see, and it
    sees exactly the names in ``PROJECT_FILTER_QUERY_PARAMS``. A route that takes
    the same question under a different name is a hole that no coverage matrix
    cell records, because the matrix records a route's *policy*, not the
    parameters it accepts (§16.6). This makes that second axis arithmetic.

    One-directional on purpose: declaring a name no route takes is harmless
    (``project_ids`` is declared ahead of a route using it), while a route taking
    an undeclared name is the bug.

    **What "machine-checked" does NOT mean here.** This walks *declared* query
    parameters and matches their *wire* names. Three shapes defeat it, and the
    third also weakens the anti-vacuity assertion below:

    1. **A wire name that does not say "project".** ``project_id: str =
       Query(None, alias="proj")`` is enumerated as ``proj``, which this regex does
       not match - and the gate is defeated by the same fact, because it matches
       ``request.query_params`` against ``PROJECT_FILTER_QUERY_PARAMS`` and the
       wire name really is ``proj``. Guardrail and gate fail together, which is
       precisely the case where a guardrail is worth nothing.
    2. **An undeclared parameter read straight off the request.** A handler doing
       ``request.query_params.get("owning_project")`` declares nothing, so it is
       invisible to this enumeration. Not hypothetical: ``routes/pictures/
       _misc.py`` and ``routes/pictures/_listing.py`` already read ``project_id``
       directly off ``request.query_params``, so the pattern is in-tree and
       available to copy. (Those two are covered *by the gate*, which reads the
       raw query string - but only because they kept the declared spelling.)
    3. **The nested-``Depends`` capability is not what the anti-vacuity assertion
       protects.** ``iter_api_query_params`` flattens the dependency tree so a
       parameter contributed one level down is enumerated, and §16.6 advertises
       that. But the assertion only requires ``project_id`` to be found *somewhere*,
       and ``project_id`` is taken at top level by a dozen routes: stub
       ``flatten_dependant_fields`` to a no-op and the assertion still passes while every
       nested parameter silently vanishes. No route today contributes a
       project-ish parameter *only* via a nested ``Depends``, so the capability is
       covered synthetically by
       ``test_query_parameter_enumeration_descends_nested_depends`` instead. That
       keeps the flattening honest; it does not make *this* test notice a real
       nested parameter disappearing, so do not assume it would.
    """
    from pixlstash.authz.membership import PROJECT_FILTER_QUERY_PARAMS
    from pixlstash.route_inventory import iter_api_query_params

    declared = set(PROJECT_FILTER_QUERY_PARAMS)

    found: dict[str, set[str]] = {}
    for method, path, name in iter_api_query_params(built_app):
        if _PROJECT_PARAM_RE.search(name):
            found.setdefault(name, set()).add(f"{method} {path}")

    # Anti-vacuity: the whole check is worthless if the parameter enumeration
    # silently returns nothing (a FastAPI internal moving, a dependant model
    # change). `project_id` is taken by a dozen routes and cannot legitimately
    # vanish, so its absence means the introspection broke, not that the codebase
    # got cleaner.
    assert "project_id" in found, (
        "The query-parameter enumeration found no `project_id` anywhere. That is "
        "not plausible - pixlstash/route_inventory.py::iter_api_query_params has "
        "stopped seeing route parameters (FastAPI internals moved?), so this "
        "guardrail is proving nothing. Fix the enumeration before trusting it."
    )

    undeclared = {
        name: routes
        for name, routes in found.items()
        if name not in declared and name not in _NON_PROJECT_FILTER_QUERY_PARAMS
    }
    assert not undeclared, (
        "Query parameter(s) name a project but are NOT in "
        "authz.membership.PROJECT_FILTER_QUERY_PARAMS, so the authz gate will "
        "not refuse them for a token with no project visibility - a scoped token "
        "can use them as a membership oracle (#708, §16.6).\n"
        "Fix: add the spelling to PROJECT_FILTER_QUERY_PARAMS (preferred), or - "
        "if it genuinely does not filter over the project space - add it to "
        "_NON_PROJECT_FILTER_QUERY_PARAMS in this file WITH a reason. Do not "
        "narrow the regex.\n"
        + "\n".join(
            f"  {name}: {sorted(routes)}" for name, routes in sorted(undeclared.items())
        )
    )

    stale = set(_NON_PROJECT_FILTER_QUERY_PARAMS) - set(found)
    assert not stale, (
        "Entr(y/ies) in _NON_PROJECT_FILTER_QUERY_PARAMS no longer match any "
        "mounted route's query parameters. Prune them so the exemption list "
        "cannot rot into cover for a future parameter of the same name:\n"
        + "\n".join(f"  {name}" for name in sorted(stale))
    )


def test_folder_filter_params_are_declared(built_app):
    """Every folder-ish QUERY parameter is known to the folder-filter check.

    The folder counterpart of ``test_project_filter_params_are_declared``, with
    the same limits (read that docstring). ``enforce_folder_filter_allowed``
    refuses only the names in ``FOLDER_FILTER_QUERY_PARAMS``. A route that took
    the same filter under another name would tell a scoped token whether a
    guessed folder is right (§16.8).
    """
    from pixlstash.authz.membership import FOLDER_FILTER_QUERY_PARAMS
    from pixlstash.route_inventory import iter_api_query_params

    declared = set(FOLDER_FILTER_QUERY_PARAMS)

    found: dict[str, set[str]] = {}
    for method, path, name in iter_api_query_params(built_app):
        if _FOLDER_PARAM_RE.search(name):
            found.setdefault(name, set()).add(f"{method} {path}")

    # Anti-vacuity, and the reason this one is not one-directional: a listing
    # filter that was renamed would leave its old name here checking nothing.
    assert declared <= set(found), (
        "No route takes "
        f"{sorted(declared - set(found))}. Either the filter was renamed, and "
        "authz.membership.FOLDER_FILTER_QUERY_PARAMS must follow, or "
        "pixlstash/route_inventory.py::iter_api_query_params has stopped seeing "
        "route parameters."
    )

    undeclared = {
        name: routes
        for name, routes in found.items()
        if name not in declared and name not in _NON_FOLDER_FILTER_QUERY_PARAMS
    }
    assert not undeclared, (
        "Query parameter(s) name a folder but are NOT in "
        "authz.membership.FOLDER_FILTER_QUERY_PARAMS, so the authz gate will not "
        "refuse them for a token that reads no folder (§16.8).\n"
        "Fix: add the spelling to FOLDER_FILTER_QUERY_PARAMS; only if it does not "
        "filter pictures by a folder, add it to _NON_FOLDER_FILTER_QUERY_PARAMS "
        "in this file WITH a reason.\n"
        + "\n".join(
            f"  {name}: {sorted(routes)}" for name, routes in sorted(undeclared.items())
        )
    )

    stale = set(_NON_FOLDER_FILTER_QUERY_PARAMS) - set(found)
    assert not stale, (
        "Entr(y/ies) in _NON_FOLDER_FILTER_QUERY_PARAMS no longer match any "
        "mounted route's query parameters. Prune them:\n"
        + "\n".join(f"  {name}" for name in sorted(stale))
    )


def test_set_filter_params_are_declared(built_app):
    """Every set-ish QUERY parameter is known to the set-filter gate.

    The set counterpart of ``test_project_filter_params_are_declared``, and
    with the same limits (read that docstring): ``enforce_set_filter_scope``
    refuses a scoped token's filter by a set it cannot see, but it sees only
    the names in ``SET_FILTER_QUERY_PARAMS``. A route that took the same
    filter as ``picture_set_id`` would answer it unchecked and tell a picture,
    person or project token which of its pictures are in a set it cannot see
    (§16.6). One-directional: a declared name no route takes is harmless.
    """
    from pixlstash.authz.membership import SET_FILTER_QUERY_PARAMS
    from pixlstash.route_inventory import iter_api_query_params

    declared = set(SET_FILTER_QUERY_PARAMS)

    found: dict[str, set[str]] = {}
    for method, path, name in iter_api_query_params(built_app):
        if _SET_PARAM_RE.search(name):
            found.setdefault(name, set()).add(f"{method} {path}")

    # Anti-vacuity: the listing, stream, count, export, likeness groups and
    # more take `set_id`; finding it on only a couple of routes means the
    # enumeration broke, not that the routes changed.
    assert len(found.get("set_id", ())) >= 5, (
        "The query-parameter enumeration found `set_id` on "
        f"{sorted(found.get('set_id', ()))}. It is taken by more than a dozen "
        "routes, so pixlstash/route_inventory.py::iter_api_query_params has "
        "stopped seeing route parameters and this guardrail is proving nothing."
    )

    undeclared = {
        name: routes
        for name, routes in found.items()
        if name not in declared and name not in _NON_SET_FILTER_QUERY_PARAMS
    }
    assert not undeclared, (
        "Query parameter(s) name a picture set but are NOT in "
        "authz.membership.SET_FILTER_QUERY_PARAMS, so the authz gate will not "
        "refuse them for a set the token cannot see - a scoped token can use "
        "them as a set-membership oracle (§16.6).\n"
        "Fix: take the filter as set_id / set_ids, or add the spelling to "
        "SET_FILTER_QUERY_PARAMS; only if it is not a filter over the sets, add "
        "it to _NON_SET_FILTER_QUERY_PARAMS in this file WITH a reason.\n"
        + "\n".join(
            f"  {name}: {sorted(routes)}" for name, routes in sorted(undeclared.items())
        )
    )

    stale = set(_NON_SET_FILTER_QUERY_PARAMS) - set(found)
    assert not stale, (
        "Entr(y/ies) in _NON_SET_FILTER_QUERY_PARAMS no longer match any mounted "
        "route's query parameters. Prune them so the exemption list cannot rot "
        "into cover for a future parameter of the same name:\n"
        + "\n".join(f"  {name}" for name in sorted(stale))
    )


def test_query_parameter_enumeration_descends_nested_depends():
    """A filter parameter contributed by a nested ``Depends`` is still enumerated.

    ``test_project_filter_params_are_declared`` cannot prove this and says so: it
    only needs ``project_id`` found *somewhere*, and a dozen routes take it at top
    level, so the flattening could be a no-op and that assertion would still pass.
    No route in the tree contributes a project-ish parameter *only* via a nested
    dependency, so nothing else exercises the capability §16.6 advertises. This
    does, on a synthetic app, which is the only way to make the claim non-vacuous
    without adding a real route for the sake of a test.

    It is also the regression test for the flattening itself.
    ``pixlstash.route_inventory.flatten_dependant_fields`` is a local walk over
    ``Dependant``'s own fields precisely because the FastAPI helper it replaced
    (``get_flat_dependant``) was removed in 0.141 - and a walk that silently
    stopped descending would report *fewer* parameters, i.e. false coverage, with
    every other guardrail still green.
    """
    from fastapi import Depends, FastAPI, Query

    from pixlstash.route_inventory import iter_api_query_params

    def _two_levels_down(deep_project_id: str = Query(None)):
        return deep_project_id

    def _one_level_down(
        _deep=Depends(_two_levels_down),
        aliased: str = Query(None, alias="wire_project"),
    ):
        return aliased

    app = FastAPI()

    @app.get("/synthetic")
    def _handler(top_level: str = Query(None), _dep=Depends(_one_level_down)):
        return {}  # pragma: no cover - never called, only introspected

    found = {
        name
        for method, path, name in iter_api_query_params(app)
        if path == "/synthetic"
    }
    assert found == {"top_level", "wire_project", "deep_project_id"}, (
        "The query-parameter enumeration did not descend the whole Depends chain. "
        "It must yield the handler's own parameter, one contributed a level down "
        "(under its WIRE name, not the Python name), and one two levels down. "
        f"Got: {sorted(found)}. Fix flatten_dependant_fields in "
        "pixlstash/route_inventory.py - a partial walk reports false coverage."
    )


def test_project_references_outside_the_query_chokepoint(built_app):
    """The project-filter gate's boundary is acknowledged, not assumed (§16.6).

    ``enforce_project_filter_scope`` reads the query string only. A project named
    in a JSON body or form field is invisible to it, and the only thing keeping
    those routes safe today is that they are writes a READ-scoped token cannot
    reach. This is an acknowledgment inventory in the spirit of
    ``_KNOWN_WEBSOCKET_ROUTES``: it gates nothing, it just makes a new one
    impossible to add without someone looking at it.

    **Read the scope of each assertion; they are deliberately different.**

    1. Exact equality on **typed** bodies only (:data:`_PROJECT_REFS_IN_TYPED_BODY`).
       ``_iter_body_project_refs`` reads declared annotations, so this half is
       arithmetic over routes whose body has a declared shape, and nothing more.
       A body declared ``payload: dict = Body(...)`` declares no keys and
       contributes nothing - see assertion 3.
    2. **READ-reachability, over typed *and* known-opaque project routes.** This is
       the assertion that carries the actual safety argument: the paths yielded by
       the inventory are the same ``/api/v1/…`` strings ``READ_SAFE_POST_PATHS``
       holds and ``auth.py`` compares the routed path against, so a project
       body field becoming READ-reachable fails here.
    3. Every route with an **opaque** body that a READ token can reach is on a
       hand-vetted list. Nothing can enumerate a ``dict`` body's keys, so this does
       not claim to know what those handlers read; it claims only that the set of
       routes where the blind spot is *live* stays small and looked-at. Today it is
       one route.

    What none of this covers: which opaque-bodied WRITE routes take a project.
    :data:`_PROJECT_REFS_IN_OPAQUE_BODY` names the five found by reading the
    handlers, and that list cannot be machine-verified in either direction.
    """
    live = frozenset(_iter_body_project_refs(built_app))
    assert live == _PROJECT_REFS_IN_TYPED_BODY, (
        "The set of routes taking a project in a DECLARED (typed) request "
        "BODY/FORM field changed. These are outside enforce_project_filter_scope "
        "(§16.6): confirm the new route cannot be reached by a resource-scoped "
        "token (it must be a non-GET that is NOT in auth.READ_SAFE_POST_PATHS), "
        "then update _PROJECT_REFS_IN_TYPED_BODY and the §16.6 boundary list.\n"
        f"  added:   {sorted(live - _PROJECT_REFS_IN_TYPED_BODY)}\n"
        f"  removed: {sorted(_PROJECT_REFS_IN_TYPED_BODY - live)}"
    )

    from pixlstash.auth import READ_SAFE_POST_PATHS

    reachable = sorted(
        f"{method} {path}"
        for method, path, _field in live | _PROJECT_REFS_IN_OPAQUE_BODY
        if method in ("GET", "HEAD") or path in READ_SAFE_POST_PATHS
    )
    assert not reachable, (
        "A route taking a project in its body/form is reachable by a READ token "
        "(it is a GET, or it is exempted in auth.READ_SAFE_POST_PATHS). Nothing "
        "checks the payload half of the project filter, so a resource-scoped "
        "token can now use it as a membership oracle. Either narrow the project "
        "id in the handler against visible_project_ids, or keep the route out of "
        "READ_SAFE_POST_PATHS:\n" + "\n".join(f"  {entry}" for entry in reachable)
    )

    opaque_reachable = {
        (method, path)
        for method, path in _iter_opaque_body_routes(built_app)
        if method in ("GET", "HEAD") or path in READ_SAFE_POST_PATHS
    }
    unvetted = sorted(opaque_reachable - set(_READ_REACHABLE_OPAQUE_BODY_ROUTES))
    assert not unvetted, (
        "Route(s) with an OPAQUE body (dict/Any - no declared keys) are reachable "
        "by a READ token. Introspection cannot see what the handler reads out of "
        "such a payload, so the 'it is a write a READ token cannot reach' argument "
        "that covers every other body-borne project reference does not apply here "
        "(§16.6). Read the handler; if it names no project, add it to "
        "_READ_REACHABLE_OPAQUE_BODY_ROUTES in this file WITH what it actually "
        "reads and the date you checked. If it does name a project, it is a "
        "membership oracle for a resource-scoped token - narrow it against "
        "visible_project_ids or take the path out of READ_SAFE_POST_PATHS:\n"
        + "\n".join(f"  {method} {path}" for method, path in unvetted)
    )

    stale_vetted = sorted(set(_READ_REACHABLE_OPAQUE_BODY_ROUTES) - opaque_reachable)
    assert not stale_vetted, (
        "Entr(y/ies) in _READ_REACHABLE_OPAQUE_BODY_ROUTES no longer describe a "
        "READ-reachable opaque-bodied route. Prune them so the vetting note cannot "
        "rot into cover for a future route of the same name:\n"
        + "\n".join(f"  {method} {path}" for method, path in stale_vetted)
    )


# `Picture.metadata_fields()` is "every scalar column minus the large binaries"
# (`db_models/picture.py`), and six routes serialise its result to the wire
# through response models that all set `extra="allow"`, so nothing downstream
# filters it (§16.6). A column added to the `picture` table therefore joins those
# payloads with no code change and no failing test, which is how the scalar
# `project_id` reached a picture-scoped token that `GET /projects/{id}` 403s
# (#719). Pinning the membership does not decide whether a new column is safe to
# disclose; it forces the question to be asked once, by whoever adds it.
_PICTURE_METADATA_FIELDS = {
    "aesthetic_score",
    "anomaly_tag_uncertainty",
    "comfyui_loras",
    "comfyui_models",
    "comfyui_positive_prompt",
    "created_at",
    "deleted",
    "deleted_at",
    "description",
    "description_file",
    "description_file_mtime",
    # The owner's heart beside the score: a fact about this one picture, the
    # same class as `score`, naming nothing else.
    "favourite",
    "file_path",
    "format",
    "height",
    "id",
    "import_source_folder",
    "imported_at",
    "is_video",
    # v1.11 Phase 4b. When the layout engine should next ask whether this
    # picture's folder is still true, and NULL for every picture nobody has
    # just reassigned. A scheduling stamp about this one picture, saying
    # nothing about any other and nothing about its content, so a
    # picture-scoped token may see it.
    "layout_check_due_at",
    "metadata_hash",
    "original_file_name",
    # (#950) The picture's own EXIF orientation, 1-8. Carries no membership,
    # ownership or host information, and a token that may read this payload may
    # already fetch the file itself, which carries the very same tag.
    "orientation",
    "pending_character_id",
    "perceptual_hash",
    "pixel_sha",
    "project_id",
    # Whether the picture looks like its own prompt: a number derived from this
    # picture's pixels and its prompt column (already in this payload), naming
    # nothing else.
    "prompt_match",
    "reference_folder_id",
    # The manual workflow a run of which made the picture (`manual:<uuid>`):
    # an opaque hub workflow id, the same class as the two workflow hashes
    # below that already ride here. Every route that resolves one is
    # OWNER_ONLY, so a scoped token learns an id it cannot open.
    "run_workflow_id",
    # Which version of that workflow's document made it: a small integer
    # about the same opaque id, which a scoped token cannot open either.
    "run_workflow_version",
    "score",
    "size_bin_index",
    "size_bytes",
    "smart_score",
    "source_picture_id",
    "square_crop_side",
    "square_crop_x",
    "square_crop_y",
    "stack_id",
    "stack_position",
    "tag_uncertainty",
    "tags_file",
    "tags_file_mtime",
    "text_score",
    "thumbnail_height",
    "thumbnail_width",
    # A copy of ``deleted_at``, set while a picture whose file vanished waits in
    # the Scrapheap: a time, naming no membership, owner, host or path.
    "vanished_at",
    "width",
    # (B3) The workflow-library keys. Opaque content-addressed digests plus the
    # literal rule version ("v1"): no membership, no ownership, no host or path
    # information.
    #
    # `workflow_instance_hash` is the one that needed thinking about, because
    # the instance tier DOES cover the prompt. It is a digest, so it discloses
    # no text -- and the same payload already carries
    # `comfyui_positive_prompt` in the clear, so a holder who can read this can
    # read the prompt itself and has no use for a confirmable digest of it.
    # Narrowing the prompt column is the live question (§16.3), not this.
    #
    # The recipe they name is prompt-free by construction (library
    # plan §5 -- bucket P is nulled before hashing), so no prompt or caption is
    # in there. They are a correlation key -- two pictures sharing one hash
    # share a workflow -- but only across pictures the token can already see,
    # which is the same shape as `pixel_sha` and `perceptual_hash` above.
    #
    # The residual, stated rather than waved past: a digest is one-way but
    # *confirmable*, and what it covers includes model filenames, which in this
    # product are often authored (a character LoRA is named after its subject).
    # So a holder who can already read these payloads and who GUESSES a
    # filename can confirm the guess. That is strictly weaker than the same
    # holder reading `comfyui_models` in the very same payload, which states
    # those filenames outright, so pinning these three changes nothing about
    # that exposure -- it is `comfyui_models` that would have to be narrowed,
    # and §16.3 already has it open as the host-information question.
    "workflow_hash_version",
    "workflow_instance_hash",
    "workflow_structural_hash",
    "workflow_topology_hash",
}


def test_picture_metadata_fields_membership_is_pinned():
    """A new picture column cannot join the six serialised payloads unnoticed.

    Adding a column is fine. Adding one that carries membership, ownership or
    host information, and letting it ride into `GET /pictures/{id}/metadata`,
    `GET /pictures/{id}/{field}`, `GET /pictures/search`,
    `GET /pictures/likeness-groups`, `GET /picture_sets/{id}` and
    `GET /stacks/{stack_id}/pictures?fields=full` without narrowing it, is the
    #719 defect repeated. If the new column is safe for a scoped token, add it to
    the set below. If it is not, narrow it at those six sites the way
    `narrow_picture_project_ids` does.

    **Membership in the set below does NOT certify a column as safe.** The set is
    the *current* projection, pinned so a change is noticed; it is not a list of
    columns anyone has cleared. Three members are known disclosures to a scoped
    token, reproduced during the #719 review and deliberately left unnarrowed
    pending a decision, so nothing here should be read as their having been
    reviewed and passed:

    * ``pending_character_id`` - a character FK, while ``GET /characters/{id}``
      is ``CHARACTER_SCOPED`` and 403s the same token. Not transient: the dedup
      verdict and keep-cover-only services set it on pictures whose face
      extraction has already run, so it persists. Narrowing it needs a
      ``visible_character_ids`` ladder, which does not exist yet.
    * ``source_picture_id`` - points at a picture the token may not be granted
      (verified: that picture's own endpoints 403 the same token).
    * ``reference_folder_id`` - same shape, and additionally in ``grid_fields()``,
      so it rides every listing rather than only these six routes.

    ``import_source_folder``, ``pixel_sha``, ``original_file_name`` and the
    ComfyUI prompt columns are a separate host-information question (§16.3).
    """
    from pixlstash.db_models import Picture

    actual = set(Picture.metadata_fields())
    # Anti-vacuity: an empty projection would make both assertions below pass
    # while pinning nothing at all.
    assert len(actual) > 20, (
        f"Picture.metadata_fields() returned {len(actual)} fields; the pin is "
        f"vacuous if the projection collapses"
    )

    added = sorted(actual - _PICTURE_METADATA_FIELDS)
    assert not added, (
        "New picture column(s) now ride every payload built from "
        "Picture.metadata_fields(), including the six routes that serialise it "
        'raw through an `extra="allow"` response model (§16.6). Decide whether '
        "a picture-, set- or project-scoped token may learn each one. If yes, "
        "add it here. If no, narrow it at those six sites the way "
        "narrow_picture_project_ids does for project_id (#719):\n"
        + "\n".join(f"  {name}" for name in added)
    )

    removed = sorted(_PICTURE_METADATA_FIELDS - actual)
    assert not removed, (
        "Picture column(s) disappeared from metadata_fields(), so this pin now "
        "describes a projection that no longer exists. Prune them, and check the "
        "six serialisation sites still return what their consumers expect:\n"
        + "\n".join(f"  {name}" for name in removed)
    )


def test_matched_route_path_is_prefix_stripped(built_app):
    """Lock in the Phase-1 gate-keying fact: scope['route'].path is UNPREFIXED.

    OBSERVATION-ONLY (no authz code). Under the installed FastAPI, the effective
    (prefixed) path from the inventory, e.g. /api/v1/pictures/{id}/metadata, is
    NOT the same string as the underlying route object's own path
    (/pictures/{id}/metadata) - the one exposed at request time via
    request.scope['route'].path. They differ on the vast majority of routes.
    Phase 1's gate must therefore key on route-object IDENTITY, not on the
    prefixed template string, or it would fail to match (fail-open) every
    included route. This test documents and pins that fact so nobody keys the
    gate on the wrong path by reflex. See the principal-engineer decision memo.
    """
    from fastapi.routing import iter_route_contexts

    diverging = 0
    checked = 0
    for ctx in iter_route_contexts(built_app.routes):
        own_path = getattr(ctx.original_route, "path", None)
        if not (ctx.methods and own_path and ctx.path):
            continue
        if ctx.path.startswith("/api/v1/"):
            checked += 1
            if ctx.path != own_path:
                diverging += 1

    assert checked > 0, "expected to inspect at least one /api/v1 route"
    assert diverging > 0, (
        "Expected the effective (prefixed) path to differ from the route "
        "object's own path for included routes - if they now match, FastAPI's "
        "inclusion model changed and the Phase-1 gate-keying assumption "
        "(key by route identity, not prefixed path) must be re-verified."
    )


# ---------------------------------------------------------------------------
# Guardrail 9: The authz gate is deny-by-default (Phase 1 Step 1)
#
# Step 6 (2026-07-21) flipped the SHIPPED default to ENFORCING
# (AUTHZ_GATE_ENFORCING=True): at runtime an undeclared route is a hard 403 and a
# boot failure. Report-only remains reachable as the one-line rollback (flip the
# constant back to False), and is still proven below via an explicitly
# enforcing=False gate. The fail-closed machinery is CSO acceptance criterion (b):
# an undeclared route must 403 at request time AND boot-fail at startup when the
# flag is enforcing. Correct route-identity keying (criterion a) is necessary but
# NOT sufficient for fail-closed; these decoy tests are the load-bearing proof.
# See the backend refactor plan §3.5 and docs/backend_architecture.md §16.2.
#
# Criterion (c) - SCOPED_LIST / body_ids list-and-batch filtering - is Step 4
# work and is deliberately absent here; nothing below implies the gate covers it.
# ---------------------------------------------------------------------------

# The decoy router is mounted under this prefix, so effective paths are stable
# and the declaring registry can be built statically (no chicken-and-egg with the
# app build). The route object's OWN path is the unprefixed suffix - proving that
# identity keying, not path-string keying, is what matches at request time.
#
# NB: the prefix lives under /api/v1 on purpose - tests/conftest.py globally
# rewrites any TestClient path that does not already start with /api/v1 (adding
# the prefix), so a decoy under a different root would 404 before reaching the
# gate. The route object's OWN path is still the prefix-stripped suffix
# (/declared), preserving the identity-vs-string-keying divergence this exercises.
_DECOY_PREFIX = "/api/v1/authz-decoy-test"
_DECOY_ROUTE_SUFFIX = "/declared"
_DECOY_DECLARED_PATH = f"{_DECOY_PREFIX}/declared"
_DECOY_UNDECLARED_PATH = f"{_DECOY_PREFIX}/undeclared"


def _build_decoy_app(gate):
    """Build a minimal app whose included router carries the gate dependency."""
    from fastapi import APIRouter, Depends, FastAPI

    router = APIRouter()

    @router.get("/declared")
    async def _declared():
        return {"ok": "declared"}

    @router.get("/undeclared")
    async def _undeclared():
        return {"ok": "undeclared"}

    app = FastAPI()
    app.include_router(router, prefix=_DECOY_PREFIX, dependencies=[Depends(gate)])
    return app


def _declared_only_registry():
    """A registry declaring exactly the 'declared' decoy route (the rest a miss)."""
    from pixlstash.authz.policy import AccessPolicy, RoutePolicy

    return {
        ("GET", _DECOY_DECLARED_PATH): RoutePolicy(
            AccessPolicy.PUBLIC, justification="decoy declared route (test)"
        )
    }


def test_authz_gate_denies_undeclared_route_when_enforcing():
    """CSO (b) runtime half: with the flag enforcing, a miss is a hard 403 and a
    declared route (matched by route-object identity) still passes (200)."""
    from starlette.testclient import TestClient

    from pixlstash.authz.gate import AuthzGate

    gate = AuthzGate(registry=_declared_only_registry(), enforcing=True)
    app = _build_decoy_app(gate)
    # Build the id-keyed map WITHOUT the enforcing boot check (that is tested
    # separately below); resolve_routes never raises.
    gate.resolve_routes(app)

    client = TestClient(app)
    declared = client.get(_DECOY_DECLARED_PATH)
    undeclared = client.get(_DECOY_UNDECLARED_PATH)

    assert declared.status_code == 200, (
        "a DECLARED route must pass the enforcing gate (over-blocking is a "
        f"regression); got {declared.status_code}"
    )
    assert undeclared.status_code == 403, (
        "an UNDECLARED route must be denied 403 by the enforcing gate "
        f"(deny-by-default); got {undeclared.status_code}"
    )


def test_authz_startup_boot_fails_on_undeclared_route_when_enforcing():
    """CSO (b) startup half: with the flag enforcing, enforce_startup aborts boot
    when any mounted route is undeclared."""
    from pixlstash.authz.gate import AuthzGate

    gate = AuthzGate(registry=_declared_only_registry(), enforcing=True)
    app = _build_decoy_app(
        gate
    )  # mounts the undeclared decoy alongside the declared one

    with pytest.raises(RuntimeError, match="coverage matrix is incomplete"):
        gate.enforce_startup(app)


def test_authz_gate_report_only_denies_nothing():
    """Report-only mode (the one-line rollback, plan §6) denies nothing: an
    explicitly report-only gate with an empty registry lets every route through and
    boot proceeds even though every route is a miss.

    Step 6 (2026-07-21) flipped the SHIPPED default to enforcing, so
    ``AUTHZ_GATE_ENFORCING`` is now True; report-only is no longer the default but
    remains available as the single-boolean rollback (flip the constant back to
    False to restore this behaviour everywhere)."""
    from starlette.testclient import TestClient

    from pixlstash.authz.gate import AUTHZ_GATE_ENFORCING, AuthzGate

    assert AUTHZ_GATE_ENFORCING is True, (
        "Step 6 ships the gate ENFORCING; AUTHZ_GATE_ENFORCING must default to "
        "True. Report-only stays reachable as the one-line rollback (flip the "
        "constant back to False), which this test exercises via enforcing=False."
    )

    gate = AuthzGate(registry={}, enforcing=False)
    app = _build_decoy_app(gate)
    gate.enforce_startup(app)  # report-only: logs the backlog, must NOT raise

    client = TestClient(app)
    # Every route is undeclared, but report-only denies nothing.
    assert client.get(_DECOY_DECLARED_PATH).status_code == 200
    assert client.get(_DECOY_UNDECLARED_PATH).status_code == 200


def test_authz_gate_keys_by_request_time_route_identity():
    """CSO (a): request-time scope['route'] IS the enumerated route object, so
    id() keying matches - even though the effective (prefixed) path differs from
    the route object's own (prefix-stripped) path, which is why string keying
    would fail open. Proven end-to-end: a route declared under its EFFECTIVE path
    is matched at request time via identity and passes the enforcing gate."""
    from starlette.testclient import TestClient

    from pixlstash.authz.gate import AuthzGate
    from pixlstash.route_inventory import iter_api_route_contexts

    gate = AuthzGate(registry=_declared_only_registry(), enforcing=True)
    app = _build_decoy_app(gate)

    # The declaration is keyed by the EFFECTIVE (prefixed) path; the route
    # object's own path is the UNPREFIXED suffix - string keying on scope['route']
    # .path would miss it, identity keying does not.
    ctxs = {path: route for _method, path, route in iter_api_route_contexts(app)}
    assert _DECOY_DECLARED_PATH in ctxs
    assert ctxs[_DECOY_DECLARED_PATH].path == _DECOY_ROUTE_SUFFIX, (
        "the route object's own path must be prefix-stripped (identity keying is "
        "required); if this now equals the effective path, re-verify the gate."
    )

    gate.resolve_routes(app)
    client = TestClient(app)
    assert client.get(_DECOY_DECLARED_PATH).status_code == 200, (
        "identity keying must match the declared route at request time"
    )
    assert client.get(_DECOY_UNDECLARED_PATH).status_code == 403


# ---------------------------------------------------------------------------
# Dependency pin consistency
# ---------------------------------------------------------------------------
# CI installs with ``pip install .[test,dev]`` on a fresh runner, which resolves
# every pyproject specifier to the newest compatible release. It therefore NEVER
# exercises the pinned set in requirements.txt, and cannot notice when a pin sits
# below the floor the code actually needs.
#
# That is not hypothetical: requirements.txt pinned ``fastapi==0.135.1`` while
# pixlstash/route_inventory.py required ``iter_route_contexts`` (added in
# 0.138.0). CI was green throughout; every workstation installed from
# requirements.txt failed to start the server at all.


# macOS 14, the one system with dependency lines of its own (OpenCV). Everything
# not named here keeps the value of the machine that runs the test.
_MACOS_14 = {
    "sys_platform": "darwin",
    "platform_version": "Darwin Kernel Version 23.6.0: root:xnu-10063~1/RELEASE_ARM64",
}


def _parse_requirements_pins(environment: dict | None = None) -> dict:
    """``{canonical name: pinned version}`` for every ``==`` line.

    Args:
        environment: Marker values that differ from this machine's. A line whose
            marker does not match is left out, as pip leaves it out.
    """
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    pins = {}
    text = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "==" not in line:
            continue
        req = Requirement(line)
        if req.marker is None or req.marker.evaluate(environment):
            (pin,) = req.specifier
            pins[canonicalize_name(req.name)] = pin.version
    return pins


def _parse_pyproject_specifiers(environment: dict | None = None) -> dict:
    """``{canonical name: SpecifierSet}`` for every runtime dependency."""
    import tomli
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    data = tomli.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    specs = {}
    for entry in data["project"]["dependencies"]:
        req = Requirement(entry)
        if req.marker is None or req.marker.evaluate(environment):
            specs[canonicalize_name(req.name)] = req.specifier
    return specs


@pytest.mark.parametrize("environment", [None, _MACOS_14], ids=["here", "macos-14"])
def test_requirements_pins_satisfy_pyproject_specifiers(environment):
    """Every pinned version must satisfy pyproject's declared range.

    Both files are hand-maintained, so they drift. When they drift *downward*
    the failure lands on a developer's machine at import time, long after CI
    said the branch was fine.
    """
    pins = _parse_requirements_pins(environment)
    specs = _parse_pyproject_specifiers(environment)

    violations = []
    for name, pinned in sorted(pins.items()):
        specifier = specs.get(name)
        if specifier is None:
            continue  # test-only or transitive pin; pyproject makes no claim.
        if not specifier.contains(pinned, prereleases=True):
            violations.append(
                f"{name}: requirements.txt pins {pinned}, pyproject requires {specifier}"
            )

    assert not violations, (
        "requirements.txt pins conflict with pyproject.toml:\n  "
        + "\n  ".join(violations)
    )


@pytest.mark.parametrize(
    ("platform_version", "has_fixed_wheel"),
    [
        ("#1 SMP PREEMPT_DYNAMIC Fri Dec 5 2026", True),
        ("10.0.26100", True),
        ("Darwin Kernel Version 24.6.0: root:xnu-11417~1/RELEASE_ARM64", True),
        ("Darwin Kernel Version 25.0.0: root:xnu-12377~1/RELEASE_ARM64", True),
        (_MACOS_14["platform_version"], False),
    ],
    ids=["linux", "windows", "macos-15", "macos-26", "macos-14"],
)
def test_opencv_floor_carries_the_fixed_ffmpeg(platform_version, has_fixed_wheel):
    """An upgrade must replace an OpenCV whose FFmpeg has CVE-2026-8461.

    pip leaves a dependency alone while it satisfies the range, so only the
    floor moves an existing install to a fixed wheel. macOS 14 has no fixed
    wheel: a floor it cannot meet would end its installs instead.
    """
    specifier = _parse_pyproject_specifiers({"platform_version": platform_version})[
        "opencv-python"
    ]

    assert specifier.contains("5.1.0.95")
    # The last release before the fix, which still has a wheel for macOS 14.
    assert specifier.contains("5.0.0.93") is not has_fixed_wheel


def test_fastapi_floor_covers_route_inventory_dependency():
    """The declared FastAPI floor must include ``iter_route_contexts``.

    Pinned explicitly because the requirement is invisible in the specifier
    itself: nothing about ``fastapi>=0.138.0`` says why, and a future tidy-up
    that "relaxes" it would silently break startup for anyone who resolves
    lower. See pixlstash/route_inventory.py.
    """
    from packaging.version import Version

    specs = _parse_pyproject_specifiers()
    floors = [
        Version(spec.version)
        for spec in specs["fastapi"]
        if spec.operator in (">=", "==", "~=")
    ]
    assert floors, "fastapi must declare a lower bound in pyproject.toml"
    assert min(floors) >= Version("0.138.0"), (
        "fastapi.routing.iter_route_contexts (required by "
        "pixlstash/route_inventory.py) first appears in 0.138.0"
    )


# ---------------------------------------------------------------------------
# Guardrail: every SQLite engine comes from create_configured_engine (#651/#709)
# ---------------------------------------------------------------------------
# The §13 connection settings arrive in two halves: ``connect_args={"timeout":
# SQLITE_BUSY_TIMEOUT_S}`` and the ``connect`` listener that sets the PRAGMAs
# and registers the custom SQL functions. A call site that builds its own
# engine gets neither and silently runs on SQLite's defaults: a 5 s busy
# timeout, a 2 MiB page cache, a rollback journal and foreign keys OFF. That
# has been a real bug twice (#651, #709).
#
# This is AST-based and recursive on purpose. The first version of this
# guardrail was a non-recursive text grep over one package directory, and every
# one of the shapes in _ENGINE_GUARDRAIL_ESCAPES walked straight past it.

# SQLAlchemy / SQLModel entry points that construct an Engine.
_ENGINE_FACTORIES = ("create_engine", "engine_from_config")

# Repo-relative path -> why that file is allowed to build its own engine.
# Every entry is a deliberate architectural exception, and
# ``test_engine_factory_allowlist_has_no_dead_entries`` keeps the list honest.
_ENGINE_FACTORY_ALLOWLIST = {
    "pixlstash/database.py": (
        "Defines create_configured_engine itself. This is the single sanctioned "
        "create_engine call that every other call site routes through."
    ),
    "pixlstash/migrations/env.py": (
        "Alembic owns its own connection. It builds an engine with "
        "engine_from_config from alembic.ini and runs migrations with foreign "
        "keys OFF, and its render_as_batch=True table recreation (copy into a "
        "new table, drop, rename) would be hazardous with FK enforcement on. "
        "Deliberately not routed through create_configured_engine."
    ),
    "pixlstash/hub/engine.py": (
        "The hub is the cross-library registry, not a vault, and its engine is "
        "configured explicitly rather than left on SQLite's defaults (WAL, "
        "synchronous=NORMAL, foreign_keys=ON in _configure_connection). It "
        "deviates on purpose in three ways create_configured_engine cannot "
        "express: HUB_BUSY_TIMEOUT_S is 5 s rather than the vault's 30 s "
        "because hub writes are tiny registry updates contended across "
        "processes; the vault's custom SQL functions (levenshtein, "
        "cosine_similarity, character_face_likeness) are meaningless against "
        "the hub schema; and the vault's 16 MiB per-connection page cache "
        "would be paid on every pooled hub connection for a database that "
        "holds a handful of rows."
    ),
}


def _engine_factory_offenders(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, snippet)`` for every engine construction in *source*.

    Detects, in addition to a plain ``create_engine(...)`` call:

    - an aliased import (``from sqlmodel import create_engine as _ce``) and any
      later use of that alias, including binding it to another name first;
    - a qualified call (``sa.create_engine(...)``);
    - a dynamic lookup (``getattr(sa, "create_engine")(...)``).

    Args:
        source: Python source text of a single module.

    Returns:
        Sorted ``(lineno, stripped source line)`` pairs, one per offending
        line.
    """
    tree = ast.parse(source)

    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _ENGINE_FACTORIES:
                    aliases.add(alias.asname or alias.name)

    lines = source.splitlines()
    hits: dict[int, str] = {}

    def _record(node) -> None:
        lineno = getattr(node, "lineno", 0)
        snippet = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
        hits.setdefault(lineno, snippet)

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in aliases:
            _record(node)
        elif isinstance(node, ast.Attribute) and node.attr in _ENGINE_FACTORIES:
            _record(node)
        elif isinstance(node, ast.Constant) and node.value in _ENGINE_FACTORIES:
            _record(node)

    return sorted(hits.items())


def _scan_for_engine_factories(root: Path, base: Path) -> dict[str, list]:
    """Walk *root* recursively and map each offending module to its hits.

    Args:
        root: Directory tree to scan.
        base: Directory the reported keys are made relative to.

    Returns:
        ``{posix relative path: [(lineno, snippet), ...]}`` for modules that
        build an engine of their own.
    """
    found: dict[str, list] = {}
    for path in sorted(root.rglob("*.py")):
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            pytest.fail(f"could not read {path}: {exc}")
        try:
            hits = _engine_factory_offenders(source)
        except SyntaxError as exc:
            pytest.fail(f"could not parse {path}: {exc}")
        if hits:
            found[path.relative_to(base).as_posix()] = hits
    return found


def test_no_engine_is_built_outside_create_configured_engine():
    """Arithmetic completeness: nothing under ``pixlstash/`` builds its own engine.

    Scoped to the whole package, not one directory. A bare engine planted in
    ``services/snapshot_service.py`` left the previous, restore-package-only
    version of this guardrail entirely green.
    """
    found = _scan_for_engine_factories(PIXLSTASH_DIR, REPO_ROOT)

    offenders = []
    for rel, hits in sorted(found.items()):
        if rel in _ENGINE_FACTORY_ALLOWLIST:
            continue
        for lineno, snippet in hits:
            offenders.append(f"  {rel}:{lineno}: {snippet}")

    assert not offenders, (
        "SQLite engines must be built by pixlstash.database.create_configured_engine "
        "(docs/backend_architecture.md §13). A bare engine gets neither the busy "
        "timeout (connect_args) nor the PRAGMAs and custom SQL functions (the "
        "connect listener), so it silently runs on SQLite's defaults: 5 s busy "
        "timeout, 2 MiB page cache, rollback journal, foreign keys OFF (#651, "
        "#709).\n\nOffending call sites:\n"
        + "\n".join(offenders)
        + "\n\nFix: call create_configured_engine(path), or "
        "services/restore/schema_upgrade.snapshot_engine(path) for a snapshot "
        "file. If a call site genuinely must own its engine, add its repo-relative "
        "path to _ENGINE_FACTORY_ALLOWLIST in this file together with the reason."
    )


def test_engine_factory_allowlist_has_no_dead_entries():
    """An allowlist entry that no longer names a real engine build is a lie.

    A stale entry would silently re-permit the file the day someone puts an
    unconfigured engine back into it.
    """
    found = _scan_for_engine_factories(PIXLSTASH_DIR, REPO_ROOT)
    stale = sorted(set(_ENGINE_FACTORY_ALLOWLIST) - set(found))
    assert not stale, (
        "these _ENGINE_FACTORY_ALLOWLIST entries no longer build an engine and "
        "must be removed from the allowlist:\n  " + "\n  ".join(stale)
    )


# Every shape that escaped the original text-grep guardrail, plus the ones a
# naive AST check would still miss. Each is planted in a throwaway tree below
# and must be caught.
_ENGINE_GUARDRAIL_ESCAPES = {
    "aliased import": (
        "from sqlmodel import create_engine as _ce\n\nE = _ce('sqlite:///x.db')\n"
    ),
    "qualified call": (
        "import sqlalchemy as sa\n\nE = sa.create_engine('sqlite:///x.db')\n"
    ),
    "dynamic lookup": (
        "import sqlalchemy as sa\n\nE = getattr(sa, 'create_engine')('sqlite:///x.db')\n"
    ),
    "indirect binding": (
        "from sqlalchemy import create_engine\n\n"
        "_factory = create_engine\nE = _factory('sqlite:///x.db')\n"
    ),
    "alembic style": (
        "from sqlalchemy import engine_from_config\n\nE = engine_from_config({})\n"
    ),
    "plain call": (
        "from sqlmodel import create_engine\n\nE = create_engine('sqlite:///x.db')\n"
    ),
}


@pytest.mark.parametrize("shape", sorted(_ENGINE_GUARDRAIL_ESCAPES))
def test_engine_guardrail_detects_every_known_escape_shape(shape, tmp_path):
    """The guardrail's own regression test.

    Each shape is planted inside a **nested subpackage**, which also pins the
    recursion: the previous ``os.listdir`` version never descended, so a new
    subpackage under ``services/restore/`` was a free pass.
    """
    nested = tmp_path / "pkg" / "sub" / "deeper"
    nested.mkdir(parents=True)
    (nested / "sneaky.py").write_text(_ENGINE_GUARDRAIL_ESCAPES[shape])

    found = _scan_for_engine_factories(tmp_path, tmp_path)
    assert "pkg/sub/deeper/sneaky.py" in found, (
        f"the {shape!r} escape shape was not detected: {found}"
    )


def test_engine_guardrail_does_not_flag_the_configured_helpers(tmp_path):
    """Over-blocking is its own regression: the sanctioned calls must pass."""
    (tmp_path / "ok.py").write_text(
        "from pixlstash.database import create_configured_engine\n"
        "from .schema_upgrade import snapshot_engine\n\n"
        "E = create_configured_engine('/tmp/x.db')\n"
        "S = snapshot_engine('/tmp/y.sqlite')\n"
    )
    assert _scan_for_engine_factories(tmp_path, tmp_path) == {}


# ---------------------------------------------------------------------------
# Guardrail: an ordered select reduced to one row carries a LIMIT
# ---------------------------------------------------------------------------
# ``Result.first()`` and ``Result.scalar()`` add no LIMIT to the SQL; they keep
# the first row and discard the rest. An ORM result without ``yield_per`` is
# buffered, so ``session.exec(select(Model).order_by(...)).first()`` fetches
# and hydrates every matching row to return one. ``.limit(1)`` makes SQLite
# stop after the first row. (The legacy ``Query.first()`` adds the LIMIT by
# itself and is not a ``select``, so it is out of scope here.)
#
# Shapes followed: an inline chain, a statement bound to a local name and
# refined later (``stmt = stmt.order_by(...)``), a chain that starts from such
# a name, a name bound in an enclosing function, and a conditional expression
# in the executed call (``session.exec(a if c else b)``).
# Bindings are flow-insensitive per function: a name counts as limited when any
# assignment to it in that function adds ``.limit``. The scan is a syntactic,
# per-function tripwire for the shapes above, not a proof that every ordered
# one-row read is limited. Shapes it does not follow, and so lets through:
#
# - a ``.limit`` added on only some paths (``if c: stmt = stmt.limit(1)``), or
#   added after the execution: it counts as present;
# - a conditional expression bound to a name (``stmt = a if c else b``);
# - a ``Result`` stored in a name and reduced in a later statement;
# - ``.limit(None)`` after ``.limit(1)``;
# - a statement built in another function, passed in as a parameter, or stored
#   on an attribute.

_ROW_REDUCERS = ("first", "scalar")
# Result adapters that sit between the execute call and the reducer.
_RESULT_ADAPTERS = ("scalars", "mappings", "unique", "tuples")
_STATEMENT_EXECUTORS = ("exec", "execute", "scalars")
_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _own_scope_nodes(scope) -> list:
    """Return the nodes of *scope*, stopping at (but including) nested scopes."""
    nodes = []
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        nodes.append(node)
        if not isinstance(node, _SCOPE_NODES):
            stack.extend(ast.iter_child_nodes(node))
    return nodes


def _statement_methods(node, env: dict) -> set:
    """Return the call names along a statement chain, plus its bound base's."""
    names = set()
    while isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute):
            names.add(func.attr)
            node = func.value
            continue
        if isinstance(func, ast.Name):
            names.add(func.id)
        return names
    if isinstance(node, ast.Name):
        names |= env.get(node.id, set())
    return names


def _statements_reduced_to_one_row(call: ast.Call) -> list:
    """Return the statement expressions *call* executes and reduces to one row."""
    func = call.func
    if not isinstance(func, ast.Attribute):
        return []
    if func.attr == "scalar" and call.args:
        # Session.scalar(stmt)
        return [call.args[0]]
    if func.attr not in _ROW_REDUCERS:
        return []
    result = func.value
    while (
        isinstance(result, ast.Call)
        and isinstance(result.func, ast.Attribute)
        and result.func.attr in _RESULT_ADAPTERS
        and not result.args
    ):
        result = result.func.value
    if (
        isinstance(result, ast.Call)
        and isinstance(result.func, ast.Attribute)
        and result.func.attr in _STATEMENT_EXECUTORS
        and result.args
    ):
        return [result.args[0]]
    return []


def _ordered_single_row_offenders(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, snippet)`` for each ordered select reduced without LIMIT.

    Args:
        source: Python source text of a single module.

    Returns:
        Sorted ``(lineno, stripped source line)`` pairs, one per offending
        reducer call.
    """
    tree = ast.parse(source)
    lines = source.splitlines()
    hits: dict[int, str] = {}

    def _visit(scope, outer_env: dict) -> None:
        nodes = _own_scope_nodes(scope)
        assigns = sorted(
            (
                node
                for node in nodes
                if isinstance(node, (ast.Assign, ast.AnnAssign))
                and node.value is not None
            ),
            key=lambda node: (node.lineno, node.col_offset),
        )
        bindings = []
        for node in assigns:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name):
                bindings.append((targets[0].id, node.value))
        own_names = {name for name, _ in bindings}
        env = {k: v for k, v in outer_env.items() if k not in own_names}
        for name, value in bindings:
            methods = _statement_methods(value, env)
            if "select" in methods:
                env[name] = env.get(name, set()) | methods

        for node in nodes:
            if isinstance(node, _SCOPE_NODES):
                _visit(node, env)
                continue
            if not isinstance(node, ast.Call):
                continue
            pending = _statements_reduced_to_one_row(node)
            while pending:
                statement = pending.pop()
                if isinstance(statement, ast.IfExp):
                    pending.extend((statement.body, statement.orelse))
                    continue
                methods = _statement_methods(statement, env)
                if {"select", "order_by"} <= methods and "limit" not in methods:
                    lineno = node.lineno
                    hits.setdefault(lineno, lines[lineno - 1].strip())

    _visit(tree, {})
    return sorted(hits.items())


def _scan_for_unlimited_ordered_reads(root: Path, base: Path) -> dict[str, list]:
    """Walk *root* recursively and map each offending module to its hits.

    Args:
        root: Directory tree to scan.
        base: Directory the reported keys are made relative to.

    Returns:
        ``{posix relative path: [(lineno, snippet), ...]}``.
    """
    found: dict[str, list] = {}
    for path in sorted(root.rglob("*.py")):
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            pytest.fail(f"could not read {path}: {exc}")
        try:
            hits = _ordered_single_row_offenders(source)
        except SyntaxError as exc:
            pytest.fail(f"could not parse {path}: {exc}")
        if hits:
            found[path.relative_to(base).as_posix()] = hits
    return found


def test_no_ordered_select_is_reduced_to_one_row_without_a_limit():
    """No ordered select in a followed shape is reduced to one row without a limit.

    Every module under ``pixlstash/`` is scanned. The scan is a syntactic,
    per-function tripwire, not a proof: the comment above this section lists
    the shapes it follows and the ones it lets through.
    """
    found = _scan_for_unlimited_ordered_reads(PIXLSTASH_DIR, REPO_ROOT)
    offenders = [
        f"  {rel}:{lineno}: {snippet}"
        for rel, hits in sorted(found.items())
        for lineno, snippet in hits
    ]
    assert not offenders, (
        "An ordered select reduced with .first()/.scalar() must carry .limit(1). "
        "Result.first() adds no LIMIT, so SQLite returns every matching row and "
        "the ORM hydrates all of them to keep one.\n\nOffending call sites:\n"
        + "\n".join(offenders)
        + "\n\nFix: add .limit(1) to the statement before executing it."
    )


_UNLIMITED_ORDERED_READ_SHAPES = {
    "inline chain": (
        "def f(session):\n"
        "    return session.exec(\n"
        "        select(Op).where(Op.status == 'a').order_by(Op.id.desc())\n"
        "    ).first()\n"
    ),
    "bound statement": (
        "def f(session):\n"
        "    stmt = select(Op).order_by(Op.id.desc())\n"
        "    return session.exec(stmt).first()\n"
    ),
    "refined statement": (
        "def f(session, flag):\n"
        "    stmt = select(Op)\n"
        "    if flag:\n"
        "        stmt = stmt.where(Op.flag.is_(True))\n"
        "    stmt = stmt.order_by(Op.id)\n"
        "    return session.exec(stmt).first()\n"
    ),
    "chain from a bound base": (
        "def f(session):\n"
        "    base = select(Face, Pic).join(Pic, Face.pic_id == Pic.id)\n"
        "    return session.exec(base.order_by(Pic.score.desc())).first()\n"
    ),
    "closure over an enclosing statement": (
        "def f(db):\n"
        "    stmt = select(Op).order_by(Op.id)\n"
        "    return db.run_task(lambda session: session.exec(stmt).first())\n"
    ),
    "result scalar": (
        "def f(session):\n"
        "    return session.exec(select(Op.id).order_by(Op.id.desc())).scalar()\n"
    ),
    "session scalar": (
        "def f(session):\n"
        "    return session.scalar(select(Op.id).order_by(Op.id.desc()))\n"
    ),
    "scalars first": (
        "def f(session):\n"
        "    return session.scalars(select(Op).order_by(Op.id)).first()\n"
    ),
    "execute then scalars": (
        "def f(session):\n"
        "    return session.execute(select(Op).order_by(Op.id)).scalars().first()\n"
    ),
    "conditional statement": (
        "def f(session, wanted):\n"
        "    return session.exec(\n"
        "        select(Op).where(Op.id.in_(wanted)) if wanted\n"
        "        else select(Op).order_by(Op.id)\n"
        "    ).first()\n"
    ),
    "module-level qualified select": (
        "import sqlmodel\n\n"
        "ROW = SESSION.exec(sqlmodel.select(Op).order_by(Op.id)).first()\n"
    ),
}


@pytest.mark.parametrize("shape", sorted(_UNLIMITED_ORDERED_READ_SHAPES))
def test_unlimited_ordered_read_guardrail_detects_every_shape(shape, tmp_path):
    """The guardrail's own regression test, planted in a nested subpackage."""
    nested = tmp_path / "pkg" / "sub" / "deeper"
    nested.mkdir(parents=True)
    (nested / "reads.py").write_text(_UNLIMITED_ORDERED_READ_SHAPES[shape])

    found = _scan_for_unlimited_ordered_reads(tmp_path, tmp_path)
    assert "pkg/sub/deeper/reads.py" in found, (
        f"the {shape!r} shape was not detected: {found}"
    )


def test_unlimited_ordered_read_guardrail_does_not_flag_bounded_or_multi_row_reads(
    tmp_path,
):
    """Over-blocking is its own regression: limited, unordered and list reads pass."""
    (tmp_path / "ok.py").write_text(
        "def limited(session):\n"
        "    return session.exec(select(Op).order_by(Op.id).limit(1)).first()\n"
        "\n\n"
        "def limited_later(session):\n"
        "    stmt = select(Op).order_by(Op.id)\n"
        "    stmt = stmt.limit(1)\n"
        "    return session.exec(stmt).first()\n"
        "\n\n"
        "def unordered(session, op_id):\n"
        "    return session.exec(select(Op).where(Op.id == op_id)).first()\n"
        "\n\n"
        "def every_row(session):\n"
        "    return session.exec(select(Op).order_by(Op.id)).all()\n"
        "\n\n"
        "def legacy_query(session):\n"
        "    return session.query(Op).order_by(Op.id).first()\n"
        "\n\n"
        "def outer(session):\n"
        "    query = select(Op).order_by(Op.id)\n"
        "    rows = session.exec(query).all()\n"
        "\n"
        "    def inner(name):\n"
        "        query = select(Op).where(Op.name == name)\n"
        "        return session.exec(query).first()\n"
        "\n"
        "    return rows, inner\n"
    )
    assert _scan_for_unlimited_ordered_reads(tmp_path, tmp_path) == {}


# ---------------------------------------------------------------------------
# Guardrail: the ML stack must not be imported on the server's import path
# ---------------------------------------------------------------------------
#
# `torch` and friends cost ~2.8 s to import, against 0.29 s for the whole web
# stack. Because tests/conftest.py imports Server, a single module-scope
# `import torch` anywhere on that path makes EVERY test process pay for it
# before running one assertion (measured: 4.17 s -> 1.38 s for a targeted run
# once the ML imports were made function-local). See backend_architecture §3,
# "ML import discipline". This guardrail is what stops that regressing.

_ML_MODULES = (
    "torch",
    "torchvision",
    "transformers",
    "sentence_transformers",
    "open_clip",
    "insightface",
    "onnxruntime",
)

_ML_PROBE = (
    "import sys, json\n"
    "__import__({target!r})\n"
    "print(json.dumps([m for m in {names!r} if m in sys.modules]))\n"
)


def _ml_modules_loaded_by(target: str) -> list[str]:
    """Import *target* in a FRESH interpreter, return which ML libs it pulled.

    A subprocess is mandatory: by the time this test runs, some earlier test in
    the same session has almost certainly imported torch already, so an
    in-process check would be meaningless.
    """
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "-c", _ML_PROBE.format(target=target, names=_ML_MODULES)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=300,
    )
    assert proc.returncode == 0, (
        f"probe failed to import {target!r}:\n{proc.stdout}\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    "target",
    ["pixlstash.services.dedup_tier_service", "pixlstash.utils.service.export_utils"],
)
def test_dedup_and_export_utils_import_first_in_a_fresh_interpreter(target):
    """Either module imported first must load: the dedup service reaches
    ``pixlstash.utils.service`` through the set-lock service, so a module-level
    import of the dedup service in ``export_utils`` is a cycle that only shows
    when the dedup service is imported first (the e2e dedup seeder does)."""
    _ml_modules_loaded_by(target)


def test_server_import_pulls_no_ml_libraries():
    """Importing the server must not drag in torch/onnxruntime/etc."""
    loaded = _ml_modules_loaded_by("pixlstash.server")
    assert loaded == [], (
        "pixlstash.server imported these ML libraries at module scope: "
        f"{loaded}. Move the import inside the function that uses it "
        "(see docs/backend_architecture.md §3, 'ML import discipline'). "
        "Watch for indirect pullers: importing a plain constant from a module "
        "that itself imports open_clip is enough to trip this."
    )


def test_ml_import_probe_has_teeth():
    """Meta-check: the probe must actually DETECT a module that loads torch.

    Without this, `test_server_import_pulls_no_ml_libraries` could pass simply
    because the probe never observes anything. `wd14` deliberately keeps its
    module-scope ML imports (it is off the server's import path), so it is a
    stable positive control.
    """
    loaded = _ml_modules_loaded_by("pixlstash.tagger_plugins.wd14")
    assert "torch" in loaded and "onnxruntime" in loaded, (
        "the ML-import probe failed to notice a module that definitely imports "
        f"torch and onnxruntime; it reported {loaded}"
    )


# ---------------------------------------------------------------------------
# Guardrail: no unsanctioned private-network address literal
# ---------------------------------------------------------------------------
# Push-time secret scanning reads every *added* line and stops the push on an
# RFC 1918 address. That is why this repository has to stay clean rather than
# merely stop adding literals: merging develop into a branch re-presents
# everything landed since its base as added lines, so #963 was blocked by a
# literal it had never touched.
#
# Six strings are exempt and nothing merely shaped like them: the three RFC
# 1918 blocks, which are a definition rather than a machine and the constant
# every locality gate is built out of, and the first host of each block, for a
# test vector that has to be inside RFC 1918 because that is the branch it
# exercises. Every network has something at ``.1``, so those say nothing about
# whose network it is; the rest of the octet space does.
#
# The exemption is a *prefix* test rather than a whole-match one, which is what
# keeps this rule the same shape as the scan it mirrors in both directions: a
# sanctioned host wearing a prefix length is not reported, while an address
# that merely begins with one and carries a further octet is.
_SANCTIONED_PRIVATE_LITERALS = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "10.0.0.1",
    "172.16.0.1",
    "192.168.0.1",
)

_PRIVATE_ADDRESS_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})"
)

# Named roots, never a repo-root walk: that is what lets every scan in this
# file work without a dist / .venv exclusion list, and a too-greedy exclusion
# is a silent pass. A node_modules path component is skipped under every root,
# because electron/ is walked and npm install drops vendored .d.ts files there
# that document the network APIs with RFC 1918 examples; it is gitignored
# everywhere, so nothing it hides can reach a push. The list is wide because
# the scan it mirrors reads the whole diff - a literal in a workflow, an
# installer script blocks a push exactly as one in a test does.
_PRIVATE_ADDRESS_ROOTS = (
    ".github",
    "docs",
    "electron",
    "frontend/e2e",
    "frontend/src",
    "installer",
    "pixlstash",
    "scripts",
    "tests",
)
# Directories whose *immediate* files are read whatever they are called -
# Dockerfiles, docker-entrypoint.sh, .env.example, the frontend's build and
# Playwright configs. Derived rather than listed on purpose: a hand-kept file
# list is how three Dockerfiles came to be named here and then filtered
# straight back out by the suffix set below, and it would have gone on missing
# every root file added after it. Nothing walks *into* these, so node_modules
# is still never opened.
_PRIVATE_ADDRESS_FLAT_DIRS = (".", "frontend")
# docs/reviews/ is gitignored and machine-local, so a fresh checkout is not
# guaranteed to have it and nothing CI-enforced may read it (CLAUDE.md, and
# the same rule that keeps the authz coverage matrix in docs/ proper).
_PRIVATE_ADDRESS_SKIP = ("docs/reviews",)
_PRIVATE_ADDRESS_SUFFIXES = frozenset(
    {
        ".cfg",
        ".css",
        ".html",
        ".js",
        ".json",
        ".md",
        ".mjs",
        ".bat",
        ".iss",
        ".ps1",
        ".py",
        ".sh",
        ".toml",
        ".ts",
        ".txt",
        ".vue",
        ".yaml",
        ".yml",
    }
)


# A digit extends the last octet; a dot starts another one. End of line is
# neither, which is why this is a set of characters and not a substring test -
# ``"" in "0123"`` is True in Python, so the string spelling reports every line
# that happens to end on a sanctioned address.
_ADDRESS_CONTINUES = frozenset("0123456789.")


def _address_continues_after(line: str, at: int) -> bool:
    """Whether the address ending at *at* carries on past that point.

    A digit does, because it extends the last octet. So does a dot, and that
    is the deliberately blunt half: a dot followed by a digit is genuinely a
    further octet, and a dot followed by a space is the end of a sentence - but
    the scan this mirrors treats both the same and reports the second, so a
    rule that quietly permitted it would pass a line the push then blocks. Over
    -strict here costs one reworded sentence; loose costs a blocked push, which
    is the failure this whole guardrail exists to prevent. Ending a sentence on
    the literal is therefore reported, and the way out is to not end it there.

    End of line is not a continuation, and neither is a quote, a comma, a
    bracket or the ``/`` of a prefix length.
    """
    return line[at : at + 1] in _ADDRESS_CONTINUES


def _is_sanctioned_private_literal(line: str, start: int) -> bool:
    """Whether the address at *start* is one of the six exempt strings.

    Read as a prefix, and rejected only when what follows genuinely continues
    the address: a trailing ``/24`` is the sanctioned host wearing a prefix
    length, a further octet is a different address that merely begins with one.
    """
    for literal in _SANCTIONED_PRIVATE_LITERALS:
        if line.startswith(literal, start) and not _address_continues_after(
            line, start + len(literal)
        ):
            return True
    return False


def _private_address_offenders(root: Path, repo_root: Path) -> list[str]:
    """Return ``"<path>:<lineno>: <line>"`` for every unsanctioned literal.

    A file named directly is read whatever it is called; the suffix list only
    decides what to open when walking a directory. Naming a file and then
    filtering it out by extension is how ``Dockerfile``, ``Dockerfile.demo``
    and ``Dockerfile.gpu`` sat in the list unscanned.
    """
    offenders: list[str] = []
    named = root.is_file()
    paths = [root] if named else sorted(root.rglob("*"))
    for path in paths:
        rel = path.relative_to(repo_root)
        # A component, not a substring: node_modules_notes.md is first-party.
        if "node_modules" in rel.parts:
            continue
        if not path.is_file():
            continue
        if not named and path.suffix not in _PRIVATE_ADDRESS_SUFFIXES:
            continue
        if rel.as_posix().startswith(_PRIVATE_ADDRESS_SKIP):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            # Every match on the line, not the first: a line carrying a
            # sanctioned vector *and* a real address must still be reported.
            for match in _PRIVATE_ADDRESS_RE.finditer(line):
                if _is_sanctioned_private_literal(line, match.start()):
                    continue
                offenders.append(f"{rel}:{lineno}: {line.strip()[:120]}")
                break
    return offenders


def test_no_unsanctioned_private_address_literal():
    """A bare RFC 1918 literal is somebody's network until proven otherwise."""
    roots = [REPO_ROOT / name for name in _PRIVATE_ADDRESS_ROOTS]
    flat = [REPO_ROOT / name for name in _PRIVATE_ADDRESS_FLAT_DIRS]
    missing = sorted(
        str(d.relative_to(REPO_ROOT)) for d in (*roots, *flat) if not d.is_dir()
    )
    assert not missing, (
        "these scan targets no longer exist, so the guardrail silently stopped "
        f"covering them: {missing}. Re-point or remove the entry."
    )

    offenders: list[str] = []
    for root in roots:
        offenders += _private_address_offenders(root, REPO_ROOT)
    for directory in flat:
        # Files only. A subdirectory here would be walked, and the one sitting
        # in frontend/ is node_modules.
        for path in sorted(p for p in directory.iterdir() if p.is_file()):
            offenders += _private_address_offenders(path, REPO_ROOT)
    assert not offenders, (
        "these lines carry a private-network address that push-time secret "
        "scanning will stop a push over:\n  "
        + "\n  ".join(sorted(offenders))
        + "\n\nFix: in a test, import the vector from tests/network_vectors.py "
        "rather than writing a number - inventing a different one just moves "
        "the problem. In prose, write a placeholder such as <lan-ip>, or name "
        "the RFC 1918 block itself - with its prefix length, since a bare "
        "network address is not one of the six exempt strings."
    )


# Derived from the sanctioned vector rather than written out, because this file
# is scanned by its own guardrail and by the push-time scan, and a literal here
# would stop the push that carries the rule forbidding it. Deriving it also
# pins the constant: if LAN_IPV4 stops being the first host of its block, the
# neighbour below stops being a neighbour and the teeth test says so.
_TEETH_OFFENDER = LAN_IPV4.replace(".0.1", ".1.50")


def test_private_address_guardrail_has_teeth(tmp_path):
    """Both directions, or the guardrail can pass by being broken."""
    assert _TEETH_OFFENDER != LAN_IPV4, (
        f"the teeth fixture is no longer a neighbour of {LAN_IPV4}"
    )
    (tmp_path / "bad.md").write_text(f"the gateway is {_TEETH_OFFENDER}\n")
    (tmp_path / "good.md").write_text(
        f"the gateway is {LAN_IPV4} on 192.168.0.0/16, and {LAN_IPV4}/24\n"
        # Ending the *line* on the literal is its own case: "nothing" is not
        # another octet, and reading it as one reported every such line.
        f"the gateway is {LAN_IPV4}\n"
    )
    (tmp_path / "mixed.md").write_text(
        f"{LAN_IPV4} is fine but {_TEETH_OFFENDER} is not\n"
    )
    # A digit straight after a sanctioned prefix is a different host, and this
    # is the half a continuation set of "." alone would exempt in silence.
    (tmp_path / "digit.md").write_text(
        f"{LAN_IPV4}0 and {PRIVATE_10_IPV4}0 and {PRIVATE_172_IPV4}0\n"
    )
    # Ending a *sentence* on a sanctioned literal is reported, because the scan
    # this mirrors reports it. Built rather than written out, since writing it
    # here would block the push carrying the rule. Reword the sentence.
    (tmp_path / "sentence.md").write_text(
        "".join(f"the block is {literal}. " for literal in _SANCTIONED_PRIVATE_LITERALS)
        + "\n"
    )
    (tmp_path / "longer.md").write_text(f"the gateway is {LAN_IPV4}.7\n")
    # Vendored code is skipped by path component, and only that: a first-party
    # file beside it, or one merely named after it, is still read.
    vendored = tmp_path / "app" / "node_modules" / "@types" / "node"
    vendored.mkdir(parents=True)
    (vendored / "net.d.ts").write_text(f"// Subnet: {_TEETH_OFFENDER}\n")
    (tmp_path / "app" / "main.js").write_text(f"// host {_TEETH_OFFENDER}\n")
    (tmp_path / "app" / "node_modules_notes.md").write_text(f"{_TEETH_OFFENDER}\n")

    offenders = _private_address_offenders(tmp_path, tmp_path)
    caught = {o.split(":", 1)[0].replace("\\", "/") for o in offenders}
    assert caught == {
        "bad.md",
        "mixed.md",
        "longer.md",
        "digit.md",
        "sentence.md",
        "app/main.js",
        "app/node_modules_notes.md",
    }, f"the guardrail reported the wrong set of files: {offenders}"


def test_private_address_guardrail_reads_a_named_file_of_any_kind(tmp_path):
    """The selection half, which the regex teeth above cannot reach.

    A file reached through ``_PRIVATE_ADDRESS_FLAT_DIRS`` is opened because it
    was named, not because of its extension - the bug this pins is three
    Dockerfiles that were listed and then filtered back out by the suffix set.
    """
    dockerfile = tmp_path / "Dockerfile.demo"
    dockerfile.write_text(f"EXPOSE 9537  # was {_TEETH_OFFENDER}\n")

    walked = _private_address_offenders(tmp_path, tmp_path)
    assert not walked, f"a directory walk must still go by extension, but read {walked}"

    named = _private_address_offenders(dockerfile, tmp_path)
    assert [o.split(":", 1)[0] for o in named] == ["Dockerfile.demo"], (
        f"a named file must be read whatever it is called; got {named}"
    )


def test_tests_close_the_server_not_only_its_vault():
    """Closing a test server's vault alone leaks the hub's SQLite connection.

    Harmless on POSIX, fatal on Windows: ``TemporaryDirectory`` cleanup then
    raises a sharing violation on ``hub.db``. ``Server.close`` closes both and
    is the only supported teardown; this pins that, because the failure is
    invisible until a Windows shard spends a full gate run finding it.

    The needle is assembled from parts so this file is not its own offender.
    """
    needle = ".vault" + ".close()"
    offenders = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{number}"
        for path in (REPO_ROOT / "tests").rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if needle in line
    ]
    assert not offenders, (
        "close the whole server, not only its vault - server.close() - at "
        + ", ".join(offenders)
    )


# ---------------------------------------------------------------------------
# Guardrail: every runtime dependency is installed in every Docker image
# ---------------------------------------------------------------------------


def test_dockerfiles_install_every_runtime_dependency():
    """A dependency added to ``pyproject.toml`` must reach the images too.

    The images used to hand-maintain their ``pip install`` lists, so a new
    dependency was silently absent from the built image and only showed up as a
    ``ModuleNotFoundError`` at start-up: that is how ``send2trash`` crashed the
    demo image on import. Every Dockerfile now installs pyproject.toml's own
    dependency list, so what can still go wrong is a Dockerfile that stops
    doing that, or one that filters a name out of the list (the GPU image drops
    torch, torchvision and onnxruntime to install its CUDA builds) without
    installing that name explicitly.

    The explicit-install check is a substring one on purpose: aliases like
    ``onnxruntime-gpu`` legitimately satisfy a plain name. Only package tokens
    in ``RUN pip install`` instructions count; dependency names in comments
    must not satisfy the guardrail.
    """
    import tomllib

    dependencies = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["dependencies"]
    names = {
        re.split(r"[<>=!~;\[]", spec)[0].strip().lower().replace("_", "-")
        for spec in dependencies
    }

    def installed_packages(text: str) -> list[str]:
        packages = []
        lines = text.splitlines()
        for start, line in enumerate(lines):
            if not re.match(r"\s*run\s+pip\s+install\b", line, re.IGNORECASE):
                continue
            command = line
            index = start
            while command.rstrip().endswith("\\") and index + 1 < len(lines):
                index += 1
                command = f"{command.rstrip()[:-1]} {lines[index].strip()}"
            # Ignore comments inside a continued command too: a commented-out
            # package name is not an installed package.
            tokens = shlex.split(command, comments=True)
            install_at = next(
                (
                    i
                    for i in range(len(tokens) - 1)
                    if tokens[i : i + 2] == ["pip", "install"]
                ),
                None,
            )
            if install_at is None:
                continue
            skip_next = False
            for token in tokens[install_at + 2 :]:
                # The install ends at the next shell command: a later
                # `&& python -c "import onnxruntime"` installs nothing.
                if token in {"&&", "||", ";", "|"}:
                    break
                if skip_next:
                    skip_next = False
                elif token in {"--index-url", "--extra-index-url", "-i"}:
                    skip_next = True
                elif not token.startswith("-"):
                    packages.append(token.lower().replace("_", "-"))
        return packages

    # A RUN line that reads pyproject's dependency list, and the install of it.
    reads_pyproject = re.compile(
        r"^RUN python -c .*tomllib\.load\(.*\['project'\]\['dependencies'\]",
        re.MULTILINE,
    )
    installs_list = re.compile(r"pip install .*-r /tmp/deps\.txt")
    missing = []
    for filename in ("Dockerfile", "Dockerfile.gpu", "Dockerfile.demo"):
        text = (REPO_ROOT / filename).read_text(encoding="utf-8")
        if not (reads_pyproject.search(text) and installs_list.search(text)):
            missing.append(f"{filename}: does not install pyproject.toml's list")
            continue
        filtered = {
            name.lower().replace("_", "-")
            for group in re.findall(r"grep -v -E '\^\(([^)]*)\)", text)
            for name in group.split("|")
        }
        packages = installed_packages(text)
        missing += [
            f"{filename}: {name}"
            for name in sorted(filtered & names)
            if not any(name in package for package in packages)
        ]
        assert filtered <= names, f"{filename} filters names pyproject lacks"

    assert not missing, (
        "these runtime dependencies are never installed in the image, so the "
        "container will fail on import: " + ", ".join(missing)
    )


def test_frontend_import_extensions_match_the_staging_allowlist():
    """The importer's client-side filter must say exactly what the server takes.

    The frontend used to filter a drop against the lists it uses to *display*
    pictures, which are far wider than what the staging route accepts. A model
    file, a `.psd` or a `.wmv` therefore uploaded in full - a gigabyte, in the
    report that prompted this - before the route skipped it as unsupported and
    the commit came back "No staged files to import". Two allowlists with
    nothing holding them together is what made that possible, so this is the
    thing holding them together.
    """
    from pixlstash.routes.pictures._import import STAGING_ALLOWED_MEDIA_EXTS

    media_js = (REPO_ROOT / "frontend" / "src" / "utils" / "media.js").read_text(
        encoding="utf-8"
    )
    match = re.search(
        r"export const IMPORT_MEDIA_EXTENSIONS = \[(.*?)\];", media_js, re.DOTALL
    )
    assert match, (
        "IMPORT_MEDIA_EXTENSIONS is gone from frontend/src/utils/media.js - the "
        "importer is filtering against something else, and this guardrail can no "
        "longer see what."
    )
    frontend_exts = {f".{ext}" for ext in re.findall(r'"([^"]+)"', match.group(1))}

    assert frontend_exts == STAGING_ALLOWED_MEDIA_EXTS, (
        "the client-side import filter and the staging route disagree: "
        f"client-only={sorted(frontend_exts - STAGING_ALLOWED_MEDIA_EXTS)}, "
        f"server-only={sorted(STAGING_ALLOWED_MEDIA_EXTS - frontend_exts)}. "
        "A client-only extension uploads the whole file and then fails the "
        "commit; a server-only one is refused before it is ever offered."
    )


def test_base_model_kinds_agree_across_the_stack():
    """One order for "which model is this card about", not two that drift.

    The server names a card after its base model; the client's
    ``checkpointModel`` picks the model row the card SHOWS and reads it to a
    screen reader. Both walk a preference order over slot kinds, and when they
    disagree one card says two things: #1449 shipped with the name row reading
    ``flux1-dev`` and the model row reading ``ae.safetensors``, its VAE,
    because the client still took "the first slot".

    A guardrail of this shape guarded ``BASE_WIDGETS`` until F1b deleted the
    shelf that held it, and it was removed on the grounds that no second list
    was left. One is: this is that list, and this is that guardrail.

    The server's own copy needs no assertion - it is derived from
    ``CHECKPOINT_WIDGETS`` at import - so a widget added there reaches the
    server for free and fails HERE until the client follows.
    """
    from pixlstash.services.workflow_card_service import BASE_MODEL_KINDS

    card_js = (REPO_ROOT / "frontend" / "src" / "utils" / "workflowCard.js").read_text(
        encoding="utf-8"
    )
    match = re.search(r"const BASE_MODEL_KINDS = \[(.*?)\];", card_js, re.DOTALL)
    assert match, (
        "BASE_MODEL_KINDS is gone from frontend/src/utils/workflowCard.js - the "
        "model row is choosing its slot against something else, and this "
        "guardrail can no longer see what."
    )
    frontend_kinds = tuple(re.findall(r'"([^"]+)"', match.group(1)))

    assert frontend_kinds == tuple(BASE_MODEL_KINDS), (
        "the base-model preference orders disagree: "
        f"client={list(frontend_kinds)}, server={list(BASE_MODEL_KINDS)}. "
        "ORDER matters as much as membership: a graph carrying both a "
        "checkpoint and a unet is named after one and draws the other."
    )


def _assemble_changelog_module():
    """The release's changelog assembler, loaded from ``scripts/`` by path.

    By path rather than by ``sys.path`` insertion: this file shares a process
    with the rest of a gate shard, and a leftover entry pointing at ``scripts/``
    would silently change what every later test imports.
    """
    import importlib.util

    path = REPO_ROOT / "scripts" / "assemble_changelog.py"
    spec = importlib.util.spec_from_file_location("assemble_changelog", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_changelog_fragment_is_a_markdown_list():
    """A fragment is pasted verbatim under the release's version heading.

    Nothing reads it before then, so a fragment carrying its own heading, a
    version, or a stray paragraph is only discovered when the release notes are
    already written. The parser that will consume it runs here instead.
    """
    assemble_changelog = _assemble_changelog_module()

    try:
        assemble_changelog.read_entries(assemble_changelog.fragments())
    except ValueError as exc:
        pytest.fail(str(exc))


@pytest.mark.parametrize(
    "body",
    [
        "# [1.2.3]\n\n- something\n",
        "- something\n\n# [1.2.3]\n",
        "not a list item at all\n",
        "  - something\n",
        "\n\n- something\n",
        "- something\n  # [1.2.3]\n",
        "- something\n    ## still a heading\n",
    ],
    ids=[
        "leading heading",
        "trailing heading",
        "bare prose",
        "opens indented",
        "opens blank",
        "indented heading",
        "deeply indented heading",
    ],
)
def test_a_fragment_that_is_not_a_list_is_refused(tmp_path, body):
    """The check above can still fail - the mutation that proves it is alive.

    The trailing case is the one a first-line-only check misses: pasted under
    the release's heading, that stray `# [1.2.3]` becomes a version section of
    its own and every entry below it moves into the wrong release.

    The `opens` pair are the ones a leading `strip()` masks: both open on
    something that is not a top-level list item, and stripping the front turns
    each into a fragment that passes and is then pasted in edited form.

    The indented pair are the ones the continuation rule masks. Two spaces is a
    legal continuation of a list item and `  # [1.2.3]` is still a heading -
    to CommonMark, and to the website's release update, which strips each line before
    testing it for `#`. Indenting the heading was all it took to put a version
    section nobody released into the middle of the file.
    """
    assemble_changelog = _assemble_changelog_module()

    bad = tmp_path / "bad.md"
    bad.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError):
        assemble_changelog.read_entries([bad])


def test_a_continuation_line_may_cite_an_issue_number(tmp_path):
    """The over-refusal control for the heading check above.

    `#1234` is not a heading - CommonMark wants whitespace after the hashes -
    and citing an issue on a wrapped line is the obvious thing a fragment does.
    A heading rule that refused it would be found here rather than by whoever
    is cutting the release.
    """
    assemble_changelog = _assemble_changelog_module()

    good = tmp_path / "good.md"
    good.write_text("- Fixed the thing\n  #1234 was the culprit.\n", encoding="utf-8")

    assert assemble_changelog.read_entries([good]) == [
        "- Fixed the thing\n  #1234 was the culprit."
    ]


def test_the_changelog_opens_on_a_released_version_heading():
    """The website's release update (pixlstash-website) reads `[Security: LEVEL]` off the
    first heading in the released tag's CHANGELOG.md to publish
    latest-version.json. Only ``scripts/assemble_changelog.py`` writes that file;
    an unreleased section left at the top by hand would hand the workflow the
    wrong version's security level."""
    first = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8").lstrip()
    assert re.match(r"# \[\d+\.\d+\.\d+[^\]]*\]", first), (
        "CHANGELOG.md does not open on a version heading: "
        f"{first.splitlines()[0] if first else '(empty)'}"
    )


# ---------------------------------------------------------------------------
# Guardrail: every third-party Action reference is pinned to a full commit SHA
# ---------------------------------------------------------------------------


# Anchored to the start of the line (leading whitespace and an optional list
# dash only): PR #1203 review noted an unanchored ``search`` would also match
# "uses:" appearing inside a string or comment elsewhere on the line, and flag
# or silently pass whatever floating ref happened to follow it. Hex is
# case-insensitive - Git SHAs are usually printed lowercase but are valid
# either way, and a genuinely pinned uppercase SHA is not a floating tag.
_ACTION_REF_RE = re.compile(r'\s*(?:-\s*)?uses:\s*["\']?([^"\'\s#]+)')
_FULL_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")


def _action_scan_targets(root: Path) -> tuple[list[Path], list[Path]]:
    """Every workflow and composite-action file GitHub will read ``uses:`` from.

    Returns ``(workflow_files, action_files)``. A workflow may be named
    ``*.yml`` or ``*.yaml`` - GitHub accepts both - and a composite action can
    live at any depth under ``.github/actions/``, not only the one level down
    the original ``*/action.yml`` glob assumed (PR #1203 review, thread 2).
    """
    workflows = root / ".github" / "workflows"
    actions = root / ".github" / "actions"
    workflow_files = sorted(
        p for pattern in ("*.yml", "*.yaml") for p in workflows.glob(pattern)
    )
    action_files = sorted(
        p for pattern in ("action.yml", "action.yaml") for p in actions.rglob(pattern)
    )
    return workflow_files, action_files


def _floating_action_refs(paths: list[Path]) -> list[str]:
    """Return ``"<path>:<lineno>: <line>"`` for every un-pinned ``uses:``.

    A local composite action (``./.github/actions/...``) and a Docker-image
    reference (``docker://...``) name no upstream tag to float, so both are
    skipped. Everything else naming a third-party action must pin ``@<ref>``
    to a full 40-character commit SHA - a moving tag like ``@v4`` or
    ``@main`` can be repointed by whoever controls that repository.

    Ceiling: this proves the ref has the *shape* of a commit SHA, not that it
    is genuinely the commit the trailing comment claims - confirming that
    needs a live call to the action's own repository, which a unit test
    should not make. Spot-check the claim by hand (or in review) whenever a
    pin changes.
    """
    offenders: list[str] = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _ACTION_REF_RE.match(line)
            if not match:
                continue
            ref = match.group(1)
            if ref.startswith("./") or ref.startswith("docker://"):
                continue
            if "@" not in ref:
                offenders.append(f"{path}:{lineno}: {line.strip()}")
                continue
            sha = ref.rsplit("@", 1)[1]
            if not _FULL_SHA_RE.fullmatch(sha):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    return offenders


def test_every_action_reference_is_pinned_to_a_sha():
    """A floating tag on a workflow action is a supply-chain hole (#1177 item 60).

    #1192 pinned ``ci.yml`` and ``docker-build.yml``; this closes the sweep
    over every remaining workflow and composite action so a *new* floating
    tag fails the build instead of quietly shipping.
    """
    workflow_files, action_files = _action_scan_targets(REPO_ROOT)
    assert workflow_files, "no workflow files found - the scan target moved"

    offenders = _floating_action_refs([*workflow_files, *action_files])
    assert not offenders, (
        "these Action references are not pinned to a full commit SHA:\n  "
        + "\n  ".join(offenders)
        + "\n\nFix: pin to the commit SHA the tag currently resolves to, with "
        "the human-readable version in a trailing comment, e.g. "
        "`uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803 # v6.1.0`."
    )


def test_action_pin_guardrail_has_teeth(tmp_path):
    """Both directions, or the guardrail can pass by being broken.

    Also covers PR #1203's review of this guardrail: a ``.yaml`` workflow and
    a composite action nested two directories deep (thread 2's discovery
    gap), an uppercase-hex SHA and a ``uses:`` mention that is not the step
    key itself (thread 1's false positive and false negative). Routed through
    ``_action_scan_targets`` rather than a hand-built file list, so a future
    change that narrows the glob back to ``*.yml`` / one-level actions is
    caught here too.
    """
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    shallow_action_dir = tmp_path / ".github" / "actions" / "example"
    shallow_action_dir.mkdir(parents=True)
    nested_action_dir = tmp_path / ".github" / "actions" / "group" / "nested"
    nested_action_dir.mkdir(parents=True)

    bad = workflows / "bad.yml"
    bad.write_text(
        "steps:\n  - uses: actions/checkout@v4\n  - uses: actions/checkout@main\n"
    )
    bad_yaml = workflows / "bad.yaml"
    bad_yaml.write_text("steps:\n  - uses: actions/setup-node@v4\n")
    good = workflows / "good.yml"
    good.write_text(
        "steps:\n"
        "  - uses: ./.github/actions/setup-backend\n"
        "  - uses: docker://alpine:3\n"
        "  - uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803 # v6.1.0\n"
        # Uppercase hex is still a genuine pin.
        "  - uses: actions/setup-python@ECE7CB06CAEFA5FFF74198D8649806C4678C61A1 # v6.3.0\n"
        # "uses:" here names a step, not a mapping key - must not be read as one.
        '  - name: "mentions uses: actions/checkout@v4 in prose"\n'
    )
    action = shallow_action_dir / "action.yml"
    action.write_text("runs:\n  steps:\n    - uses: actions/cache@v5\n")
    nested_action = nested_action_dir / "action.yaml"
    nested_action.write_text("runs:\n  steps:\n    - uses: actions/cache@v4\n")

    workflow_files, action_files = _action_scan_targets(tmp_path)
    offenders = _floating_action_refs([*workflow_files, *action_files])
    # Not a plain split(":", 1): a Windows path starts "C:\...", so the first
    # colon in the string belongs to the drive letter, not the path/line
    # separator. Anchor on the "<path>:<lineno>: " shape instead - greedy
    # ``.*`` eats the drive-letter colon too before backtracking to the real
    # split point.
    caught = {re.match(r"^(.*):\d+: ", o).group(1) for o in offenders}
    assert caught == {str(bad), str(bad_yaml), str(action), str(nested_action)}, (
        f"the guardrail reported the wrong set of files: {offenders}"
    )


# ── A mark flip carries every table the owner's decisions live in ───────────


def _hub_tables_keyed_on_a_workflow_key() -> set[str]:
    """Every hub table with a ``workflow_key`` column, read from the schema.

    The column and not a foreign key: ``workflow_key`` is a content address and
    nothing declares a reference to it, so the column's presence is the only
    thing that says a row belongs to a card.
    """
    source = (REPO_ROOT / "pixlstash" / "hub" / "schema.py").read_text(encoding="utf-8")
    return {
        match.group(1)
        for match in re.finditer(
            r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\)", source, re.S
        )
        if re.search(r"^\s*workflow_key\s", match.group(2), re.M)
    }


def test_a_mark_flip_carries_every_table_a_card_key_appears_in():
    """``_KEYED_TABLES`` is derivable, so it is derived rather than remembered.

    A model fix re-keys every card of a topology and carries the card tables
    across (``hub/workflow_card_writes.set_model_fix``), which the cut-over's
    conversion reads once (#1623). The carry-over loops over
    ``_KEYED_TABLES``, so a card table added to the schema and not to that
    tuple is a name, a set of pins or a stack membership silently dropped by
    the next re-key - a loss with no error and no log, on rows that cannot be
    rebuilt.

    The module says the tuple is "the one place a new card table has to be
    listed", which makes it easy to find and does nothing to make it fail.
    This is the failing half: the tuple is exactly the tables carrying a
    ``workflow_key`` column, less the two that hold a DERIVED key and are
    re-keyed by their own ``UPDATE`` rather than copied.
    """
    from pixlstash.hub.workflow_card_writes import _KEYED_TABLES

    # Not the owner's decisions, so not copied: both are rebuilt from the
    # stored graphs, and `_rekey_variants` moves each with a single UPDATE
    # because a split must NOT duplicate a variant or a file onto both halves.
    derived = {"workflow_variant", "workflow_file"}
    assert set(_KEYED_TABLES).isdisjoint(derived), (
        "a derived table copied by the carry-over would duplicate a variant "
        "onto both halves of a split"
    )
    # A record of which workflow each card became at the cut-over (#1622,
    # written by #1623): keyed by the card key AS IT WAS, so a later flip must
    # leave it naming the old key rather than copy it onto the new ones. A
    # family pass's moved card (#1689) keeps its old key too; `_rekey_variants`
    # adds the new keys alongside it, from every merged card.
    historical = {"workflow_key_successor", "workflow_card_move"}
    assert set(_KEYED_TABLES).isdisjoint(historical)
    assert _hub_tables_keyed_on_a_workflow_key() == (
        set(_KEYED_TABLES) | derived | historical
    ), (
        "a hub table keyed on workflow_key is neither carried by a mark flip "
        "nor one of the derived tables it re-keys: add it to _KEYED_TABLES, or "
        "to `derived` here with the UPDATE that moves it"
    )


def test_the_keyed_table_guardrail_has_teeth(tmp_path):
    """Break the derivation and the assertion above has to notice.

    The check reads a regex over ``schema.py``; a regex that silently matched
    nothing would pass for every tuple, which is the way a guardrail like this
    fails in practice.
    """
    assert _hub_tables_keyed_on_a_workflow_key(), (
        "the schema scan found no card tables at all, so it would pass "
        "whatever _KEYED_TABLES held"
    )
    from pixlstash.hub.workflow_card_writes import _KEYED_TABLES

    pretend = set(_KEYED_TABLES) - {"workflow_cover"} | {"workflow_variant"}
    assert _hub_tables_keyed_on_a_workflow_key() != pretend | {
        "workflow_variant",
        "workflow_file",
    }


# ---------------------------------------------------------------------------
# Architecture docs are filed by topic, never by release (#1468)
# ---------------------------------------------------------------------------

ARCHITECTURE_DOCS = sorted((REPO_ROOT / "docs").glob("*_architecture.md"))
_RELEASE_TAG = re.compile(r"\(v\d+\.\d+|\bPhase \d|\bLane [A-Z]\b|\(DAM \d")


def _github_slug(heading: str) -> str:
    """The anchor GitHub gives a Markdown heading, before de-duplication."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # a link keeps its text
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


def _architecture_doc_problems(text: str) -> list[str]:
    """Release-named ``##`` sections, and Table of Contents drift both ways."""
    headings = re.findall(r"^#{1,6} (.+)$", text, re.M)
    anchors: set[str] = set()
    for heading in headings:
        slug = _github_slug(heading)
        n = 0
        while (slug if n == 0 else f"{slug}-{n}") in anchors:
            n += 1
        anchors.add(slug if n == 0 else f"{slug}-{n}")
    parts = text.split("## Table of Contents", 1)
    if len(parts) < 2:
        return ["no '## Table of Contents' section"]
    toc = parts[1].split("\n---", 1)[0]
    linked = set(re.findall(r"\]\(#([^)]+)\)", toc))
    problems = []
    for section in re.findall(r"^## (\d+\..+)$", text, re.M):
        if _RELEASE_TAG.search(section):
            problems.append(f"release-named section: ## {section}")
        if _github_slug(section) not in linked:
            problems.append(f"not in the Table of Contents: ## {section}")
    problems += [f"TOC link to no heading: #{a}" for a in sorted(linked - anchors)]
    return problems


def test_the_architecture_docs_exist():
    """An empty glob parametrizes to zero tests, which would drop the guardrail."""
    assert ARCHITECTURE_DOCS, "no docs/*_architecture.md found"


@pytest.mark.parametrize("doc", ARCHITECTURE_DOCS, ids=lambda p: p.name)
def test_architecture_docs_are_filed_by_topic(doc):
    """A section named for a release is the half a topic-first reader never
    reads. New material goes in its subsystem's section; see the
    "Project Architecture" rule in .github/copilot-instructions.md."""
    problems = _architecture_doc_problems(doc.read_text(encoding="utf-8"))
    assert not problems, f"{doc.name}:\n" + "\n".join(problems)


def test_the_architecture_doc_guardrail_has_teeth():
    """Put a release tag back on a real section and both halves must fire."""
    doc = REPO_ROOT / "docs" / "backend_architecture.md"
    text = doc.read_text(encoding="utf-8")
    heading = "## 24. Folder structure: read, commit, layout and moves"
    assert heading in text
    problems = _architecture_doc_problems(
        text.replace(heading, heading + " (v1.11 Phase 2)")
    )
    assert any(p.startswith("release-named section") for p in problems), problems
    assert any(p.startswith("not in the Table of Contents") for p in problems), problems
    assert any(p.startswith("TOC link to no heading") for p in problems), problems
    assert _architecture_doc_problems(text.replace("## Table of Contents", "")) == [
        "no '## Table of Contents' section"
    ]


# ---------------------------------------------------------------------------
# Guardrail: no naive datetime is written (#1503)
# ---------------------------------------------------------------------------


def _naive_datetime_sites(source: str, in_models: bool) -> list[tuple[int, str]]:
    """Return (lineno, what) for every way a naive datetime gets into a column.

    ``datetime.utcnow`` / ``utcfromtimestamp`` and a bare ``datetime.now()``
    produce naive values, which sqlmodel's ``UTCDateTime`` refuses on write. In
    a model file a raw SQLAlchemy ``DateTime`` column also reads back naive, so
    it would put naive values back into circulation.
    """
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in (
            "utcnow",
            "utcfromtimestamp",
        ):
            hits.append((node.lineno, f"datetime.{node.attr}"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            tz_args = [kw.value for kw in node.keywords if kw.arg == "tz"]
            tz_args += node.args[1:] if attr == "fromtimestamp" else node.args
            no_tz = not tz_args or all(
                isinstance(a, ast.Constant) and a.value is None for a in tz_args
            )
            if attr == "today" or (attr in ("now", "fromtimestamp") and no_tz):
                hits.append((node.lineno, f"datetime.{attr}() without a timezone"))
        elif in_models and (
            (isinstance(node, ast.Name) and node.id == "DateTime")
            or (isinstance(node, ast.Attribute) and node.attr == "DateTime")
        ):
            hits.append((node.lineno, "DateTime column type (use UTCDateTime)"))
    return hits


def test_no_naive_datetime_is_written():
    """Every stored datetime is aware UTC; sqlmodel >= 0.0.45 raises on naive."""
    models_dir = PIXLSTASH_DIR / "db_models"
    offenders = []
    for path in sorted(PIXLSTASH_DIR.rglob("*.py")):
        if "migrations" in path.parts:
            continue
        in_models = models_dir in path.parents
        for lineno, what in _naive_datetime_sites(path.read_text("utf-8"), in_models):
            offenders.append(f"  {path.relative_to(REPO_ROOT)}:{lineno}: {what}")
    assert not offenders, (
        "Use datetime.now(timezone.utc) (and UTCDateTime for an explicit column); "
        "a naive value fails on insert:\n" + "\n".join(offenders)
    )


def test_naive_datetime_guardrail_has_teeth():
    planted = {
        "default_factory=datetime.utcnow": "f = Field(default_factory=datetime.utcnow)",
        "utcnow call": "x = datetime.utcnow()",
        "module-qualified": "x = datetime.datetime.utcnow()",
        "bare now": "x = datetime.now()",
        "utcfromtimestamp": "x = datetime.utcfromtimestamp(0)",
        "now(None)": "x = datetime.now(None)",
        "now(tz=None)": "x = datetime.now(tz=None)",
        "fromtimestamp": "x = datetime.fromtimestamp(0)",
        "today": "x = datetime.today()",
    }
    for name, snippet in planted.items():
        assert _naive_datetime_sites(snippet, in_models=False), name
    assert _naive_datetime_sites("c = Column(DateTime)", in_models=True)
    assert not _naive_datetime_sites("c = Column(UTCDateTime())", in_models=True)
    assert not _naive_datetime_sites("x = datetime.now(timezone.utc)", False)
    assert not _naive_datetime_sites("x = _utcnow()", in_models=False)
    assert not _naive_datetime_sites("x = datetime.fromtimestamp(0, tz=UTC)", False)
    assert not _naive_datetime_sites("x = datetime.fromtimestamp(0, UTC)", False)


def test_plugin_check_is_imported_only_by_the_cli():
    """The `plugins test` audit hook must never be installed in the server.

    `sys.addaudithook` cannot be undone, so a server that imported
    `plugin_check` and ran a check would carry the hook for its whole life.
    A plain text search rather than an `ast` walk, so a relative import or an
    `importlib.import_module` string is caught as well.
    """
    mentions = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in PIXLSTASH_DIR.rglob("*.py")
        if "plugin_check" in path.read_text(encoding="utf-8")
    }
    assert mentions == {"pixlstash/cli.py", "pixlstash/plugin_check.py"}


# ---------------------------------------------------------------------------
# Guardrail: SQLite connection strings come from utils/sqlite_uri (#2210)
# ---------------------------------------------------------------------------

_SQLITE_PREFIXES = ("file:", "sqlite:///")


def _hand_built_sqlite_strings(source: str) -> list[int]:
    """Return the line of every SQLite URI or URL built by pasting a path in.

    A raw path in ``file:{path}`` or ``sqlite:///{path}`` is cut short at a
    ``?`` or ``#`` in a folder name. Caught as an f-string, ``+``, ``%`` or
    ``str.format``.
    """
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.JoinedStr):
            parts = node.values
            if (
                len(parts) > 1
                and isinstance(parts[0], ast.Constant)
                and parts[0].value.startswith(_SQLITE_PREFIXES)
                and isinstance(parts[1], ast.FormattedValue)
            ):
                hits.append(node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"
            and isinstance(node.func.value, ast.Constant)
            and isinstance(node.func.value.value, str)
            and node.func.value.value.startswith(_SQLITE_PREFIXES)
        ):
            hits.append(node.lineno)
        elif (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, (ast.Add, ast.Mod))
            and isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)
            and node.left.value.startswith(_SQLITE_PREFIXES)
        ):
            hits.append(node.lineno)
    return hits


def test_sqlite_connection_strings_are_built_by_the_helper():
    """Every SQLite URI and SQLAlchemy URL under ``pixlstash/`` is percent-encoded."""
    helper = PIXLSTASH_DIR / "utils" / "sqlite_uri.py"
    offenders = [
        f"  {path.relative_to(REPO_ROOT)}:{lineno}"
        for path in sorted(PIXLSTASH_DIR.rglob("*.py"))
        if path != helper
        for lineno in _hand_built_sqlite_strings(path.read_text("utf-8"))
    ]
    assert not offenders, (
        "Build SQLite connection strings with pixlstash.utils.sqlite_uri "
        "(sqlite_file_uri / sqlite_url); a raw path breaks on '?' or '#':\n"
        + "\n".join(offenders)
    )


def test_sqlite_connection_string_guardrail_has_teeth():
    planted = [
        'u = f"file:{p}?mode=ro"',
        'u = f"sqlite:///{p}"',
        'u = "sqlite:///" + p',
        'u = "file:%s?mode=ro" % p',
        'u = f"file://{p}"',
        'u = f"sqlite:////{p}"',
        'u = "file:{}?mode=ro".format(p)',
    ]
    for snippet in planted:
        assert _hand_built_sqlite_strings(snippet), snippet
    assert not _hand_built_sqlite_strings("u = sqlite_file_uri(p, read_only=True)")
    assert not _hand_built_sqlite_strings('u = f"template-file:{name}".encode()')


# ---------------------------------------------------------------------------
# Guardrail: video frames are read through VideoUtils.open_capture (#3267)
# ---------------------------------------------------------------------------

# open_capture itself, reopen_capture, which makes the same checks, and the
# openers that read properties, never a frame.
_DIRECT_CAPTURE_SITES = {
    ("pixlstash/utils/image_processing/video_utils.py", "open_capture"),
    ("pixlstash/utils/image_processing/video_utils.py", "reopen_capture"),
    ("pixlstash/utils/image_processing/video_utils.py", "describe"),
    ("pixlstash/utils/image_processing/image_utils.py", "_frame_info_cached"),
}


# Capture methods that decode a frame.
_FRAME_READS = {"read", "grab", "retrieve"}


def _last_name(node) -> str | None:
    """``x`` for both ``x`` and ``y.x``."""
    return getattr(node, "attr", None) or getattr(node, "id", None)


def _is_capture_call(node) -> bool:
    return isinstance(node, ast.Call) and _last_name(node.func) in {
        "VideoCapture",
        "open_capture",
    }


def _capture_names(source: str) -> set[str]:
    """The names a file gives its captures: what it assigns one to, what it
    annotates as one, and the two names they usually have."""
    names = {"cap", "capture"}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign) and _is_capture_call(node.value):
            names |= {_last_name(target) for target in node.targets}
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            if node.value is not None and _is_capture_call(node.value):
                names.add(_last_name(node.target))
        elif isinstance(node, ast.arg) and node.annotation is not None:
            if "VideoCapture" in ast.unparse(node.annotation):
                names.add(node.arg)
    return names - {None}


def _calls_to(
    source: str, names: set[str], receivers: set[str] | None = None
) -> list[tuple[int, str]]:
    """Return (line, enclosing function) for every ``name(...)`` or
    ``x.name(...)`` call to one of ``names``. With ``receivers``, only calls
    on one of those (``x``) or on a capture just made.

    The enclosing function is the outermost one, so a call in a function
    nested inside an allowed site counts as the site's own. Calls are
    matched by name, so an alias (``VC = cv2.VideoCapture``) is not seen.
    """
    hits = []

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name if owner == "<module>" else owner)
                continue
            if isinstance(child, ast.Call) and _last_name(child.func) in names:
                on = getattr(child.func, "value", None)
                if (
                    receivers is None
                    or _last_name(on) in receivers
                    or _is_capture_call(on)
                ):
                    hits.append((child.lineno, owner))
            visit(child, owner)

    visit(ast.parse(source), "<module>")
    return hits


def _video_capture_offenders(rel: str, source: str) -> list[str]:
    """Return a line for each VideoCapture call and each ``.open(...)`` on a
    capture outside the allowed sites, and for each frame read inside one."""
    opens = _calls_to(source, {"VideoCapture"})
    opens += _calls_to(source, {"open"}, _capture_names(source))
    return [
        f"  {rel}:{lineno} opens a capture in {owner}"
        for lineno, owner in opens
        if (rel, owner) not in _DIRECT_CAPTURE_SITES
    ] + [
        f"  {rel}:{lineno} reads a frame in {owner}"
        for lineno, owner in _calls_to(source, _FRAME_READS)
        if (rel, owner) in _DIRECT_CAPTURE_SITES
    ]


def test_video_frames_are_read_through_open_capture():
    """FFmpeg decodes a frame of whatever size the file declares; open_capture
    refuses one larger than Pillow decodes a still. The functions allowed to
    call VideoCapture directly read no frame from it."""
    offenders = []
    for path in sorted(PIXLSTASH_DIR.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        offenders += _video_capture_offenders(rel, path.read_text("utf-8"))
    assert not offenders, (
        "Open a video with VideoUtils.open_capture, or again with "
        "reopen_capture, which refuse frames larger than a picture:\n"
        + "\n".join(offenders)
    )


def test_video_capture_guardrail_has_teeth():
    planted = "def read(p):\n    cap = cv2.VideoCapture(p)\n"
    assert _calls_to(planted, {"VideoCapture"}) == [(2, "read")]
    assert _calls_to("cap = VideoCapture(p)", {"VideoCapture"}) == [(1, "<module>")]
    assert not _calls_to("cap = VideoUtils.open_capture(p)", {"VideoCapture"})
    planted = "def describe(cap):\n    cap.grab(), cap.retrieve(), cap.read()\n"
    assert _calls_to(planted, _FRAME_READS) == [(2, "describe")] * 3
    planted = (
        "class VideoUtils:\n"
        "    def describe(cap):\n"
        "        def peek():\n"
        "            return cap.grab()\n"
    )
    assert _calls_to(planted, _FRAME_READS) == [(4, "describe")]
    rel = "pixlstash/utils/image_processing/video_utils.py"
    planted = (
        "class VideoUtils:\n"
        "    def open_capture(p):\n"
        "        return cv2.VideoCapture(p)\n"
        "    def describe(p):\n"
        "        cap = cv2.VideoCapture(p)\n"
        "        return cap.read()\n"
        "    def first_frame(p):\n"
        "        return cv2.VideoCapture(p).read()\n"
    )
    assert _video_capture_offenders(rel, planted) == [
        f"  {rel}:8 opens a capture in first_frame",
        f"  {rel}:6 reads a frame in describe",
    ]
    # A capture opens a file through its own ``open`` too.
    for planted in (
        "def frame_at(cap, p):\n    return cap.open(p)\n",
        "def frame_at(clip: cv2.VideoCapture, p):\n    return clip.open(p)\n",
        "def frame_at(p):\n    clip = cv2.VideoCapture(); clip.open(p)\n",
        "def frame_at(p):\n    return cv2.VideoCapture().open(p)\n",
        "def frame_at(self, p):\n    self.capture.open(p)\n",
    ):
        assert f"  {rel}:2 opens a capture in frame_at" in _video_capture_offenders(
            rel, planted
        ), planted
    planted = "def load(p):\n    open(p), Image.open(p), p.open(), archive.open(p)\n"
    assert not _video_capture_offenders(rel, planted)
    planted = "def reopen_capture(cap, p):\n    return cap.open(p)\n"
    assert not _video_capture_offenders(rel, planted)


# ---------------------------------------------------------------------------
# Every vault table says which library its rows belong to
# ---------------------------------------------------------------------------


def test_every_vault_table_is_library_classified():
    """Each vault table is classified, and each scoped one carries ``library_id``.

    A table nobody classified is a table whose rows a library filter would
    never see; a scoped table without an indexed, NOT NULL ``library_id`` cannot
    be filtered or exported by library at all (``pixlstash/library_scope.py``).
    """
    import pixlstash.db_models  # noqa: F401  (registers every model)
    from sqlmodel import SQLModel

    from pixlstash.library_scope import (
        GLOBAL,
        GLOBAL_REASONS,
        OWNED,
        SCOPED,
        TABLE_CLASSES,
    )

    # The app's own models only: a test module may map a scratch table into
    # the same metadata (tests/test_scope_table.py), and in a shard it is
    # imported first.
    tables = {
        m.local_table.name: m.local_table
        for m in SQLModel._sa_registry.mappers
        if m.class_.__module__.startswith("pixlstash.")
    }
    # Anti-vacuity: the walk must be over the real vault schema.
    assert len(tables) >= 50 and TABLE_CLASSES.get("picture") == OWNED

    assert sorted(set(tables) - set(TABLE_CLASSES)) == [], "unclassified tables"
    assert sorted(set(TABLE_CLASSES) - set(tables)) == [], "classified, not a table"
    assert set(GLOBAL_REASONS) == {
        t for t, c in TABLE_CLASSES.items() if c == GLOBAL
    }, "every GLOBAL table needs a reason, and only those"

    problems = []
    for name, table in sorted(tables.items()):
        column = table.columns.get("library_id")
        if TABLE_CLASSES[name] not in SCOPED:
            if column is not None:
                problems.append(f"{name}: not scoped but carries library_id")
            continue
        if column is None:
            problems.append(f"{name}: scoped but has no library_id")
            continue
        if column.nullable:
            problems.append(f"{name}: library_id is nullable")
        if not any(
            index.columns.keys()[:1] == ["library_id"] for index in table.indexes
        ):
            problems.append(f"{name}: library_id is not indexed")
    assert problems == []


def test_a_new_scoped_row_leaves_library_id_to_the_database():
    """Constructing a scoped row must not put ``library_id`` in it.

    ``session.merge`` copies every attribute the new instance holds onto the
    stored row, so a Python default of None became ``UPDATE ... SET
    library_id=NULL`` (bulk set replace, the run follower's generation rows).
    Left unset, the INSERT takes the server default and a merge keeps the
    stored value.
    """
    import pixlstash.db_models  # noqa: F401
    from sqlalchemy import create_engine
    from sqlmodel import Session, SQLModel

    from pixlstash.db_models import Picture
    from pixlstash.library_scope import scoped_tables

    scoped = set(scoped_tables())
    models = [
        m.class_ for m in SQLModel._sa_registry.mappers if m.local_table.name in scoped
    ]
    assert len(models) == len(scoped)
    assert [m.__name__ for m in models if "library_id" in m().__dict__] == []

    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        picture = Picture(file_path="a.png")
        session.add(picture)
        session.commit()
        merged = session.merge(Picture(id=picture.id, file_path="b.png"))
        session.commit()
        session.refresh(merged)
        assert (merged.file_path, merged.library_id) == ("b.png", 1)
    engine.dispose()


# ---------------------------------------------------------------------------
# Guardrail: a hard delete of pictures first clears the links to them (#4493)
# ---------------------------------------------------------------------------
# ``picture.source_picture_id`` is a foreign key to ``picture`` with no ON
# DELETE action, so one picture still naming a deleted row fails the whole
# delete. Every function that deletes picture rows therefore calls
# ``clear_links_to_source_pictures`` first.
#
# Shapes followed: ``delete(Picture)`` under any import name, ``.delete()`` on
# ``query(Picture)`` or ``Picture.__table__``, with or without an argument such
# as ``"fetch"``, a string that starts with
# ``DELETE FROM picture``, and ``session.delete(x)`` where ``x`` was read with
# ``select``, ``query`` or ``get`` of ``Picture``, is annotated as ``Picture``,
# came from such a name through an assignment, a loop or ``append``, or is
# itself called ``pic``, ``picture`` or the plural. Shapes it does not follow,
# and so lets through:
#
# - a table name put into the SQL at run time;
# - a row unpacked from a tuple, or handed over by another function without an
#   annotation, under any other name.
#
# Migrations are left out: they run with foreign keys off, and a released one
# must not change.

_PICTURE_READS = ("select", "query", "get")
_PICTURE_NAME_RE = re.compile(r"(?:\w+_)?pic(?:ture)?s?")
_PICTURE_DELETE_SQL_RE = re.compile(
    r"\s*delete\s+from\s+[\"'`\[]?picture\b", re.IGNORECASE
)


def _picture_delete_sites(source: str) -> list[tuple[int, str, bool]]:
    """Return ``(lineno, function, cleared)`` for each delete of picture rows.

    ``cleared`` tells whether that function calls
    ``clear_links_to_source_pictures`` on an earlier line.
    """
    if "delete" not in source.lower():
        return []
    tree = ast.parse(source)
    nodes = list(ast.walk(tree))
    imported_as = {
        alias.asname: alias.name
        for node in nodes
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname
    }

    def name_of(node) -> str | None:
        name = getattr(node, "attr", None) or getattr(node, "id", None)
        return imported_as.get(name, name)

    def is_model(node) -> bool:
        if name_of(node) == "__table__":
            node = node.value
        return name_of(node) == "Picture"

    def holds_pictures(node, held: set[str]) -> bool:
        if is_model(node):
            return True
        if isinstance(node, ast.Name):
            return node.id in held or bool(_PICTURE_NAME_RE.fullmatch(node.id))
        return any(
            isinstance(part, ast.Call)
            and name_of(part.func) in _PICTURE_READS
            and any(is_model(arg) for arg in part.args)
            for part in ast.walk(node)
        )

    def names_holding_pictures(scopes) -> set[str]:
        held = set()
        bindings = []
        for node in (node for scope in scopes for node in _own_scope_nodes(scope)):
            if isinstance(node, ast.Assign):
                bindings += [(target, node.value) for target in node.targets]
            elif isinstance(node, ast.NamedExpr):
                bindings.append((node.target, node.value))
            elif isinstance(node, (ast.For, ast.comprehension)):
                bindings.append((node.target, node.iter))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "append":
                    bindings += [(node.func.value, arg) for arg in node.args]
            elif isinstance(node, (ast.AnnAssign, ast.arg)) and node.annotation:
                if any(is_model(part) for part in ast.walk(node.annotation)):
                    held.add(getattr(node, "arg", None) or name_of(node.target))
        while (
            found := {
                target.id
                for target, value in bindings
                if isinstance(target, ast.Name) and holds_pictures(value, held)
            }
            - held
        ):
            held |= found
        return held

    sites = []
    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if not _PICTURE_DELETE_SQL_RE.match(node.value):
                continue
            chain = _innermost_enclosing_functions(tree, node.lineno)
        elif isinstance(node, ast.Call) and name_of(node.func) == "delete":
            # What is deleted is the argument, or what ``.delete`` is called on.
            operands = [getattr(node.func, "value", node), *node.args[:1]]
            chain = _innermost_enclosing_functions(tree, node.lineno)
            held = names_holding_pictures([tree, *chain])
            if not any(holds_pictures(operand, held) for operand in operands):
                continue
        else:
            continue
        function = chain[-1] if chain else tree
        cleared = any(
            isinstance(call, ast.Call)
            and name_of(call.func) == "clear_links_to_source_pictures"
            and call.lineno < node.lineno
            for call in _own_scope_nodes(function)
        )
        sites.append((node.lineno, getattr(function, "name", "<module>"), cleared))
    return sorted(sites)


def test_every_hard_delete_of_pictures_clears_the_links_to_them():
    """A picture made from a deleted one would otherwise fail the whole delete."""
    sites = []
    clearing = set()
    for path in sorted(PIXLSTASH_DIR.rglob("*.py")):
        if PIXLSTASH_DIR / "migrations" in path.parents:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        source = path.read_text("utf-8")
        sites += [(rel, *site) for site in _picture_delete_sites(source)]
        if "clear_links_to_source_pictures(" in source:
            tree = ast.parse(source)
            clearing |= {
                (rel, _innermost_enclosing_functions(tree, node.lineno)[-1].name)
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and getattr(node.func, "id", None) == "clear_links_to_source_pictures"
            }
    assert sites, "the scan no longer finds any delete of pictures"
    # A function clears the links because it deletes pictures. So these are the
    # known sites, and a scan that misses one of them is broken.
    missed = clearing - {(rel, function) for rel, _line, function, _cleared in sites}
    assert not missed, f"the scan no longer finds the delete in {sorted(missed)}"
    offenders = [
        f"  {rel}:{lineno} in {function}"
        for rel, lineno, function, cleared in sites
        if not cleared
    ]
    assert not offenders, (
        "Call clear_links_to_source_pictures (pixlstash/utils/service/"
        "source_links.py) in the same function, before the delete. Without it "
        "the delete fails when another picture was made from one of these:\n"
        + "\n".join(offenders)
    )


@pytest.mark.parametrize(
    "delete",
    [
        "session.execute(sa_delete(Picture).where(Picture.id.in_(ids)))",
        "session.query(Picture).filter(Picture.id.in_(ids)).delete()",
        "session.query(Picture).filter(Picture.id.in_(ids)).delete('fetch')",
        "session.execute(Picture.__table__.delete())",
        "session.execute(text('DELETE FROM picture WHERE id = 1'))",
        "session.delete(session.get(Picture, 1))",
        "row = session.get(Picture, 1); session.delete(row)",
        "for row in session.exec(select(Picture)).all(): session.delete(row)",
        "[session.delete(row) for row in rows]",
        "for row in old_pictures: session.delete(row)",
        "gone = []; gone.append(rows[0]); gone.append(old_pic); session.delete(gone)",
        "session.delete(picture)",
    ],
)
def test_the_picture_delete_guardrail_has_teeth(delete):
    clear = "clear_links_to_source_pictures(session, ids)"

    def cleared(*body: str) -> list[bool]:
        lines = "".join(f"    {line}\n" for line in body)
        return [
            site[-1]
            for site in _picture_delete_sites(
                "from sqlalchemy import delete as sa_delete\n"
                f"def drop(session, ids, rows: list[Picture]):\n{lines}"
            )
        ]

    assert cleared(delete) == [False]
    assert cleared(delete, clear) == [False]
    assert cleared(clear, delete) == [True]


def test_the_picture_delete_guardrail_leaves_other_rows_alone():
    source = (
        "@router.delete('/pictures')\n"
        "def drop(session, ids, pictures: list[Picture]):\n"
        "    session.query(Tag).filter(Tag.picture_id.in_(ids)).delete('fetch')\n"
        "    session.exec(delete(Tag).where(Tag.picture_id.in_(ids)))\n"
        "    session.execute(text('DELETE FROM picture_set'))\n"
        "    kept = [picture.id for picture in pictures]\n"
        "    for row in session.exec(select(Tag).where(Tag.picture_id.in_(kept))):\n"
        "        session.delete(row)\n"
        "    session.delete(session.get(Face, 1))\n"
    )
    assert _picture_delete_sites(source) == []
