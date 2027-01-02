"""Saved recipes: the vault side, and the credit that is computed rather than stored.

The rows are :class:`~pixlstash.db_models.saved_recipe.SavedRecipe`, each on
one workflow (``workflow_id``). Which variants that workflow holds is a hub
question, answered by ``hub/workflow_card_reads.py``
(``variants_in_workflow``), which the route asks first and hands here as
structural hashes. Nothing in this module crosses the database boundary.

**Credit is a match, not a link** (implementation plan §5.5). A recipe accounts
for the stack's kept pictures whose positive prompt is the recipe's and whose
LoRA names are the recipe's. The seed is ignored, and so are strengths: no
picture row stores one, so strength-exact credit would be a match on a value
that is not there. Names are compared through
:func:`~pixlstash.services.workflow_hash.normalized_filename`, the rule the
whole workflow library already compares filenames by, so a LoRA the graph
loaded as ``characters/Ada.safetensors`` credits a recipe holding
``ada.safetensors``.

**One grouped read per stack, not one query per recipe.** Pictures are grouped
by ``(prompt, loras)`` in SQL and the recipes are matched against the groups in
Python: a stack has a handful of distinct looks and a library has thousands of
pictures, so this is one scan of an indexed ``IN`` however many recipes the tab
holds.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import func
from sqlmodel import Session, select

from pixlstash.db_models import Picture, SavedRecipe
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.query.predicate_filter import (
    NOT_MADE_BY,
    workflow_keys_predicate,
)
from pixlstash.utils.sql_chunking import chunked
from pixlstash.utils.workflow_ids import MANUAL_PREFIX
from pixlstash.services.workflow_hash import normalized_filename

logger = get_logger(__name__)


class UnknownSourcePicture(Exception):
    """The caller named a ``source_picture_id`` this library does not hold.

    Raised rather than left to the vault's foreign key, which would surface as
    an unhandled ``IntegrityError`` — a 500 and an ``Unhandled exception`` line
    in the owner's log for what is an ordinary bad request. The route maps it
    to a 422.
    """


# Every field a caller may set, and the only ones PATCH will write. Listed
# rather than derived from the model so that adding a column does not silently
# make it writable through the API.
WRITABLE_FIELDS = (
    "name",
    "prompt",
    "negative",
    "loras",
    "overrides",
    "models",
    "seed",
    "keep_seed",
    "source_picture_id",
)


def _decode(value: Optional[str], default: Any, *, field: str, where: Any) -> Any:
    """Parse one stored JSON column, or log and fall back to *default*.

    A row is only ever written from validated payloads, so a decode failure
    means the column was edited outside the API or the file is damaged. The
    recipe still lists - losing the whole tab because one row's overrides will
    not parse is the worse answer - but the reason is logged with the column and
    ``where`` (a recipe id, or the picture group being read), because nothing
    else would say which row went bad. The value itself stays out of the log:
    a recipe's overrides can hold prompt text.
    """
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError) as exc:
        logger.warning(
            "Unreadable %s on %s (%d characters); serving %r instead: %s",
            field,
            where,
            len(value),
            default,
            exc,
        )
        return default


def _group_label(prompt: Optional[str]) -> str:
    """Name a picture group in the log by its prompt's length, never its text."""
    return f"the picture group whose prompt has {len(prompt or '')} characters"


def lora_key(entries: Iterable[Any]) -> tuple[str, ...]:
    """The comparable form of a LoRA list, from either side of the match.

    A picture's ``comfyui_loras`` holds filenames; a recipe's ``loras`` holds
    ``{"filename", "sha256", "strength"}`` objects. Both reduce to normalized
    basenames, and anything that is neither is dropped rather than compared as
    itself: a half-written entry must not make a recipe credit-match a picture
    it has nothing to do with.

    **Sorted, and duplicates kept**, which is why this is not a set. The picture
    side writes one entry per LoRA loader node
    (``utils/comfyui_utilities.py``), so a graph that loads one file twice - a
    stacked LoRA, and a materially different look - says so, and a recipe that
    stacks the same file twice has to key the same way. Sorted because neither
    side's order is meaningful: it follows node numbering on one side and the
    dialog's rows on the other.
    """
    names = []
    for entry in entries or ():
        if isinstance(entry, str):
            filename = entry
        elif isinstance(entry, dict):
            filename = entry.get("filename")
        else:
            continue
        if isinstance(filename, str) and filename:
            names.append(normalized_filename(filename))
    return tuple(sorted(names))


def prompt_key(value: Optional[str]) -> str:
    """The comparable form of a prompt: stripped, and NULL is the empty one.

    Stripped because the two sides arrive by different routes — a recipe's
    prompt is typed or copied into the Save dialog, a picture's is read out of
    the graph — and a trailing newline is not a different look. Anything
    stronger (case, whitespace inside, punctuation) would start crediting looks
    the owner deliberately told apart, so the rule stops here.
    """
    return (value or "").strip()


def serialize(recipe: SavedRecipe) -> dict:
    """One recipe as the API shape, with its two JSON columns parsed."""
    return {
        "id": recipe.id,
        "name": recipe.name,
        "position": recipe.position,
        # The workflow it runs on. ``workflow_key`` (the card it was saved
        # from) is internal storage and never leaves this module (#1623).
        "workflow_id": recipe.workflow_id,
        "prompt": recipe.prompt or "",
        "negative": recipe.negative,
        "loras": _decode(
            recipe.loras, [], field="loras", where=f"saved recipe {recipe.id}"
        ),
        "overrides": _decode(
            recipe.overrides,
            {},
            field="overrides",
            where=f"saved recipe {recipe.id}",
        ),
        # NULL pins nothing, so the default recipe's models load.
        "models": (
            None
            if recipe.models is None
            else _decode(
                recipe.models,
                None,
                field="models",
                where=f"saved recipe {recipe.id}",
            )
        ),
        "seed": recipe.seed,
        "keep_seed": bool(recipe.keep_seed),
        "source_picture_id": recipe.source_picture_id,
        "created_at": recipe.created_at.isoformat() if recipe.created_at else None,
        # Filled in by the route once the hub has said which variants the
        # recipe's workflow covers; 0 when the caller asked for no credit.
        "pictures": 0,
    }


# ---------------------------------------------------------------------------
# Session-level reads and writes
# ---------------------------------------------------------------------------


def list_in_session(
    session: Session, workflow_ids: Optional[list[str]] = None
) -> list[dict]:
    """The recipes of these workflows, or every recipe when none are named.

    A recipe the vault conversion has not reached yet (``workflow_id`` NULL)
    is on no workflow, so it lists only in the unfiltered read.

    Ordered by ``position`` then ``id``: the tab lists several workflows'
    recipes together and their positions are only unique within the list the
    owner last ordered, so the id is what keeps the order total and stable.
    """
    if workflow_ids is None:
        rows = session.exec(
            select(SavedRecipe).order_by(SavedRecipe.position, SavedRecipe.id)
        ).all()
        return [serialize(row) for row in rows]
    if not workflow_ids:
        return []
    # Chunked, as every IN here is. Re-sorted after the merge because the
    # order is the tab's, not any one chunk's.
    rows = []
    for chunk in chunked(list(workflow_ids)):
        rows.extend(
            session.exec(
                select(SavedRecipe).where(SavedRecipe.workflow_id.in_(chunk))
            ).all()
        )
    rows.sort(key=lambda row: (row.position, row.id))
    return [serialize(row) for row in rows]


def rekey_in_session(session: Session, moved: dict[str, list[str]]) -> int:
    """Move every recipe of a re-keyed card onto the key it went to.

    **This is the migration ``db_models/saved_recipe.py`` says the change that
    makes a re-keying reachable owes this table** (v1.12 B4). A card key is
    content, so it survives a regrouping, an Unstack and a ``CORE_VERSION``
    bump - but not a model fix, which recomputes it. A recipe left on the
    old key is addressed by a key no variant carries: its workflow's tab stops
    listing it and nothing says where it went, and unlike a hub row it is
    **authored** and cannot be rebuilt from anything.

    Args:
        moved: ``{old key: [new key, ...]}`` from
            :func:`pixlstash.hub.workflow_card_writes.set_model_fix`,
            biggest successor first.

    Returns:
        How many recipes moved.

    A split has several successors and a recipe goes to the **first**, which is
    the one holding most of the card's pictures. The row names a workflow and
    not a variant, so which half of a split it was saved from is not recorded
    anywhere and cannot be recovered - sending it to the biggest is a choice,
    and the alternatives (copying it to every successor, or dropping it) are
    both worse: one invents recipes the owner never saved, the other is the
    silent loss this function exists to close.

    **A card that is still there keeps its recipes, whatever its siblings
    did.** ``old_key in successors`` and not ``successors[0] == old_key``: a
    variant whose document will not parse keeps the key it is on, so if a
    sibling moved, that key is in *moved* with a successor that is not itself
    while the card is still open at its own URL. The hub half of the flip
    copies the owner's attributes to the new key and leaves the old key's rows
    where they are; moving the recipes instead emptied the tab of a live card,
    which is this function's own failure mode pointed the other way. It is
    reachable through one Unstack - stacked, both halves share a core hash and
    the list expands across them, so nothing shows.
    """
    moved_count = 0
    for old_key, successors in moved.items():
        if not successors or old_key in successors:
            continue
        rows = session.exec(
            select(SavedRecipe).where(SavedRecipe.workflow_key == old_key)
        ).all()
        for row in rows:
            row.workflow_key = successors[0]
            session.add(row)
        moved_count += len(rows)
    if moved_count:
        session.commit()
    return moved_count


def workflow_keys_in_session(session: Session) -> dict[int, str]:
    """Each recipe's card key by recipe id: internal, for the routes to judge
    what a recipe can still be built on, never to return (#1623)."""
    rows = session.exec(select(SavedRecipe.id, SavedRecipe.workflow_key)).all()
    return {recipe_id: workflow_key for recipe_id, workflow_key in rows}


def counts_by_workflow_id(session: Session) -> dict[str, int]:
    """How many saved recipes each workflow holds, for the whole library.

    The workflow grid's number (#1623), one ``GROUP BY`` rather than a read per
    card. Recipes the vault conversion has not reached yet are on no workflow
    and are not counted.
    """
    rows = session.exec(
        select(SavedRecipe.workflow_id, func.count(SavedRecipe.id))
        .where(SavedRecipe.workflow_id.is_not(None))
        .group_by(SavedRecipe.workflow_id)
    ).all()
    return {workflow_id: count for workflow_id, count in rows}


def credit_groups_in_session(
    session: Session, keys: list[str]
) -> list[tuple[Optional[str], Optional[str], int, Optional[int]]]:
    """Kept pictures of these workflow keys, grouped by what credit matches on.

    *keys* are what a workflow's pictures are filed under, as the grid's
    workflow filter resolves them (``workflow_keys_predicate``): a live manual
    workflow's own id for its runs, an automatic one's variants less every
    live manual workflow's runs. Matching a manual workflow by its member
    topologies instead missed its runs, whose graphs the run's repairs (a
    bypassed LoRA, a replaced Seed node) give a topology of their own.

    **Only pictures that have been read for ComfyUI metadata.** A NULL
    ``comfyui_loras`` is the "never checked" sentinel (``db_models/picture.py``)
    and says nothing about what the picture loaded; counting it would fold every
    un-extracted picture in the stack into the empty prompt with no LoRAs, which
    is exactly the key of a recipe saved with neither, and credit it a library's
    worth of pictures it never made. A picture that was read and loaded no LoRAs
    holds ``"[]"`` and is counted.

    The fourth column is the **newest** picture of the group, which is what a
    look shows as its cover (:func:`used_looks`) and what the Save dialog
    reads the LoRA strengths back from when it is cloned. Credit ignores
    it. ``MAX(id)`` rather than a rating: a group is one look, so any of its
    pictures represents it, and the newest is the one the owner just made.
    """
    manual = [key for key in keys if key.startswith(MANUAL_PREFIX)]
    excluded = [key for key in keys if key.startswith(NOT_MADE_BY)]
    variants = [key for key in keys if key not in manual and key not in excluded]
    if not manual and not variants:
        return []
    # **Chunked, and the chunks are merged rather than concatenated.** One
    # card accumulates a variant per structural change, so a selection of a
    # hundred cards resolves to thousands of hashes and a single unchunked
    # ``IN`` crosses SQLite's 999-parameter floor - the database limit
    # surfacing as a 500 that ``MAX_REORDER_IDS`` exists to prevent. A group
    # can also straddle two chunks, so the counts are summed and the newest
    # picture is taken across all of them; concatenating would list one look
    # twice with its pictures split. The manual ids are chunked with the
    # variants, each in exactly one chunk: while a manual workflow lives,
    # ``excluded`` keeps its runs out of every variant, so no picture matches
    # two chunks. ``excluded`` goes in every chunk and is one bound JSON array,
    # however many ids.
    merged: dict[tuple[Optional[str], Optional[str]], list] = {}
    for chunk in chunked([*variants, *manual]):
        chunk_keys = [*chunk, *excluded]
        rows = session.exec(
            select(
                Picture.comfyui_positive_prompt,
                Picture.comfyui_loras,
                func.count(Picture.id),
                func.max(Picture.id),
            )
            .where(workflow_keys_predicate(chunk_keys))
            .where(Picture.comfyui_loras.is_not(None))
            .where(Picture.deleted.is_not(True))
            .group_by(Picture.comfyui_positive_prompt, Picture.comfyui_loras)
        ).all()
        for prompt, loras, count, newest in rows:
            seen = merged.get((prompt, loras))
            if seen is None:
                merged[(prompt, loras)] = [int(count), newest]
                continue
            seen[0] += int(count)
            if newest is not None and (seen[1] is None or newest > seen[1]):
                seen[1] = newest
    return [
        (prompt, loras, count, newest)
        for (prompt, loras), (count, newest) in merged.items()
    ]


def _require_source_picture(session: Session, picture_id: Optional[int]) -> None:
    """Refuse a ``source_picture_id`` no picture in this vault answers to."""
    if picture_id is None:
        return
    if session.get(Picture, picture_id) is None:
        raise UnknownSourcePicture(
            f"No picture {picture_id} in this library to save a recipe from."
        )


def create_in_session(session: Session, fields: dict) -> dict:
    """Append one recipe, after every recipe the vault already holds.

    The next position is taken over the whole table rather than over the
    workflow's own recipes, because a stack's tab lists several workflows'
    recipes in one order: a per-workflow counter would hand two members the
    same position and leave the id to break a tie the owner did not choose.
    """
    _require_source_picture(session, fields.get("source_picture_id"))
    highest = session.exec(select(func.max(SavedRecipe.position))).one()
    models = fields.get("models")
    recipe = SavedRecipe(
        workflow_key=fields["workflow_key"],
        workflow_id=fields["workflow_id"],
        models=None if models is None else json.dumps(models),
        name=fields.get("name") or "",
        position=0 if highest is None else highest + 1,
        prompt=fields.get("prompt") or "",
        negative=fields.get("negative"),
        loras=json.dumps(fields.get("loras") or []),
        overrides=json.dumps(fields.get("overrides") or {}),
        seed=fields.get("seed"),
        keep_seed=bool(fields.get("keep_seed")),
        source_picture_id=fields.get("source_picture_id"),
        created_at=datetime.now(timezone.utc),
    )
    session.add(recipe)
    session.commit()
    session.refresh(recipe)
    return serialize(recipe)


def update_in_session(
    session: Session, recipe_id: int, changes: dict
) -> Optional[dict]:
    """Write the named fields of one recipe. ``None`` when there is no such row.

    Only fields the caller actually sent are written, so a PATCH carrying a name
    does not blank a prompt; the workflow and ``position`` are not writable
    here, the first because a recipe does not move between workflows and the
    second because ordering is ``PUT /recipes/order``'s whole job.

    Raises:
        UnknownSourcePicture: The change names a picture this library lacks.
    """
    recipe = session.get(SavedRecipe, recipe_id)
    if recipe is None:
        return None
    if "source_picture_id" in changes:
        _require_source_picture(session, changes["source_picture_id"])
    for field in WRITABLE_FIELDS:
        if field not in changes:
            continue
        value = changes[field]
        if field in ("name", "prompt"):
            # NOT NULL columns. A caller sending an explicit null means "clear
            # it", which is the empty string; writing the null itself would be
            # an unhandled IntegrityError out of an ordinary request.
            setattr(recipe, field, value or "")
        elif field == "loras":
            recipe.loras = json.dumps(value or [])
        elif field == "overrides":
            recipe.overrides = json.dumps(value or {})
        elif field == "models":
            recipe.models = None if value is None else json.dumps(value)
        elif field == "keep_seed":
            recipe.keep_seed = bool(value)
        else:
            setattr(recipe, field, value)
    session.add(recipe)
    session.commit()
    session.refresh(recipe)
    return serialize(recipe)


def delete_in_session(session: Session, recipe_id: int) -> bool:
    """Delete one recipe. ``False`` when there was no such row."""
    recipe = session.get(SavedRecipe, recipe_id)
    if recipe is None:
        return False
    session.delete(recipe)
    session.commit()
    return True


def reorder_in_session(session: Session, recipe_ids: list[int]) -> Optional[list[int]]:
    """Re-position exactly these recipes into this order.

    **The positions the rows already hold are dealt out again in the new
    order**, rather than 0..n-1 being written over them. A tab shows one stack's
    recipes and reorders that subset, so writing 0..n-1 would drop them on top
    of positions other workflows' recipes already occupy: the unfiltered listing
    would interleave the two, and the next save — which appends after the
    highest position in the table — would land in the middle. Permuting leaves
    every recipe outside the request exactly where it was.

    ``None`` when one of the ids does not exist: a partial reorder would leave
    the tab in an order the owner never chose and no error to say so.

    Two consequences of permuting, both intended. A **subset** of one tab is
    legal and moves only its own rows, so reordering ``[A3, A1]`` out of
    ``A1 A2 A3`` leaves A2 sitting between them: the caller sent two rows and
    two rows moved. And the route is **not workflow-scoped** - a request may
    name recipes of different workflows, which is what a stack's tab does on
    every reorder, since the recipes it lists belong to its several members.
    """
    rows = {
        row.id: row
        for row in session.exec(
            select(SavedRecipe).where(SavedRecipe.id.in_(recipe_ids))
        ).all()
    }
    if len(rows) != len(recipe_ids):
        return None
    positions = sorted(row.position for row in rows.values())
    for position, recipe_id in zip(positions, recipe_ids):
        recipe = rows[recipe_id]
        recipe.position = position
        session.add(recipe)
    session.commit()
    return recipe_ids


# ---------------------------------------------------------------------------
# Credit, over what the two reads above returned
# ---------------------------------------------------------------------------


def credit_by_recipe(
    recipes: list[dict],
    groups: list[tuple[Optional[str], Optional[str], int, Optional[int]]],
) -> dict[int, int]:
    """How many of the stack's kept pictures each recipe accounts for.

    A group whose prompt and LoRA names are a recipe's counts for that recipe,
    and for every other recipe that matches it too: two recipes differing only
    in a LoRA strength are the same look as far as a picture row can tell, and
    silently crediting one of them would be a guess.
    """
    matched: dict[tuple[str, tuple[str, ...]], int] = {}
    for prompt, loras, count, _newest in groups:
        # The group is already narrowed to pictures that were read, so "[]"
        # here means a picture that loaded no LoRAs and matches a recipe with
        # none.
        names = lora_key(
            _decode(
                loras,
                [],
                field="comfyui_loras",
                where=_group_label(prompt),
            )
        )
        key = (prompt_key(prompt), names)
        matched[key] = matched.get(key, 0) + int(count)

    credit = {}
    for recipe in recipes:
        key = (prompt_key(recipe.get("prompt")), lora_key(recipe.get("loras") or []))
        # ``get``, never ``pop``: a group counts for EVERY recipe it matches.
        # Two recipes differing only in a LoRA strength are the same look as far
        # as a picture row can tell, and crediting whichever was read first
        # would be a guess dressed as an answer.
        credit[recipe["id"]] = matched.get(key, 0)
    return credit


def used_looks(
    groups: list[tuple[Optional[str], Optional[str], int, Optional[int]]],
    recipes: list[dict],
) -> list[dict]:
    """The looks this stack's own pictures were made with.

    **A saved recipe is a look the owner chose to keep; this is every look they
    actually ran.** A library that has never saved a recipe still has hundreds
    of these, which is why the Recipes tab lists them beside the saved ones
    instead of showing an empty panel to somebody with a full library.

    A group whose prompt and LoRA names match a saved recipe **stays in**, with
    ``saved`` set: a saved recipe is a clone of the look, and a clone does not
    take the original out of the list. Matching is :func:`prompt_key` /
    :func:`lora_key`, the same pair credit uses, so the flag and the credit on
    the saved recipe agree about which pictures are the look's.

    ``loras`` here are **file names only**. The picture column stores no
    strength, so a look carries the names it loaded and nothing about how
    strongly; the strengths come back when the owner saves one, from the cover
    picture's own recipe. Ordered by picture count, because on this half of the
    tab there is no order the owner chose.
    """
    taken = {
        (prompt_key(recipe.get("prompt")), lora_key(recipe.get("loras") or []))
        for recipe in recipes
    }
    # **Merged on the key, not on the column.** The SQL groups by the stored
    # `comfyui_loras` text, so one look written two ways - `ada.safetensors` on
    # one picture and `characters/Ada.safetensors` on another - arrives as two
    # groups, and listing both would offer the owner the same look twice with
    # its pictures split between them. Credit already sums on the key; this
    # sums the same way, so the two halves of the tab count alike.
    merged: dict[tuple[str, tuple[str, ...]], dict] = {}
    for prompt, loras, count, newest in groups:
        names = _decode(
            loras,
            [],
            field="comfyui_loras",
            where=_group_label(prompt),
        )
        key = (prompt_key(prompt), lora_key(names))
        # **A look that is neither a prompt nor a LoRA is not a look.** This
        # module reasons carefully about the `comfyui_loras` NULL sentinel and
        # nothing about `comfyui_positive_prompt`, which is NULL whenever the
        # graph was read but no prompt could be pulled out of it. Every such
        # picture in the stack collapses into one group whose card would show
        # a thumbnail and nothing else - and, being the biggest group, would
        # sort first. It is also the key `keepsTheSameLook` refuses on the
        # client, for the same reason credit refuses it: it matches everything.
        if not key[0] and not key[1]:
            continue
        look = merged.get(key)
        if look is None:
            merged[key] = {
                "prompt": prompt or "",
                "loras": [
                    {"filename": str(name)} for name in names if isinstance(name, str)
                ],
                "pictures": int(count),
                "cover_picture_id": newest,
                "saved": key in taken,
            }
            continue
        look["pictures"] += int(count)
        # The newest picture of the whole look, so the cover and the strengths
        # the Save dialog reads back come from one picture that really made it.
        if newest is not None and (
            look["cover_picture_id"] is None or newest > look["cover_picture_id"]
        ):
            look["cover_picture_id"] = newest
    looks = list(merged.values())
    looks.sort(key=lambda look: (-look["pictures"], look["prompt"]))
    return looks


# ---------------------------------------------------------------------------
# The vault-level entry points the route calls, so the route owns no db call.
# ---------------------------------------------------------------------------


def read_recipes(vault, workflow_ids: Optional[list[str]] = None) -> list[dict]:
    """Every saved recipe of these workflows, ordered for the tab."""
    return vault.db.run_immediate_read_task(list_in_session, workflow_ids)


def read_workflow_keys(vault) -> dict[int, str]:
    """Every recipe's card key by recipe id; see :func:`workflow_keys_in_session`."""
    return vault.db.run_immediate_read_task(workflow_keys_in_session)


def read_credit_groups(
    vault, keys: list[str]
) -> list[tuple[Optional[str], Optional[str], int, Optional[int]]]:
    """The grouped picture rows :func:`credit_by_recipe` matches against."""
    return vault.db.run_immediate_read_task(credit_groups_in_session, keys)


def create_recipe(vault, fields: dict) -> dict:
    """Save one recipe."""
    return vault.db.run_task(create_in_session, fields)


def update_recipe(vault, recipe_id: int, changes: dict) -> Optional[dict]:
    """Edit one recipe; ``None`` when it does not exist."""
    return vault.db.run_task(update_in_session, recipe_id, changes)


def delete_recipe(vault, recipe_id: int) -> bool:
    """Forget one recipe; ``False`` when it does not exist."""
    return vault.db.run_task(delete_in_session, recipe_id)


def reorder_recipes(vault, recipe_ids: list[int]) -> Optional[list[int]]:
    """Re-position these recipes; ``None`` when one of them does not exist."""
    return vault.db.run_task(reorder_in_session, recipe_ids)


def rekey_recipes(vault, moved: dict[str, list[str]]) -> int:
    """Follow a card re-keying; returns how many recipes moved.

    **Not in the hub's transaction, and it cannot be**: the recipes are vault
    rows and the cards are hub rows, so this is a second write to a second
    database. A crash between the two leaves recipes on a key no variant
    carries, which is the state this closes rather than one it introduces -
    and the log below is what says so, since nothing else would.
    """
    if not moved:
        return 0
    return vault.db.run_task(rekey_in_session, moved)


def made_on_version(vault, workflow_id: str, version: int, since: datetime) -> bool:
    """Whether anything was made on *version* of *workflow_id*, current since *since*.

    A picture that ran it (``Picture.run_workflow_version``), or a recipe saved
    while it was the workflow's graph: a saved recipe runs on the version that
    was current when it was saved (rule 8 of #1846), so such a version must
    stay. What a save from ComfyUI asks before it takes away the version it
    supersedes (#1852).

    ponytail: the active library only. Another library sharing this hub may
    hold a recipe saved on the version; its recipe then runs the nearest kept
    version before it, as after any pruning. Ask every library if that bites.
    """
    if since.tzinfo is None:
        # The vault's datetime columns take aware values only.
        since = since.replace(tzinfo=timezone.utc)

    def read(session: Session) -> bool:
        ran = session.exec(
            select(Picture.id)
            .where(
                Picture.run_workflow_id == workflow_id,
                Picture.run_workflow_version == version,
            )
            .limit(1)
        ).first()
        if ran is not None:
            return True
        saved = session.exec(
            select(SavedRecipe.id)
            .where(
                SavedRecipe.workflow_id == workflow_id,
                SavedRecipe.created_at >= since,
            )
            .limit(1)
        ).first()
        return saved is not None

    return vault.db.run_immediate_read_task(read)


def read_recipe(vault, recipe_id: int) -> Optional[SavedRecipe]:
    """One saved recipe by id, for a run that starts from it (B7)."""
    return vault.db.run_immediate_read_task(
        lambda session: session.get(SavedRecipe, recipe_id)
    )
