# PixlStash Integration Architecture

> Cross-cutting reference for the **boundary** between the FastAPI backend (`pixlstash/`) and the Vue 3 SPA (`frontend/`). Read alongside [backend_architecture.md](backend_architecture.md) and [frontend_architecture.md](frontend_architecture.md).
>
> Anything in this document is a contract — changing one side without updating the other will break the app.

---

## Table of Contents

1. [Single-Origin Model](#1-single-origin-model)
2. [API Surface & URL Prefix](#2-api-surface--url-prefix) — incl. [2.13 The skin-detail contract](#213-the-skin-detail-contract), [2.15 The plugin catalogue contract](#215-the-plugin-catalogue-contract-3297)
3. [API Client (`apiClient.js`)](#3-api-client-apiclientjs)
4. [Authentication & Session](#4-authentication--session)
5. [Share Tokens (Public Read-Only Access)](#5-share-tokens-public-read-only-access)
6. [CORS Policy](#6-cors-policy)
7. [WebSocket Channels](#7-websocket-channels)
8. [Real-Time Event Contract](#8-real-time-event-contract)
9. [Image & Thumbnail Serving](#9-image--thumbnail-serving)
10. [File Uploads (Import)](#10-file-uploads-import)
11. [Long-Running Operations](#11-long-running-operations) — incl. [11.3 Work waiting for the GPU](#113-work-waiting-for-the-gpu)
12. [Configuration Sync](#12-configuration-sync)
13. [Error Handling Contract](#13-error-handling-contract)
14. [Build & Deployment Coupling](#14-build--deployment-coupling)
15. [Host vs Container Paths](#15-host-vs-container-paths)
16. [Versioning](#16-versioning)
17. [Integration Pitfalls](#17-integration-pitfalls)
18. [Integration Diagrams](#18-integration-diagrams)
19. [Duplicates Queue API](#19-duplicates-queue-api)
20. [Folder-Structure API: read, commit, layout and moves](#20-folder-structure-api-read-commit-layout-and-moves) — incl. [20.1 Read](#201-read), [20.2 Commit](#202-commit), [20.3 Layout & Move](#203-layout--move), [20.4 Move Reconciliation](#204-move-reconciliation)
21. [About your library](#21-about-your-library)
22. [Text in Pictures](#22-text-in-pictures)
23. [The Studio](#23-the-studio)

---

## 1. Single-Origin Model

PixlStash is designed to be served from **one origin**: the FastAPI server hosts both the API and the bundled SPA. The frontend assumes this in many places:

- `deriveBackendUrl()` in [apiClient.js](../frontend/src/utils/apiClient.js) builds the API base URL from `window.location` — no hard-coded backend host.
- WebSocket URLs are derived from the same origin (`http:` → `ws:`, `https:` → `wss:`).
- Image `<img src>` URLs are same-origin relative or absolute to the page origin.
- Cookie-based auth depends on the SPA and API being same-origin.

**Override**: `VITE_BACKEND_URL` (build-time env var) can point the SPA at a different backend — used during local Vite development against a remote server.

---

## 2. API Surface & URL Prefix

- All REST endpoints live under **`/api/v1/`** (constant `API_V1_PREFIX` in [server.py](../pixlstash/server.py)).
- The `apiClient` request interceptor automatically prepends `/api/v1` to any relative URL that does not already start with it — frontend code can call `apiClient.get('/pictures')` and have it routed to `/api/v1/pictures`.
- The WebSocket endpoint is **also under `/api/v1/`**: `/api/v1/ws/updates`.
- Auth endpoints follow the same rule: `POST /api/v1/login`, `POST /api/v1/logout`, `GET /api/v1/check-session`.
- Static assets are served at `/assets/*` (Vite bundle output) and the SPA shell at `/` (serves `frontend/dist/index.html`).

**Contract rule**: every new backend router must be mounted with `prefix=API_V1_PREFIX`. Every new frontend call must use a relative URL (the client adds the prefix).

---

**Colour filter and colour summary (#2151).** `colour=<swatch>:<min_percent>` (repeatable, ANDed) on `GET /pictures`, `/pictures/count`, `/pictures/search`, `/pictures/stats` and `/pictures/likeness-groups`: swatches are `red, orange, yellow, green, teal, blue, purple, pink, brown, white, grey, black`, percent 0-100. An unknown swatch or malformed entry is HTTP 422. `GET /pictures/{id}/metadata` returns `colour_shares`: a list of 12 numbers in that swatch order, summing to 100, or null when not computed or unreadable. It also returns `duration_seconds` for a video: its frame count over its frame rate, the length its storyboard's tiles are spaced over; null for a still, an animated image, or a video that reports no frame rate.

**Tags of a large selection (#3323).** `POST /pictures/tags/summary` takes `{picture_ids}` with no cap and answers `{total, tags: [{tag, count, locked}]}`: how many of the pictures carry each tag, and how many of those a locked set freezes. `POST /pictures/tags/bulk_remove` takes `{picture_ids, tag}` (and `X-Operation-Batch-Id`) and answers `{status, count, picture_ids, skipped_locked}`; it records the human NEG for each removal and is one undo step. `POST /pictures/tags/bulk_add` takes the same body and answers the same shape for the pictures that lacked the tag; it drops each one's pending-retag sentinel, records a human POS where the tag is in the tagger's label space, and is one undo step. `bulk_fetch` keeps its 200-id cap for per-picture tag ids. The rail (`useSelectionTags`) reads the summary past 100 selected, removes through `bulk_remove` and adds through `bulk_add` (one request per tag) at any size.

**Date filter.** `created_from` (inclusive) and `created_before` (exclusive) on the same routes as `colour`, each an ISO 8601 date or instant matched against `created_at`; a malformed one is HTTP 422. The grid sends instants: the user's local midnight of the From day and of the day after To (`dateFilterParams` in `useFilterStore.js`), so both picked days are included in the user's own time zone.

**Random sort (#3822).** `sort=RANDOM` with an optional integer `sort_seed` on `GET /pictures`, `/pictures/stream` and `/pictures/count`; a non-integer seed is HTTP 422, an omitted one is seed 0. The same seed gives the same order on every page, and Random lists every stack member as its own row even under `fields=grid` or `stack_leaders_only=true`. The grid draws the seed in `useSortStore.randomSeed` each time Random is picked or Shuffle is pressed (the sort bar's direction button, which shuffles under Random), sends it on the stream, the count and the id list, and turns off stack folding in the grid (`loadFoldsStacks`) and in the lightbox filmstrip (`foldsStacks` prop). A client that sends no seed, such as the ComfyUI picker, gets the stable seed-0 order.

**Description edits from a base.** `PATCH /pictures/{id}` takes an optional `base_description` beside `description`: the description the editor started from. When it is sent and the stored description is no longer that one, the request is refused with HTTP 409 before any field it carries is changed, with detail `{code: "description_changed", message, description}`, where `description` is the value now stored (it may be a pending `__description::` sentinel). NULL, `""` and a sentinel all count as no description, and surrounding whitespace is ignored. The base is compared with the row inside the transaction that writes the description, so a caption committed while the request runs is caught too. Tags in the same request are written in that transaction too, and the request is recorded as one operation, so a refusal changes nothing and one undo takes back the whole request. A tag named twice is stored once. The comparison also covers a description file changed outside PixlStash and read in by this request, so a client that sends a base gets this one 409 for such a file instead of the file's plain-string 409. A request without `base_description` saves as before. A description that already holds the sent text is not written, with or without a base: the request answers 200 with no operation, no event and no file write, even on a locked picture (RFC 9110 §13.1.1 lets a server answer 2xx for a change already applied). A real change to a locked picture is refused with 423 before the base is compared. The server logs a refused base by the lengths of the two descriptions, never their text. The lightbox's `LightboxDescriptionPanel` sends it on Save; on this 409 it keeps the edit open, holds back Save, Enter and Ctrl+Enter, and offers *Save mine anyway* (the same text without the base) and *Keep the current one* (drop the edit and read the picture's metadata again, since a later save may have replaced `description`). A clear is sent as `description: ""`, which stays cleared: `MissingDescriptionFinder` selects only NULL and the sentinel. `null` is the "caption it again" value, which only the panel's refresh sends; an empty save over a description that was already NULL keeps it NULL.

**Assigning pictures to a person.** `POST /characters/{id}/faces` with `{picture_ids}` answers, besides `{status, face_ids, character_id, already_assigned_ids?}`, what happened to each picture after the request is widened to whole stacks: `assigned_picture_ids` (one of its faces belongs to the person now, including faces that already did), `pending_picture_ids` (no face rows yet; `pending_character_id` is set and the picture joins when face extraction runs) and `no_face_picture_ids` (extraction ran and found no face, so nothing was assigned). `left_out_picture_ids` repeats the no-face pictures whose stack had no member join: a stack leaves Unassigned once any member is assigned, so a faceless cover whose partner joined is not left out. `status` stays `"success"` when every picture has no face. A caller counts assigned plus pending as assigned, says how many wait for face detection and that the rest have no face, and prunes the Unassigned view of every requested tile except the left-out ones; [`utils/faceAssignment.js`](../frontend/src/utils/faceAssignment.js) does this for the Person menu, the sidebar drop and folder fill, and *New person* from a selection. A request by `face_ids` answers the same four lists, with the three picture-only ones empty.

### 2.1 The `/dedup` contract

The contract is written in two places: this section holds the full route table
and the rules the frontend leans on (including the stack-members route, which
§19 only names), and [§19 Duplicates Queue API](#19-duplicates-queue-api) holds
the per-route detail, including the mixed-stacks routes. Read both, and change
both together.

The duplicate queue was built by two lanes at once, so the agreement is written
down rather than inferred from either side. The client half lives in
[`api/dedup.js`](../frontend/src/api/dedup.js); this is the integration-side
copy, reconciled against `routes/dedup.py` as shipped (2026-07-29).

| Route | Purpose | Response |
|---|---|---|
| `GET /dedup/policy` | tier defaults, bounds and closed vocabularies | `{ defaults, bounds }` |
| `GET /dedup/groups` | one page of the queue, confidence descending | `{ groups, total, offset, limit, next_cursor, policy, scope, scan }` |
| `GET /dedup/stacks/{stack_id}/members` | one page of an existing stack's members, for the deck expansion | `{ stack_id, member_count, leader_picture_id, leader_thumbnail_version, stackable, blocked_by_sets, offset, limit, next_offset, members }` |
| `POST /dedup/counts` | the sidebar badge, the per-tier split, and N scoped counts | `{ unresolved_groups, by_tier, scopes, policy, scan }` |
| `POST /dedup/scan` | queue a scan for one scope | `ScanProgressModel` |
| `POST /dedup/verdicts/stack` | the "same picture" verdict | `VerdictResponse` |
| `POST /dedup/verdicts/keep-separate` | the "different pictures" verdict | `VerdictResponse` |
| `POST /dedup/verdicts/reopen` | un-resolve a group (clearing a stacked verdict also dissolves its stack) | `{ signature, previous_verdict, reopened_at, group_returned_to_queue, batch_id, unstacked_picture_ids }` |
| `POST /dedup/auto-stack` | bulk-stack the exact tier, `dry_run` first | `{ batch_id, dry_run, groups, pictures, scope, dry_run_summary, results, failures }` |
| `GET /dedup/mixed-stacks` | live stacks that do not hold together at the given threshold (§19) | `{ threshold, total, kept_total, live_stack_count, offset, limit, next_offset, stacks }` |
| `POST /dedup/mixed-stacks/{stack_id}/split` | move the stranded members out of a mixed stack (§19) | `{ stack_id, split_picture_ids, remaining_picture_ids, stack_dissolved, batch_id }` |
| `POST /dedup/mixed-stacks/{stack_id}/unstack` | dissolve a mixed stack (§19) | as split |
| `POST` / `DELETE /dedup/mixed-stacks/{stack_id}/keep` | set / clear the durable Keep dismissal (§19) | `{ stack_id, dismissed, created, removed, membership_fingerprint, member_count }` |

Shapes and rules the frontend depends on:

- **A group is `{ signature, tier, confidence, member_count, cover_picture_id,
  why, created_at, candidates, stacks }`.** `signature` is a hash of the sorted member
  content hashes and is the id every verdict route takes, **in the request
  body**, never in a path. `tier` is `exact | near | embedding`; the exact tier
  is rendered as a different kind of claim, never as "100% similar".
- **A candidate is `{ picture_id, width, height, megapixels, size_bytes, format,
  is_raw, score, tag_count, created_at, imported_at, stack_id,
  reference_folder_id, file_path, smart_score, sharpness, cover_score, why }`.**
  `file_path` is populated **only** for a reference-folder picture and is null
  for a managed one, which is exactly the design's "paths only where they
  matter" rule enforced server-side rather than trusted to the client.
  `smart_score` ([1, 5] scale) and `sharpness` (typical 0-0.5) are the cover
  ranking's top signals, **null-safe**: null means not computed yet or failed —
  render a dash, never a zero. `cover_score` is the **deprecated** legacy
  composite; do not build new UI on it.
- **A group carries `stacks`, and it is the thing the row renders (2026-08-01).**
  `{ "<stack id>": { stack_id, member_count, leader_picture_id,
  leader_thumbnail_version, matched_picture_ids, stackable, blocked_by_sets } }`,
  one entry per existing stack the group touches, `{}` when none is. A stack
  verdict moves whole **stacks**, so the smallest thing the queue may offer to
  move is a unit: a loose picture (`stack_id: null`), or a **deck**, every
  candidate sharing a `stack_id`, drawn as one tile.
  - **`member_count` is the STACK's live member count, not the group's.** It is
    routinely larger than the number of that stack's members in `candidates`
    (measured: 36 of 116 stack-touching groups name only ONE member of a stack),
    so a group's true picture total can exceed `candidates.length`. Sizing a deck
    from `candidates` draws a 4-deep stack as one picture and then silently moves
    four.
  - **`leader_picture_id` is the deck's face**, and it is frequently *not* in
    `matched_picture_ids`. A cover choice on a deck resolves to the leader, so
    showing a matched member while meaning the leader is the mismatch the deck
    exists to remove. `leader_thumbnail_version` is its `?v=` token, same
    contract as a candidate's, so the face renders without expanding anything.
  - **`stackable` / `blocked_by_sets` are the unit-level rollup**: false when ANY
    member of the deck is frozen, because a stack cannot be partially stacked.
    This already covers a locked sibling **outside** the group, a locked set
    freezes a whole stack.
  - **Count and leader are eager; the members are not.** Shipping every member of
    every stack would put a 40-member stack's worth of tiles behind one row.
    `GET /dedup/stacks/{stack_id}/members` is the expansion's own read: plain
    `offset` paging (a stack's membership is not a live list being decided out
    from under the client), `next_offset` is `null` at the end, members come back
    leader-first with exactly the fields a candidate carries plus `position` and
    `is_leader`, and `why` is always `[]`: evidence belongs to the duplicate
    group, not to a stack the user already made. A stack with no live member is a
    **404**, never an empty stack that looks like it exists. Its envelope's
    `stackable` / `blocked_by_sets` are the same pair, with the same meaning and
    over the same member rows, as a `GET /dedup/mixed-stacks` row: `false` means
    split, unstack and `DELETE /stacks/{stack_id}/members` all answer `423`.
    **The envelope can be `false` while every listed member is `true`.** The
    envelope counts scrapheaped member rows (a scrapheaped picture in a locked
    set still freezes its stack against being broken up); the per-member flag is
    the narrower "may this picture be put in a dedup stack", and a scrapheaped
    locked member freezes no live sibling. Drive the split/unstack affordance off
    the envelope, not off the members.
- **A candidate also carries `stackable` and `blocked_by_sets`.** `stackable:
  false` means a locked picture set freezes it, so it can be neither stacked nor
  metadata-unioned, and `blocked_by_sets` is `[{id, name}]` for the tooltip.
  Render it as excluded-by-the-server (the same treatment as a user exclusion,
  with a lock rather than an X) and act on the `stackable` ones only.
  `cover_picture_id` is already moved onto a stackable member.
- **A group with fewer than two stackable members is withheld entirely** (owner
  call, 2026-07-30). It poses no stackable decision, so it is not served, not
  counted in `total`, not counted by `POST /dedup/counts` (`unresolved_groups`
  and `by_tier`), and not planned into `POST /dedup/auto-stack` or its dry run.
  One rule, every surface, so the badge can never disagree with the list. The
  filter is **SQL inside the group predicate**, not a post-filter on the page:
  dropping rows after the `LIMIT` would shrink pages and desynchronise the
  cursor. Groups that keep two or more stackable members are still served whole,
  frozen members included and marked. Nothing is deleted: the group row survives
  and unlocking the set brings it straight back with no rescan.
- **A fully collapsed group is withheld the same way** (design D1): a group
  whose live members already sit in one and the same stack poses no decision, so
  it is not served, not counted, and, since 2026-08-01, **not planned into
  `POST /dedup/auto-stack` or its dry run either**. Auto-stack used a weaker
  filter that ignored stack units, so it reported far more "stacks to create"
  than the badge showed and would have re-covered stacks the user had already
  curated. The button's count and the run are now the same population.
- **A withheld group's signature stays valid.** A client holding a page from
  before the lock landed can still POST it, and that is the path the partial
  success and the `423` below exist for.
- **A why-pill is `{ text, against }`.** `against: true` is counter-evidence and
  renders as the red x; the client orders counter-evidence first, because a
  collapsed row only has room for two pills and the warning is the half that
  matters.
- **`scan` is `{ status, scanned_pictures, total_pictures, scanned_buckets,
  total_buckets, groups_found, error }`** and rides on the queue, the counts and
  the scan trigger, so any of the three can feed the progress banner. `status`
  is `idle | pending | running | complete | failed`. There is **no percentage
  and no time estimate**: the client derives the percentage from pictures, or
  from buckets when no picture total is known yet, and deliberately shows no
  "N min left" rather than inventing one.
- **Scope is `(scope_type, scope_id)`** with `scope_type` one of
  `global | project | set | character | folder`, published in
  `bounds.scope_types`. The whole vault is `global` and takes no id; every other
  type requires one, and a folder's id is its absolute path. `ScopeRequestModel`
  **forbids extra fields**, so a scope label or glyph is a 422: those are client
  presentation state and live in the URL query instead.
- **The tier gate is two booleans plus a threshold**, not a list of tier names:
  `near_enabled`, then `embedding_enabled` which requires it. `bounds` carries
  `tiers` (strongest first), `always_on_tiers`, `tier_requires`,
  `min_threshold`, `max_threshold` and `max_page_size`, so no bound is stated
  twice. A threshold below the floor is a **400, never a silent clamp**.
- **Counts take a LIST of scopes and always return the global badge**, so a
  context menu labelling three entries refreshes the sidebar in the same
  request and the two can never disagree. `by_tier` deliberately includes tiers
  that are switched off, so the tier menu can show what enabling one would add.
- **`batch_id`** is what makes a bulk auto-stack reverse with one `Ctrl+Z`, so
  it has to reach the client on the real run. `failures` names groups the run
  skipped: one unstackable group never aborts it, so a partial result is
  reported rather than hidden.

**Keep-separate records one operation, exactly like stack (owner override,
2026-07-30).** Until then it deliberately recorded nothing (the #644-era CSO
ruling: no reversible picture facet, and an empty row would still consume a
`Ctrl+Z`); the owner explicitly reversed that ruling. Every verdict — stack and
keep-separate — now records one operation (`dedup.stack` /
`dedup.keep_separate`), a client gesture id groups several into one undo, and
both flow through the standard `ActionReceipt` with nothing dedup-specific. The
keep-separate operation's before/after payloads are empty (no picture facet
changed); its undo reopens the verdict and returns the group to the queue via
the registered post-restore hook, and redo re-decides it. The explicit
**Reopen** ("Clear decision") action remains available as the non-undo way
back — and since the 2026-07-30 clear-decision fix it, too, records a
`dedup.reopen` operation whenever clearing a stacked verdict has to dissolve
the verdict's stack (the response carries the `batch_id`; undoing it restacks
and re-decides). A picture-neutral clear still records nothing.

**Paging is a keyset cursor; `offset` is the deprecated fallback.** The queue is
ordered by confidence descending while a scan is still inserting rows, so an
offset can re-serve a group the client already holds or skip one. `next_cursor`
over `(confidence DESC, signature)` removes that hazard instead of mitigating
it, so it is the **primary path**:

- A first page is always `offset=0`. A cursor is a position inside one ordering,
  and the policy, the threshold or the scope may have changed under it, so
  `useDedupStore.loadFirstPage` never reuses one.
- A response carrying a non-empty `next_cursor` puts that queue on the cursor
  path: `loadMore` sends `cursor` and **never sends `offset` alongside it**,
  because a server free to choose between the two could silently keep the weaker
  one. `next_cursor: null` (or absent) ends the cursor path.
- A cursor outranks the offset arithmetic in both directions. `total` is a live
  count under a running scan, so a served cursor means "more" even when the
  offset says the page was the last, and an **empty page ends the queue whatever
  the cursor says**, or a server that kept minting cursors past the end would
  loop the read-ahead.
- A cursor needs no correction when a verdict removes a row: it names a position
  in the ordering, not a count of rows before it. Only the offset is decremented
  in `removeGroup`.
- **The offset fallback stays seamless and keeps its mitigations.** A server that
  publishes no `next_cursor` is paged exactly as before, and either path can hand
  over to the other mid-queue. `loadMore` dedupes by signature on **both** paths
  and drops a re-seen group (a duplicated row could be resolved twice, and the
  second verdict would 400), and the offset still advances by the page's
  **served** length rather than its kept length.

**The sidebar badge is reconciled from the server after every verdict.** Both
verdict kinds now raise the standard `pictures_changed` event (added 2026-07-30
alongside the keep-separate op-logging; before that a keep-separate raised no
event at all), so a second tab has a refresh signal — but the event names
pictures, not dedup counts. `useDedupStore` therefore keeps the optimistic tick
for immediacy and fires `POST /dedup/counts` behind it (one scope, one COUNT,
not awaited so auto-advance is not held up), and `DuplicateQueue` refreshes the
counts on queue open even when it is already showing the requested scope. **Do
not treat a WebSocket event as the source of truth for a dedup count.**

**The auto-stack consent dialog reads `dry_run_summary`, not the envelope.** The
server derives `{ groups, groups_by_tier, pictures, covers_gaining_tags,
covers_gaining_score, covers_gaining_metadata }` from one read of one group list,
so the dialog's rows cannot disagree with each other across a landing scan. The
design's "covers gaining metadata from copies" row is
`covers_gaining_metadata`, and "Stacks to create" sums `groups_by_tier`. The
top-level `groups` / `pictures` are used only as a fallback for a server that
predates the summary. **`groups_by_tier` counts only what the run would act on**
(exact-only today, zero-filled for the rest), so it is *not* the queue's
remainder: the dialog's "Groups left in the queue to review" row stays on
`POST /dedup/counts` -> `by_tier`, which is the only call that knows it. Those
two rows therefore still come from different calls, deliberately, and could
disagree across a race.

**Punch-list for the backend lane** (fields a designed UI state wants and the
shipped surface does not provide; none is worked around silently):

1. **No thumbnail version on a candidate.** The grid busts its thumbnail cache
   with `?v=<version>`; a dedup candidate carries none, so the queue's
   thumbnails load without one. A thumbnail regenerated mid-triage therefore
   shows stale until a reload. Non-blocking, and a wrong decision is not
   possible from it.
2. ~~**No "covers gaining metadata" count on the auto-stack dry run.**~~
   **Resolved:** `dry_run_summary.covers_gaining_metadata`, and the row is back
   in the dialog.
3. **The queue remainder and the run's counts still come from two calls.**
   `dry_run_summary.groups_by_tier` covers the run, not the queue, so the
   "groups left in the queue" row is fed from `POST /dedup/counts` -> `by_tier`.
   Noted so the two are known to be able to disagree across a race.

### 2.2 The `Keep cover only` contract

Two routes on the **stacks** surface, not the dedup one, because the action is
about stacks however they were made: the queue is not the only way stacks get
created. Design: `docs/design/keep-cover-only.md`; backend: §22.12 of
`docs/backend_architecture.md`.

| Route | Purpose | Response |
|---|---|---|
| `POST /stacks/keep-cover-only/preview` | the confirm dialog's only source of truth | `KeepCoverOnlyPreviewResponse` |
| `POST /stacks/keep-cover-only` | collapse every eligible stack to its cover | `KeepCoverOnlyResponse` |

Both take the same body: `{ stack_ids?: int[], picture_ids?: int[], batch_id?:
string, keep_recipes?: bool, keep_every_ghost?: bool }`.

**`keep_recipes: true` is Keep recipes only (#1315)**, the same routes and the
same rules below with one more condition per copy: it moves only if it could be
made again after the Scrapheap is emptied. The rest stay live and are counted,
one reason each, in `pictures_staying_no_recipe`, `_model_missing`,
`_no_thumbnail` and `_ghost_not_kept`. A
stack with no such copy is a fifth stack bucket,
`stacks_skipped_nothing_reproducible`, and `ghost_retention` says which retention
position the plan assumed. `keep_every_ghost: true` plans under `on`, and the
real call sets the server's `workflow_ghost_retention` to `on` before anything
moves, once the plan has something to move (a failure to save it raises with
nothing moved): the dialog re-previews when that box changes so the figure stays the
button's. The op type is `stack.keep_recipes_only`; the setting change is not
part of its undo. A copy that stays is left out of the metadata union. The
response carries `pictures_staying` (the same stacks the preview counts) and
`ghost_retention`.

**Send `expected_picture_ids` on the real call**, the preview's
`picture_ids_moving`. Keep recipes only is the first mode whose inputs move
while the dialog is open (a background finder writes a thumbnail, an import
covers an instance hash, a model reaches the shelf), so a plan that has **grown**
is a **409** that moves nothing: preview again and re-confirm. A plan that
shrank still runs. At least one id list must be non-empty (400 otherwise); they are
unioned, and **the unit is the stack**, any picture named pulls in its whole
stack, so a partial selection inside a stack collapses the whole stack. Loose
pictures name no stack and are ignored.

**2000 ids per request, counted before de-duplication and shared by the two
lists.** No list may carry more than 2000 entries and the two together may not
exceed 2000 (400 either way). Both halves of that used to be looser: the cap was
applied to the de-duplicated set, so a body of repeats passed, and it was applied
per list, so one request carried 4000.

**`batch_id` must be client-namespaced** (`cli-` plus 4-76 of `A-Z a-z 0-9 _ -`)
or the request is a 400, the same rule the `/dedup/*` routes and the
`X-Operation-Batch-Id` header enforce, from the same helper
(`pixlstash/utils/request_origin.py::require_client_batch_id`). Omit it and the
server mints an `srv-…`. It is the undo handle, so an unvalidated one lets a
caller graft its rows into another batch and reverse more than the user did.
Whichever way it is sent, a request that would add to a batch after another
undoable change was recorded is refused with **409** before it writes anything,
since the batch would no longer be one undo step; the requests already applied
stay one undo step. A dry run writes nothing and is not refused.

Shapes and rules the frontend depends on:

- **Every figure in the dialog comes from the preview, and only from it.** The
  headline and the button label must render from the *same computed value*, not
  merely the same endpoint. While the preview is in flight or has failed, show
  an en dash and disable the confirm: never a zero, never a stale number.
- **The stack buckets are disjoint and sum to `stacks_selected`:**
  `stacks_eligible + stacks_skipped_locked + stacks_skipped_character_on_copy +
  stacks_skipped_single_member`. Do not derive one by subtracting the others;
  the server counts each directly and refuses to answer if the sum breaks.
  `unknown_stack_ids` is *outside* the arithmetic (those are not stacks).
- **The headline is `pictures_moving`**, computed over the eligible stacks only,
  so it never includes a skipped stack's members. `picture_ids_moving` is the id
  list behind it, for marking cards.
- **`covers_gaining_metadata` is a union, not a sum**, of
  `covers_gaining_tags` and `covers_gaining_score`: a cover can gain both.
- **`bytes_held_by_copies` is held, not freed.** Never render it as freed,
  reclaimed or saved space, and never as a figure block; it is a *sentence*
  about what could later be reclaimed. Nothing is freed until the Scrapheap is
  emptied, and `scrapheap_retention_days: null` means **never** (the default on
  a fresh install), so the retention copy must branch on this value rather than
  hardcode "30 days". `originals_deleted_from_disk` is always `0` and should be
  stated out loud, exactly as the sibling delete-forever dialog states its own
  zero.
- **`reference_folder_pictures_moving` is a SUBSET of `pictures_moving`,** not a
  fourth bucket: those rows move like any other, but their files are
  user-managed and are not touched.
- **`stacks[]` carries one row per selected stack**, eligible and skipped alike,
  each with `stack_id`, `cover_picture_id`, `member_count`,
  `copy_picture_ids` (empty when skipped), `eligible`, `skip_reason`,
  `locked_sets` and `lost_characters`. Rows and headline come from the same
  read, which is the property the auto-stack dialog lacked when it reported "62
  stacks to create" for work that would create 3.
- **`skip_reason` is a closed vocabulary:** `set_locked` (a live member is
  frozen by a locked picture set: the **whole** stack is refused, with
  `locked_sets` naming what to unlock), `character_only_on_copy` (a character
  link sits only on a copy, with `lost_characters` naming it), `single_member`.
  Menu state follows the shipped `Delete` item: disabled with the lock reason
  only when **every** selected stack is locked; otherwise enabled, with the
  dialog reporting the skips.
- **The mutation's response mirrors the preview** field-for-field where they
  overlap (`stacks_collapsed` == `stacks_eligible`, `pictures_moved` ==
  `pictures_moving`, and so on), plus `tags_added`, `scores_lifted` and
  `batch_id`. The skipped lists come back as **rows**, not counts, so the
  receipt's second sentence can name what was skipped.
- **`batch_id` is the undo handle** for `POST /operations/batches/{batch_id}/undo`;
  the whole call is one `stack.keep_cover_only` operation, so one `Ctrl+Z`
  reverses every stack it collapsed. It is `null` when nothing was collapsed.
- **No `confirm_token` and no type-to-confirm.** Those are reserved for
  destroying an on-disk original. Cancel is focused by default and plain `Enter`
  does not accept, deliberately inverting the app's dialog convention because
  users arrive with `Enter` under their finger from the queue's verdict keys.

**The collapse announces two things, and the second one was missing** (fixed
2026-08-02). The copies leave, and the covers' **stack membership** changes: a
cover that led a stack of five now leads nothing live, and a card renders that
number as its stack badge.

- The copies are `removed`, the covers are `updated`. **Never merged**: telling
  the grid a scrapheaped picture was merely updated leaves a 404-clickable card.
- The covers' announcement is **unconditional** (gated only on something having
  moved) and carries `fields: ["stack_count"]`. It used to be gated on
  `tags_added or scores_lifted`, which tests the wrong property: a collapse
  whose metadata union found nothing new said nothing at all about the cover, so
  every view went on drawing a stack of five around a picture that was alone.
- The metadata union keeps its **own** `updated` event, with no `fields`,
  emitted only when it did something. Two events, because narrowing the union's
  announcement to `stack_count` would tell a client sorting by score that the
  change cannot affect its order, which is false.
- **`stack_count` is the field name because it is the derived, listing-only
  value the client re-reads.** The server computes it per stack over the LIVE
  members the caller can see, in the `fields=grid` projection
  (`_enrich_stack_counts`; a share link that sees fewer than two gets 0), and
  `GET /pictures/{id}/metadata` does not carry it at all, so the per-card
  metadata refresh the SPA uses for every other `updated` event cannot repair a
  badge. See §8.2 for the branch that consumes it.
- **`set_ids` rides the same `fields=grid` projection (#3320)** and is also
  listing-only. The SPA patches it at once from its own membership calls
  (`onSetMembershipChange`), not from the per-card metadata refresh. A
  resource-scoped token reads it as `null`. Every membership change (the set
  routes, a set's deletion, a smart set's refresh, an applied move, and the
  undo and redo of any of them) also sends an `updated` event of its own with
  `fields: ["set_ids"]`, naming the pictures whose sets changed; see §8.2.
- **The undo and the redo announce it back**, from
  `operation_log_service._emit`. The surviving members carry no facet diff and
  are therefore not even in the operation's picture list, so they are resolved
  separately (`lifecycle["stack_siblings"]`, computed in the restore's own
  session after `delete_emptied_stacks`) and get the same
  `fields: ["stack_count"]` announcement. That rule is general, not
  keep-cover-only's: any lifecycle move changes the live count of every stack it
  touched.
- **The stacks routes announce membership** (#3681): `POST /stacks` (create,
  append, merge), `POST /stacks/{id}/members` and `DELETE /stacks/{id}/members`
  (remove, dissolve) emit `CHANGED_PICTURES` with
  `fields: ["stack_count", "stack_id"]`, `change_kind: "updated"` and the
  request's origin envelope. The ids are every row of the affected stack,
  Scrapheap members included: for a create, the resulting stack; for a removal,
  the stack as it was before the change. `stack_id` tells the SPA that cards must
  fold or appear, which a badge patch cannot do (§8.2).
- **The reorder routes announce `fields: ["stack_position"]`** (#4015):
  `PATCH /stacks/{id}/order`, `PATCH /stacks/{id}/members/{picture_id}` and a
  heart that changes a cover (`POST /pictures/favourite`), with the request's
  origin. A move that changes nothing sends nothing. An undo or redo that
  restores a stack sends `["stack_count", "stack_id"]` with
  `origin_client_id: null`, so the tab that pressed it re-reads its grid too.
- **The SPA reorders with `PATCH /stacks/{id}/members/{picture_id}` only**, one
  picture at a time. Sending the whole order from the screen wrote an old order
  back over a newer one (#4015). `/order` stays for API clients.

**The frontend consumer (shipped).** `api/stacks.js` owns both URLs
(`previewKeepCoverOnly` / `keepCoverOnly`); the copy and the two selection
computations are pure functions in `utils/keepCoverOnly.js`;
`KeepCoverOnlyDialog.vue` renders the consent and `ImageGrid.vue` owns the
preview, the run and the ghosting. Five points where the wiring is load-bearing:

- **One computed, two renderings.** `picturesMoving` is `null` until the preview
  lands and drives both the headline block and the confirm label, so the two
  cannot describe different moments even in principle.
- **The confirm acts on the stacks the preview described**, frozen when the
  dialog opened (`keepCoverOnlyTargetStackIds`), never on the live selection
  re-read at confirm time.
- **The menu's stack count and its locked gate are client-side** and only decide
  what is *offered* (`selectedKeepCoverOnlyStacks` /
  `keepCoverOnlyLockReason`); the preview stays authoritative about what
  actually happens.
- **`stack.keep_cover_only` is registered** in `OP_ICONS` (`mdi-layers-minus`)
  and in `DESTRUCTIVE_RULES`, so the receipt inherits the 8s window. The skipped
  rows become the receipt's second sentence via
  `useOperationStore.noteNextReceipt(opType, note)`: the same pill as the move,
  never a competing notice.
- **The badge is reconciled off the WebSocket, in every tab including the acting
  one, never by a refetch.** `runKeepCoverOnly` deliberately does not call
  `debouncedFetchAllGridImages()`: a refetch rebuilds the grid without the
  scrapheaped copies and takes the ghosted tiles, and with them the one-click
  undo they advertise, off the screen. The `stack_count` announcement above
  drives `ImageGrid.refreshStackFacets`, which patches fields only. That is also
  why the acting tab's own echo is not suppressed for this field: it has no
  optimistic local copy of a count only the server can compute, and an undo has
  no local grid op at all.

**Which member is the cover (#3318).** Keep cover only keeps whatever leads,
and three contracts decide that. `PATCH /users/me/config` takes and
`GET` returns `stack_cover_order`: favourite, stars, smart_score, resolution
and `newest` or `oldest`, once each, or `null` for the default. `POST /stacks`
sorts a new or merged stack in the caller's order, once. `POST
/pictures/favourite` with `favourite: true` returns `covers_changed`, one
`{stack_id, picture_id, previous_cover_id}` per stack whose cover moved,
and its `CHANGED_PICTURES` event names the previous covers as well as the
hearted pictures. The grid refetches in place on a non-empty list rather
than patching cards: the leader it shows has changed.

### 2.2b One recipe read, and one graph read (#1313)

Two routes, and the split is by **question**, not by caller:

| Route | Answers | Costs |
|---|---|---|
| `GET /comfyui/pictures/{id}/recipe` | **What the picture was made with** — prompts, models with strengths, settings, seed, the shelf rows, the resolution lock, `workflow_id` (the workflow the picture's variant is in, #1623, or the live manual workflow whose run made it), `workflow_version` (which version of that manual workflow's document made it: the one a PixlStash Run submitted, or the one a ComfyUI-made picture's editor graph equals exactly; null when not known and for an automatic workflow; the version may since have been pruned), `topology_hash` (**derived from the graph this answer shows**, not from the picture's stored column, which describes whichever chunk the extraction pass read). Reads the graph that *executed*; for a picture carrying only the editor `workflow` chunk it rebuilds that into one first (`converted_from_editor_graph: true`), and answers for A1111 pictures through their infotext. | one file read; a ComfyUI `/object_info` read when the pre-flight is asked for, **and for an editor-graph picture either way** (from a one-minute cache); **none for a token that is not the owner's** |
| `GET /comfyui/pictures/{id}/workflow` | **The graph's bytes**, in the editor's format — what Copy, Download and paste-into-ComfyUI need. | one file read |

`?preflight=false` on the recipe read skips the ComfyUI round-trip. The
lightbox's Recipe tab asks that way, because it re-reads on every filmstrip step
and a round-trip per arrow-key is not affordable; the Remix dialog keeps the
default, because it is about to run the recipe and needs to know whether it can.
`preflight.checked` is then `false`, which already means *the question was not
asked* — never that the recipe passed. **The one exception is a picture whose
only graph is the editor `workflow` chunk**: rebuilding that needs
`/object_info`, so without it there is nothing to report at all rather than
merely nothing to judge, and the flag cannot switch the read off. The map is
reused for a minute, so the filmstrip still steps for the cost of one file
read — and the graph is still not *judged* against it, so `preflight.checked`
stays `false` on a request that asked for no check. A ComfyUI that cannot be
reached at all answers `reason: "comfyui_unreachable"` rather than
`"editor_graph"`: one is a machine to start and the other is a fact about the
file, and reporting the second for the first reads as permanent.
A token that is not the owner's has ComfyUI asked nothing, either way: which
of the graph's nodes and models the owner's ComfyUI lacks is not a share
link's to know. Its read answers from the file alone, with `preflight.checked`
`false`, and an editor-graph picture answers `comfyui_unreachable`.

The tab fetches the graph route
separately and **only when the workflow box is opened**: the graph is the one
large thing here.

Field-level rules neither side may drift from:

1. **`seed_text` is what a client prints, never `seed`.** ComfyUI draws seeds up
   to `2**64 - 1`; a JavaScript `Number` loses digits above `2**53`, so
   rendering `seed` shows the wrong seed for about half of real ones. `seed`
   stays a number for the callers that had it.
2. **`model_slots[].model_id` / `.verified` and `inputs` are owner-only.** They
   name rows of the owner's shelf and *other* pictures' ids and content hashes;
   a picture-scoped token is refused those pictures on every other route, so it
   gets the filename and the strength — which are in the graph it can already
   read — and nothing about the library.
3. **`settings` is one dict, from `extract_recipe_extras`.** ComfyUI keys are
   `steps`, `cfg`, `guidance`, `sampler_name`, `scheduler`, `denoise`, `width`,
   `height`; an A1111 picture sends A1111's own names through the same field, so
   a client renders whatever keys arrive rather than branching on `source`.
   **The first node naming a field wins**, which is iteration order, not
   execution order: a graph that samples twice reports one pass's steps beside
   another's CFG, and the block must not be read as "the settings of the pass
   that made this picture".

**`/workflow` carries no recipe fields.** It briefly did, in this branch, before
B5 (#1397) landed the recipe read; serving the same facts twice from two
implementations is how two vocabularies drift permanently apart, so the recipe
half was moved onto `/recipe` and deleted here.

### 2.2c The `/models/workflow-sets` contract (#1438)

One read behind the model shelf's `Workflow set` axis (plus the hand-made set
writes of rule 8 and the verdict writes of rule 9), and the split of work
across the seam is the whole of the contract: **the server resolves the evidence
and groups nothing; the client folds** (rule 9's checks are counted for the
client's unions, never served as a grouping).

| Route | Answers | Costs |
|---|---|---|
| `GET /models/workflow-sets` | **Which shelf models a kept picture or a stored ComfyUI run proves ran together** — one entry per *combination* (the exact model ids one or more recipes or runs bound), with its recipe count, its `history_runs` (finished ComfyUI runs, #1565, counted apart), its picture count and up to three cover thumbnails as `{picture_id, version}`, the workflows its pictures were made with as `workflows: [{id, name, picture_count}]` (most pictures first; a picture in no workflow counts toward none), `last_used_at` (ISO-8601 of its newest kept picture, or null) and `latest: [{picture_id, at}]` (up to ten, newest first), the last three off the same kept pictures as `picture_count`, plus `no_set`: the ids in none of those combinations, i.e. the models **no kept
picture in this library and no stored ComfyUI run used with a base model** (engines excluded - see rule 1). A combination carries `missing: [{name, workflow_ids}]` for base models its recipes load that the shelf does not hold; one with no base model, on the shelf or missing, is listed for *Works with* but drawn as no set. A combination whose only base is missing may have an empty `models`. | two passes over `workflow_recipe_asset` (every row, then only the base-model widget rows for `missing`) and one over `comfyui_history_model`, plus the `workflow_model_fix` and variant-to-workflow reads, plus the `GROUP BY` on recipe and filed key that gives `picture_count` (its sum, so the two cannot disagree), and two `ROW_NUMBER()` windows, one for covers and one for `latest` |

Rules neither side may drift from:

1. **Co-occurrence is evidence; its absence is not.** No combination is withheld
   for lacking a pairing, `no_set` is returned rather than dropped, and a member
   the evidence could only reach through a basename several shelf rows answer to
   carries `ambiguous: true` and is still listed. A ComfyUI run never sets
   `ambiguous`: only unambiguous matches were stored. A client may not render a
   missing companion as incompatible, which is why the *Works with* dialog
   closes with that sentence in as many words.
2. **Membership is not stored and overlaps.** A model appears in every
   combination it has run in; nothing is written, no column on `model` names a
   set, and the answer is derived per request. A client must not cache it as a
   property of a row.
3. **`models` arrives in ONE order and the client reads its head.** Checkpoint,
   then `unknown`, then VAE, text encoder, adapter, engine. The head is the file
   the set is named after, which is how a Flux or Wan set with no `checkpoint`
   row gets a name without the client inventing a second fallback rule. When
   the head is not a checkpoint or `unknown` (or `models` is empty) and
   `missing` is non-empty, the set's base is off the shelf: `headModel` names
   it after `missing[0]` (keyed `missing:<name>`). When `missing` is empty too
   the combination is support files or LoRAs alone: `headModel` returns null
   and the grid draws no card, while *Works with* still reads it. A card's
   name is read through `modelName`, never the raw filename.
4. **The GROUPING is the client's, and the payload stays per-combination.** The
   server proposes no grouping at all: `setGroups` (`utils/workflowSets.js`) unions
   the combinations under each head to make the cards, while the combinations
   themselves stay in hand — `worksWith` needs them to answer a pairwise question
   exactly, since a union would report two VAEs as each other's companions on the
   strength of sharing a checkpoint, and each member's own recipe and picture
   counts come from the combinations that name it. **A client must not collapse
   this payload to unions on the way in.**
5. **Scoped to the ACTIVE library**, unlike `POST /models/companions`, which
   counts every recipe the hub holds. A delete warning must keep a file some
   other library needs; this grid is a picture of what the library in front of
   the reader has made, so a recipe with no kept picture here is not a set.
   **A stored ComfyUI run is the exception (#1565):** a combination with no
   kept picture here and no stored run is not a set, but one with a run is,
   drawn with no cover. `history_runs` is hub-wide because ComfyUI's history
   is a fact about the machine, not about a library; the client marks a card
   "Ran in ComfyUI" when its pictures are 0 and its runs are not. Nothing
   reads ComfyUI's history since #1854, so the stored runs are the ones
   recorded until then and `history_runs` no longer grows.
6. **A cover is two facts, not a path.** `{picture_id, version}`, and the client
   builds the URL with `pictureThumbnailUrl` (`api/pictures.js`). An `<img src>`
   never reaches the Axios interceptor, so a path served from here arrives with
   no `/api/v1` prefix and no share token appended, and the browser asks the page
   origin for a route it does not serve — every cover broken. It is also why this
   route spells no URL of its own beside `routes/workflows.py`'s; that one sends a
   path and pays for it with `workflowCoverUrl` on the client to put it right.
7. **Owner-only, and read once.** It sizes the whole vault one card at a time and
   names a picture per cover, so it is on the shelf's owner tier with no
   per-object scope to narrow it to. The client fetches it when something needs
   it and again after a scan, never on a filter tick.
8. **Hand-made sets ride on the same payload (#1520), living on their
   checkpoint (#1972).** Each combination carries `covered_by` (ids of the
   owner's sets on the checkpoint that heads it), `no_set` omits on-shelf set
   members, and `hand_made` lists the sets, newest first:
   `{id, name, created_at, updated_at, cloned, incomplete, checkpoint_ids,
   picture_count, recipes, history_runs, covers, members, declined, removed,
   added, automatic}`. `members` is what the set HOLDS: every model the
   pictures on its checkpoints ran with (every library's recipes) plus what the
   owner added, minus `declined`, each `{sha256, slot, label, on_shelf, id,
   name, filename, kind, base_model, file_size, origin: pictures|added, stored,
   new, recipes, picture_count}`; `removed` is the models on `declined` the
   pictures would bring in; `automatic` is true while nothing is added or
   removed. They are written by `POST /models/workflow-sets` (201, the set),
   `PATCH` and `DELETE /models/workflow-sets/{set_id}` (the set; `{deleted:
   set}`, its `declined` included), `POST .../{set_id}/members` (`{set, added:
   [sha256], undeclined: [sha256]}`), `POST .../{set_id}/members/remove`
   (`{set, removed: [{sha256, slot, label}]}`), `PUT .../{set_id}/declines`
   (`{sha256: [...]}`, the whole removed list; `{set, previous}`),
   `POST .../{set_id}/merge` (`{set_ids}`; `{set, added, previous_declined,
   was_hidden, merged: [set + hidden]}`, 409 unless every set's checkpoint
   digests match) and `PUT .../{set_id}/seen` (`{sha256: [...]}`; `{seen}`),
   all owner-only. The create also takes `declined` (written in its
   transaction) and `seen` (mark the base seen, for Edit set). The client
   removes a model the pictures brought in through `declines` and one the
   owner added through `members/remove`; `members/remove` on a picture-held
   model declines it too. `cloned` and `replaces` (the key of the card from
   pictures Edit set made it from) are stored and served; the client draws a
   set carrying either in that card's place on the grid. **Undo is the client re-posting what a write
   returned**: a deleted or merged set as a create plus its `declined` (and its
   hide), removed members as `{sha256, slot, label}`, added ones through
   `members/remove`, a list through `declines`. No server-side undo exists. A
   refusal is a 409 whose `detail` is the sentence to show. `picture_count`
   counts this library; `recipes` counts every one. A set whose checkpoint is
   a ComfyUI template's head carries the rest of that template as `offer`
   (#1999; the pictures' offer of #1523 is gone): `source: "template"`,
   `template: {name, title}`, `others` (the templates sharing the head), zero
   counts and no covers, `models` for its files on the shelf the set does not
   already hold and `downloads: [{name, url, directory, slot, sha256}]` for the
   rest. Keep separate puts them in `declines`, a download by its `sha256`.
   **Hidden sets are the ACTIVE library's own (#1869)**:
   the payload carries `hidden_sets` (the set keys this library leaves off the
   grid) and `PUT /models/workflow-sets/hidden` (`{keys: [...], hidden}`) sets
   them, answering `{hidden_sets}` - the whole new list, so a hide needs no
   re-read. A key is the client's own (`model:<head id>`, or `missing:<filename>`
   when the head is off the shelf, `hand:<id>` for a hand-made set), opaque to
   the server; the route is owner-only and writes hub rows only.
   **Hidden models are the active library's own too**: `PUT /models/hidden`
   (`{ids: [...], hidden}`) answers `{hidden_models}`, the whole new list of
   `model.id`s. Every `/adapters` and `/checkpoints` row carries
   `hidden: bool` and this payload carries `hidden_models`. The server never
   drops a hidden row from those lists, since the client also names models
   from them; **the client leaves a hidden model out of anything it offers**
   (the shelf's rows, cards and trays, the rail, the set choosers, the Run
   popup's and Edit LoRAs' pickers), and the server does the same in the
   offers it builds (`model-swap`, `people`).
9. **PixlStash's check and the owner's verdicts ride on it too, keyed by
   `combo_key`** (`docs/ideas/workflow-set-verdicts.md`; backend §25,
   "Workflow sets: PixlStash's check and the owner's verdict"). `set_checks`
   is a list of `{combo_key, member_ids, evidence: {together, checked,
   passing}, check, verdict, suspects, member_verdicts}`: `check` is one of
   `none | pending | too_few | pass | fail | unavailable`, `verdict` is
   `yes | no | null` (the owner's), each suspect is `{model_id, with_failed,
   with_total, without_failed, without_total, verdict}` with `verdict`
   `problem | not_problem | null`, and `member_verdicts` is
   `[{model_id, verdict}]`, every member answered about, suspect today or not.
   **The one place the server reads the client's grouping**, and only to know
   which unions to count: it computes a check for the union `setGroups` draws
   per head (every kind shown, covered combinations left out) and for each
   hand-made set's on-shelf members, and nothing else about the payload
   changes. **The join is the key, never the position**: the client takes the
   member ids it draws, sorts them ascending, joins them with `,` and looks
   that up; a union the `Show` filter shrank has a key that is not served, and
   the card then shows no check, never a neighbour's. The owner answers with
   `PUT /models/workflow-sets/verdicts/{combo_key}` (`{verdict: "yes"|"no"}`)
   and `PUT .../verdicts/{combo_key}/members/{model_id}` (`{verdict:
   "problem"|"not_problem"}`), cleared by `DELETE` on the same paths, all
   owner-only. Each answers `{combo_key, [model_id,] verdict, previous}`;
   writing `previous` back (or `DELETE` when it is null) is the undo. A
   non-canonical key or a wrong verdict word is a 422; a `model_id` not in the
   key is a 404, and so is an id not on the shelf when recording (clearing
   skips that check, so an answer naming a model that left can still go). A verdict belongs to its exact key:
   members change, no verdict, and the server clears nothing. The model's own
   shelf row (`GET /adapters`, `GET /adapters/{sha256}`, `GET /checkpoints`)
   carries `set_verdicts: [{combo_key, names, verdict}]`, the owner's member
   answers about that model, `names` being the set's members in shelf names,
   base model first.
   The same rows carry `hash_pending: bool` beside `sha256`. A null `sha256`
   with `hash_pending` true is a file the hash worker has not read yet; with
   it false the row never gets a hash (an engine, or an entry in a folder
   PixlStash declares, where a cached HuggingFace repo is a directory), so a
   set can never keep it and **the client must not say it is still hashing**:
   the Models rail leaves such a row out.
   The same rows carry `trigger_words` as a **list** (it was a JSON string
   before trigger words could be set) and `trigger_words_source`: `recorded`
   for what the file or the owner stored, `character` when the list is the name
   of the person the model is attached to standing in for a word nobody
   recorded, null when it is empty. `PATCH /models` takes `trigger_words` as
   the complete list. `[]` is "this model needs no trigger word" and sticks:
   no default and no later scan overrules it. `null` is "not set", which
   brings the person default back. An editor may show a `character` default but
   must not write it back unchanged, or the name is stored and stops following
   a rename.
   The same rows carry `suggested_kind`, `suggested_by`, `suggested_fields`
   and `kind_decided` (#1962, backend §25.11): the kind every recorded
   workflow loading a checkpoint or Unclassified model loads it as, and
   whether a person has decided its kind. The client offers the suggestion
   only while `kind_decided` is false. Any `file_kind` write on `PATCH /models`
   sets it; `suggest_kind: false` sets it alone and `suggest_kind: true`
   clears it (`null` is a 400); sent beside `file_kind`, `suggest_kind`
   decides the mark.
10. **The New workflow set picker reads its own route (#1999, #2001).**
   `GET /models/workflow-templates` answers `{version, comfyui_version, rows,
   new_ready}`: ComfyUI's templates from the list PixlStash ships, one row per
   head file (`{key, variants}`, the default variant first). A variant carries
   `files` (each `{name, url, directory, slot, on_shelf, model_id,
   shelf_filename, other_quant, file_size}`, `other_quant` naming the shelf
   file when only another quant matched), `on_shelf`, `complete`,
   `covered_by` (`{id, name}` of the set covering it, or null), `new`, and
   `needs_comfyui` when the configured ComfyUI is older than it wants. The
   sets read carries only `templates_new_ready`, the tile's count. The create
   is `POST /models/workflow-sets` with `template` (the variant's `name`) and
   the on-shelf files as `{model_id, slot}` members; the set serves `template`
   back, its delete snapshot too, and the client's undo of a delete re-posts
   it. Owner-only and read on every open of the picker, never cached.

### 2.3 The `/workflows` contract

The Workflows view (implementation plan §F1/§F2, the v1.12 grid and its
writes, and since #1623 one entry per WORKFLOW rather than per card: the card
key is internal storage and no path, body or answer names it). Running a
workflow is the run route further down this section. **Removed by #1623**:
`PUT /workflows/{key}/slots`, `PUT /workflows/{key}/lora-promotion`,
`POST /workflows/{key}/unstack`, `POST /workflows/stacks`,
`PUT /workflows/stacks/{id}/order` and `POST /workflows/stacks/{id}/unstack`,
and later `POST /workflows/merge` and `POST /workflows/{id}/split` (workflows
are automatic; nothing moves a topology between them). Forgetting ghosts is not here either: it is two
purges beside the retention setting,
`DELETE /server-config/ghost-retention/ghosts` and
`.../model-ghosts?expected=N`, whose counts `GET /server-config/ghost-retention`
returns as `picture_ghosts` and `model_ghosts` (Settings › Recovery,
`GhostsSection`). The client sends the model count it showed as `expected`,
and a `409` means the set changed and nothing was forgotten.

| Route | Purpose | Response |
|---|---|---|
| `GET /api/v1/workflows?include_hidden=&include_one_offs=` | The Workflows grid: one entry per WORKFLOW, in cover-rank order (#1623) | `{cards: [WorkflowCard], one_offs, hidden, successors}`. `successors` is `{[retired id]: id}` from `workflow_id_successor`: what every `renamed` map of `workflows_changed` said, so a tab whose socket was down follows its selection on the re-read. An entry is `{id, name, type, type_label, reference_inputs, sheet_layout, imported, manual, from_name, origin_category, built_in, versions, version, version_at, hidden, models, loras, picture_count, rating, rating_counts, covers, saved_recipe_count, defaults, base_topology, topologies, specials, variant_count, last_used, created_at, changed_at, rank, ghosts, model_ghosts, recipe_values, default_recipe}`. `id` is the workflow id, opaque to the client: `auto:<64 hex>` (a digest of its core and its base-model families) for an automatic workflow, or `manual:<uuid hex>` for a **manual** one - a stored document of its own (imported, a built-in, a duplicate, fixed copy, clone, LoRA edit or extracted recipe), never grouped with another. `type` is `txt2img`, `img2img`, `inpaint`, `outpaint`, `upscale`, `video` (a graph that saves a video or animation, whatever its latent; tested first), `detailer` (a manual workflow whose file declares it, `"pixlstash_workflow_type": "detailer"`: the face detailers Detail face lists, which their nodes alone read as `inpaint`) or null, and `type_label` is it in words (`Video`). `reference_inputs` is how many pictures a **manual** workflow's graph reads as a reference while every sampler starts from an empty latent (so a run can draw at a size of its own from them: what a character sheet drawn from a reference needs, #2679); 0 for an automatic workflow, whose edges are not stored. `sheet_layout` is whether a **manual** workflow's graph encodes its prompt with ComfyUI-PixlStash's Layout Text Encode, so it draws a character sheet's layout prompt as regions on any model (what `sheet-copy` makes of a text-to-image workflow); false for an automatic one. `manual: bool` says which (the card's "Manual" badge), and `from_name: string | null` names the workflow or recipe a manual one was made from, as it was called then ("from <name>"; null for an import). `built_in: bool` says the workflow is one PixlStash ships, stored from its built-in file (a `builtin` origin row); the outfit, location and prop sheet steps list those first. `origin_category` is the Workflows view's origin filter: `comfyui` for a manual workflow an earlier build pulled from ComfyUI's saved workflows (`origin` `pull`; nothing is pulled since #1854, so no new workflow gets it, and it is how the ones left behind are listed together to select and delete), `pictures` for an automatic one, `own` for every other manual one (import, inbox, built-in, duplicate, fixed copy, clone, chain edit, extract). `versions` is how many versions of a manual workflow's document are kept (a graph saved over a workflow is a new version of it, never a new workflow; version 1 and the newest 49 are kept), `version` the current one's number (numbers are never reused, so past 50 it is more than `versions`) and `version_at` when it was stored; `1`, `1` and null for an automatic workflow. A manual workflow has `topologies: []`, `base_topology: null` and `variant_count: 0`; its `models` and `loras` are read off its document (a slot carries no `slot_label` there), and its counts, rating, covers and `recipe_values` are the pictures its own runs made (`picture.run_workflow_id`), which no automatic workflow counts while it lives. Its default recipe is its document's own values, addressed by its own slot labels (never `core:`). **Every figure is the whole workflow's**: counts, rating, covers, `ghosts` and `model_ghosts` over every variant of every topology in it; `models` and `loras` are its **base card's** slots (the base topology - one this library has kept pictures of, then most stages, then LoRA loaders, then kept pictures, so per library - and its busiest card), and a LoRA slot carries no `name`, because which LoRA fills it is the recipe's business. Where those slots hold no base-model slot at all (the slot list is cached per topology off one variant, and a blank or pre-#1416 shelf loader leaves none), the base model named by most of the workflow's variants (a shelf id the shelf no longer holds names none) is added with no `slot_label`; a base-model slot whose name is null (forgotten) is left as it is. `recipe_values: {checkpoints: [{name, pictures}], loras: [{name, pictures}]}` is what the workflow's kept pictures used, most used first, each `name` spelled as the picture listing's `comfyui_model` / `comfyui_lora` filters take it, so `GET /pictures?workflow=<id>&comfyui_model=<name>` lists exactly the pictures counted. `topologies` (sorted) is every graph shape the workflow holds. `default_recipe` and `defaults` are **null and empty on this route** (the recipe samples stored runs per workflow) and filled on the detail route and every write's answer. **Gone since #1623**: `key`, `member_keys`, `members`, `stack_id`, `stack_size`, `differs_by`, `differs_by_detail`, `topology_hash`, `recipe_loras` and each slot's `mark`. An automatic workflow with no picture and no saved recipe whose every file data step 7 made a live manual workflow is that manual workflow's twin and is **never listed or counted** (#1720); it still opens on the detail route. The two flags widen what is LISTED, never what is counted: `one_offs` and `hidden` (decided per workflow, `hidden` from `workflow_group_attr`) are taken over the same sets whatever the flags say. `hidden` on an entry is true on this route only for one `include_hidden` let in, and **on the detail route it is always the workflow's own state**. **`name` is never null**: the owner's name, else the workflow FILE of its base card (else of any of its cards) without its extension, else `"<model>: <Type> + <post-processing>"` built from the base card's base models as the model shelf names them (every named slot of its first base kind, joined ` + ` and each name once, so a Wan 2.2 pair reads `Wan 2.2 High + Wan 2.2 Low: Video`; which loader holds which file is never claimed), else `"<Type> + <post-processing>"`, else `"Workflow"`; generated names that collide first gain the core traits not every one of them shares (` + Two-Pass`, ` + Refine`, ` + Model per Pass`, ` + Likeness Gate`, ` + 2 References`; #1722), and whatever still collides is numbered `(2)`, `(3)`, the workflows the grid draws by default first and then in id order, so the one on screen is never "(2)" of a hidden sibling or a one-off. **Two names that differ only by their stages collide** (`Text to Image` and `Text to Image + Upscale`): a stage is on or off per run, so the trait is what tells them apart. A name that does not collide never carries a trait, and a typed negative prompt is never one (core rule v5 groups it with a zeroed one). `specials` is the base topology's, from `upscale`, `face_detailer`, `seed_variance` and `intermediate_save` (the last two are never printed in a generated name): null is "not read yet", `[]` is "read, has none". Every slot carries `title`, the shelf's name for the file, which a client shows in preference to `name`. Every slot also carries `filename`, the value its recipe recorded (null on a recipe's LoRA slot and where nothing was recorded, but kept on a shelf loader whose id the shelf no longer holds, whose `name` is null), spelled as `default_recipe.models[].filename` spells it, so a client matches a recipe model to its slot by that value rather than by a derived name. A shelf loader's slot (`checkpoint_id`) is named by the shelf file its id names, never by the id, and its `name` is null (forgotten) once the shelf does not hold it. `covers` are `{url, picture_id, thumbnail_width, thumbnail_height, square_crop_x, square_crop_y, square_crop_side, superseded}`, `url` API-relative, the crop fields independently nullable |
| `GET /api/v1/workflows/{workflow_id}` | One workflow opened | `{card, notes, hidden, variants: [WorkflowVariant], pins, graph_base_models, model_fixes, kind_offers}`. `card` carries `default_recipe: {sampled, models: [{address, kind, filename, provenance, shelf_filename}], loras: [{asset, filename, sha256, strength, provenance}], values: [WorkflowDefault], stages: {stage: bool}}` and `defaults` = its `values`. An address is `<slot_label>/<input_name>`, the slot label a `core:<label>` every topology of the workflow shares or a base-topology label for a stage node; `provenance` is `best`, `all` or `edited`; on a shelf loader (`checkpoint_id`) `filename` is the shelf row id a run writes back and `shelf_filename` the file it names, `(model no longer on the shelf)` when the shelf has no such row, or null when the row has no file to name (and on every other loader); `stages` names each optional stage the base graph has and whether the recipe runs it, and `stage_details: {stage: text}` says which kind a stage is where it can be several (`upscale`: "Upscale model (4x-ultrasharp)", "Ultimate SD Upscale (…)", "Latent upscale and second pass", "Resize"); the Workflow tab shows it as a tooltip on the stage's name and the Run popup beside its checkbox. `variants` is every variant of every topology; a variant's `assets: [{widget, name, shelf_filename}]` keep the recorded value as `name`, and on a shelf loader `shelf_filename` names the file the id names, as on the default recipe. `pins` (`workflow_group_pins`) is `null` when nobody has pinned and `[]` when everything is unpinned. `graph_base_models` is filled only when `models` name no base model, read off the base card's runnable graph; a shelf loader's id there is served as the file it names; for a row the shelf no longer holds or holds without a file, the file the same node names in the source picture's editor `workflow` graph; else the same `(model no longer on the shelf)` / `(unnamed shelf model)` words. `model_fixes` are the base topology's. `kind_offers: [{address, model_id, file_kind, suggested_kind, suggested_by, suggested_fields}]` (#1962) are the default-recipe loaders whose shelf model the shelf files as a checkpoint or Unclassified while every workflow loads it as the kind that loader takes, until a person decides its kind. A malformed id is a 422 (a card key included), an unknown one a 404 |
| `GET /api/v1/workflows/{workflow_id}/pictures?limit=` | Ids for one workflow's pictures, newest first | `[int]` |

The writes, every one of them `OWNER_ONLY` and every one of them raising a
`workflows_changed` event naming workflow ids (§8) on the way out:

| Route | Purpose | Body → Response |
|---|---|---|
| `PATCH /api/v1/workflows/{workflow_id}` | Name, notes, hidden (`workflow_group_attr`); whether its custom thumbnail is pinned (`workflow_thumbnail`) | `{name?, notes?, hidden?, thumbnail_pinned?}` → the opened workflow. Fields **not sent** stand; an explicit `null` name or notes clears it; `thumbnail_pinned` on a workflow with no thumbnail is `409` |
| `POST /api/v1/workflows/{workflow_id}/thumbnail` | A custom thumbnail for the card | multipart `file` (PNG, JPEG or WebP, checked by its bytes, at most 2 MB) → the opened workflow, its `card.thumbnail` pinned; `400` for anything else. Stored in the hub's icon store and served by `GET /model-icons/{sha256}`: `card.thumbnail.url` is that path, API-relative like a cover's. The API sends `thumbnail` whatever the picture count; showing an unpinned one only while `picture_count` is 0 is the client's rule (`WorkflowCard.vue`). A duplicate does not take the thumbnail with it |
| `GET /api/v1/workflows/{workflow_id}/lora-summary` | The workflow's LoRAs (the inspector's pile) | `?cover=<picture id>` → `{workflow_id, pictures, shared: [LoraUse], varying: [LoraUse], without: LoraUse \| null, cover_asset}`, a `LoraUse` being `{asset, filename, name, on_shelf, sha256, pictures, picture_ids}`, `sha256` the one shelf LoRA file it resolves to by content digest (null when the shelf holds none, or several files answer), which is exactly what `PUT …/default-lora` accepts. `shared` is in every kept picture of the workflow; `varying` is the rest, most pictures first; `without` the pictures that loaded none of `varying` (its `asset` is empty). `asset` is the stored graphs' `asset:<sha256>` reference, which the picture listing's `workflow_lora` takes; `filename`/`name` are null for a forgotten name. `workflow_lora` on the listing only narrows `workflow`: alone, or not an `asset:` reference, it matches nothing |
| `PUT /api/v1/workflows/{workflow_id}/model-fix` | Replace a model the workflow's base graph loads (a missing checkpoint, VAE or text encoder), or undo that | `{was, now, slot_kind?}` → the opened workflow; `now: null` undoes. `was` is the file as the graph names it, `now` a **checkpoint, VAE or text encoder** on the shelf, stored in the shelf's spelling (404 otherwise). **The shelf kind of `now` is the kind of slot it fixes** (`workflow_identity.model_fix_kind`: a base-model widget, `vae_name`, or a `clip_name*` on anything but a CLIP vision loader), so a same-named file in a slot of another kind is never rewritten. The cover flag reads the widget-keyed asset rows, and confirms a `clip_name` match against the variant's stored slots, so a CLIP vision loader holding a replaced text encoder's file name is not flagged. `slot_kind` (`checkpoint` \| `vae` \| `text_encoder`) may say it too: 422 when `now` is not of that kind, and an undo carrying it undoes only that kind. 409 when no variant of the workflow's graph loads `was` in a slot of that kind, or when another original is already replaced by `now` in that slot; 422 when both name one file. A `was` that is itself a replacement is resolved to the original it replaced, so fixes never chain. Where cards merge onto the fixed one, **its** name, pins and defaults win; undoing does not bring back the attributes of a card that merged into it. **The card keeps its pictures**: the fix is keyed per topology and slot, so a sibling card of the same graph with the replacement in that slot folds onto the original's key too, and a digest (`ckpt_sha256`) or shelf-id slot cannot be fixed this way (`workflow_model_fix`), and `workflow_cards.fixed_slots` reads the replacement as the original in the card key, so pictures made with `now` are filed on this card and the topology's cards are re-keyed in one transaction, as a slot flip does. A run and `GET …/graph` load `now` wherever the graph names `was` (matched by file, not folder), reported in `substitutions`. **Where ComfyUI does not list `now` for that loader** (not in its model folders, or a file type it cannot read), a VAE or text encoder fix swaps the loader node for `PixlStashVAELoader` / `PixlStashCLIPLoader`, node id and links kept, addressing the files by shelf SHA-256 (a Dual loader's two onto `clip_sha256` / `clip_sha256_2`, its `type` carried over; #1605). Refused, leaving the file missing, for a GGUF file, a file the hasher has not read, a Triple loader, an output past the first in use, a `type` our node does not list, or a ComfyUI without ComfyUI-PixlStash. A checkpoint fix is never swapped here: one ComfyUI does not list is written anyway where the run would load it off the shelf through `PixlStashCheckpointLoader` (the pack's loader present with its `shelf` widget, ComfyUI on this computer, one shelf row with a present copy, and a `weight_dtype` cast only where the pack's loader has that widget; no digest needed), and the run swaps that loader in as it does for any shelf checkpoint ComfyUI lacks. The swap is recorded (`workflow_loader_swap`) when the graph is submitted or opened in ComfyUI, never by a preflight, on the graph as sent (after the saver swap and any repair), so the swapped graph's pictures card here too. The shelf file must have a digest and a present copy. The detail carries `model_fixes: [{slot_label, was, now, slot_kind}]`, `slot_kind` naming the Workflow tab row (Checkpoint, VAE, Text encoder) the fix belongs to; each cover carries `superseded: true` when its picture was made with `was`, and such covers sort after every other (the card draws no mark for it since #1850, and the Workflow tab no longer shows or writes a fix: its only frontend caller is the Models shelf's *Replace missing…*). The fix acts on the base topology and re-keys its cards internally; the workflow keeps its id |
| `PUT /api/v1/workflows/{workflow_id}/default-lora` | One of the workflow's LoRAs in or out of its default recipe (#1653, the pile's *Add to default*) | `{asset, include, strength?}` → the opened workflow. `asset` is the `asset:<sha256>` reference `lora-summary` lists (a hash of the file's NAME, not its content: the default recipe's `loras[].asset` is the same reference, and is what a client joins the two on, never `sha256`); it must be one of this workflow's pictures' LoRAs (404 otherwise) and have a `sha256` in `lora-summary`, the same resolution (409 otherwise: not on the shelf, or the shelf cannot tell which file). `include: true` stores `lora:<sha256>` at `strength`, else the strength most used by the runs that loaded it (up to 200, newest first), else 1; `false` stores `off`; `null` drops the edit, which may name it by `sha256` (the default recipe's `loras[].sha256`) in place of `asset`, so an edit stays removable after its file leaves the shelf (404 when there is no such edit). Every other default row stands |
| `PUT /api/v1/workflows/{workflow_id}/defaults` | The default recipe's PARAMETER edits, whole (`workflow_group_default`) | `{defaults: [{slot_label, input_name, value, name?}]}` → the opened workflow, the values back as `provenance: "edited"` in `default_recipe.values`. `name` is what the parameter is shown as (`workflow_group_parameter_name`, served back as `WorkflowDefault.name`): left out, a stored name stands; `""` clears it; a row left out of the set takes its name with it. Stored as text and served as the value a graph takes (`30` → `30`, `true` → `true`), and text stays text (`"1024"` → `"1024"`). An address naming a model loader's file or a `lora:` is a 422, and those rows (the default recipe's models and LoRAs, which the conversion writes) are never touched by this write |
| `GET /api/v1/workflows/{workflow_id}/form-inputs` | The graph inputs a parameter can be made of (Expose a parameter, and the drop-down options of the parameter rows) | → `{nodes: [{node_id, title, class_type, inputs: [{slot_label, input_name, value, kind, options, exposed}]}]}`. Every literal input a run sets by address, less the prompts, seeds, picture batch, picture loaders, model and LoRA loaders, the save node, text credentials and text of several lines. `kind` is `number` \| `text` \| `boolean` \| `choice` from ComfyUI's `object_info` and `options` a choice's list; both null where ComfyUI did not answer, does not know the node, or declares a list it names no choices of. `exposed` marks an input that is a `default_recipe.values` row already; any other becomes one by naming its `slot_label` / `input_name` in `PUT …/defaults` (the row then carries `exposed: true`, and a later write without it removes the row), and is asked for by the Run form once `PUT …/pins` names it. `node_id` is for display only. 409 with no graph, 400 for a graph that will not reduce |
| `PUT /api/v1/workflows/{workflow_id}/pins` | The pinned parameters, whole (`workflow_group_pins`, stored as addresses) | `{pins: [{slot_label, input_name}] \| null}` → the same. `[]` is everything unpinned, `null` forgets the choice |
| `PUT /api/v1/workflows/{workflow_id}/inputs` | The picture-input setup, whole, **per library** (`workflow_group_picture_input`) | `{inputs: [{slot_label, input_name, mode, pixel_sha?, picture_id?}]}` → the same, each pin as the `pixel_sha` stored. `mode: "fixed"` must carry a `pixel_sha` or a `picture_id` (422 otherwise); a `picture_id` is stored as that picture's content, and one that is not a kept picture is a 400; 503 when no library is open. **It replaces the whole set, so a client writes back only a set it has read**: every run pre-flight returns it as `RunGroup.picture_inputs` (#1457) A run reads the setup back by workflow and puts a `core:` address on the run graph's own slot label before filling it |

Running a workflow (v1.12 B7), also `OWNER_ONLY` — which is **narrower** than
the `PICTURE_SCOPED` run routes in `comfyui.py`, because a workflow is a
whole-library identity rather than one caller's picture. Neither route raises
`workflows_changed`: a run makes a picture, and the workflow it ran is
unchanged.

| Route | Purpose | Body → Response |
|---|---|---|
| `POST /api/v1/workflows/run/preflight[?cached=true]` | What a run would do, doing none of it | The body below → `{ok, runs, groups: [RunGroup]}`. `cached=true` judges against ComfyUI's `/object_info` as last read (a minute at most) instead of reading it again: for a screen that only draws the answer (the Workflow tab's missing-model mark, asked on every selection), never for the check before a run. A group of a manual workflow carries `workflow_version`, the version of its document it runs (after Run's check against ComfyUI), which the run's pictures record (`picture.run_workflow_version`); null for an automatic one |
| `POST /api/v1/workflows/run` | Run it. The body's `waited` (#1850, a `WorkflowChanges` or absent) is what waited on the workflow as the caller read it when it laid its form: the `waiting` of the `GET …/changes` the Run popup read on open, whole. It is a statement and not a write (what waits is not changed), validated as any `WorkflowChanges`, and kept with `ran` as what the run saw, so a later save with `from_run` keeps a change made after that read (in another window, before Run was pressed) and clears only what the run saw. Absent (an API or MCP caller), what waits when the run arrives is taken as seen; `{}` says nothing waited. Read only for a run of a workflow by itself (`workflow_id`): ignored with pictures or a saved recipe, which keep no run's set, and by the pre-flight; not remembered where what waits is stale by then | The same body → `{status, runs, groups, prompts: [{workflow_id, run_id, prompt_id, status}], error}`, each prompt `status` `queued` (sent to ComfyUI) or `waiting` (held by PixlStash until the GPU has room, `prompt_id` null; §11.3); `status: "refused"` with `prompts: []` when nothing was submittable, and `status: "partial"` with `error` (why the next submission was not queued) when ComfyUI stopped taking a batch part-way |
| `POST /api/v1/workflows/run/opening` | Hold a run for the owner's ComfyUI to open: the Run popup's *Open in ComfyUI*. Owner-only | The run's body → `{opening, workflow_id}`. Builds the graph that run would submit, as `GET …/graph` builds the workflow's own (Run's plan with none of Run's repairs, ComfyUI-PixlStash nodes in place of the stock ones as `?pixlstash_nodes=true` puts them, credential widgets blanked), with the run in it: prompt, values, models, LoRAs, stages, and the seed (`fixed`: the one sent; `new`: a fresh one; `keep`: the graph's own, or the one picture's). The pictures it puts in are uploaded into ComfyUI's input folder as a run uploads them, where the run would not be refused; a selection feeding an input opens with its first picture. Where the pack's Picture Loader goes in, it names the picture the run put in that input, also over a picture pinned to it: the request's own pick beats a pin in a run, and so here. `count`, `stack`, `destination` and `label` are read by nothing. The graph is held **in memory** for ten minutes (eight at most, the oldest dropped; a restart forgets them) under `opening`, 32 hex characters, and `GET /api/v1/workflows/{workflow_id}/graph?run=<opening>` answers it. The app then opens ComfyUI at `?pixlstash_run=<opening>&pixlstash_of=<workflow_id>`, which the ComfyUI-PixlStash node's `open_run.js` reads. Nothing is queued or stored, and no event is raised. `400` for a body that comes to several workflows (pictures of several, with no `target`), `409` where there is no graph to open, and the run's own `400`/`404`/`422` for a body that cannot be read |
| `GET /api/v1/workflows/runs/{prompt_id}` | How one of those runs stands (#1839), by its `run_id` or its `prompt_id`. Owner-only | → `{run_id, prompt_id, status, message, stopped, picture_ids, code}`: `status` is `waiting` (held for the GPU, §11.3), `running`, `completed` (with the pictures it added) or `failed`, whose `message` is the sentence the app shows (the node that failed and why) and  whose `stopped` is true for a run that was interrupted, taken off ComfyUI's queue or cancelled while it waited; `code` is `vram_oom` for a run that ran out of GPU memory. A `completed` run's `message` is null unless it made a picture the library already had: exact duplicates are not imported twice, so a run repeated on its own seed adds nothing and says so there. Kept in memory for the newest 500 runs; 404 for a prompt nobody queued here and for a run started in another library. MCP's `run_workflow` polls it and answers with it; the SPA hears the same ending as a `plugin_progress` event (§8) |
| `GET /api/v1/workers/progress` → `finished` | The runs that ended (#2050): the Tasks tab's Finished group, read on the poll the panel already makes. Owner-only (`[]` for any other token), this library's only | `[{id, workflow_id, label, ended_at, status, message, made, picture_ids, offer}]`, newest first, one per workflow per `POST /workflows/run` and listed once every run of it has ended. `id` is the batch's (its first run's `run_id`); `status` is `completed` if any run completed, else `failed` with `message`; `made` counts the pictures it imported and `picture_ids` are those still in the library. `offer` is true for the batch the workflow's kept run set (`ran` on `GET …/changes`) was made with, while that set applies: the row the Save / Save as new offer is drawn on. Stored in the hub, so it survives a restart: the newest 10 without an offer from the last 2 hours, and a batch with an offer until its set goes. A run lost to a restart reads `failed` with a sentence saying so. `null` when the server could not read them: keep what is shown |
| `DELETE /api/v1/workflows/runs/{run_id}` | Dismiss one finished run of this library, by `finished`'s `id`. Owner-only | `{cleared, workflow_id}`: the batch is forgotten and, in the same step, the run set its workflow kept from it (`workflow_id`, null when it kept none; `CHANGED_WORKFLOWS` names it). One already gone answers `cleared: 0`. Nothing asks first: each picture's recipe still holds what the run was made with |
| `DELETE /api/v1/workflows/runs` | The Finished group's Clear finished. Owner-only | `{cleared, workflow_id: null}`: every run `finished` lists is forgotten, each with the run set its workflow kept from it, as its own dismiss would (`CHANGED_WORKFLOWS` names those workflows) |

The body, identical on both: **exactly one source** — `picture_ids`,
`saved_recipe_id` or `workflow_id` (400 otherwise; `workflow_key` is no longer a
source, #1623) — plus an optional `target` workflow id that runs *that*
workflow instead over the pictures selected. A `workflow_id` or `target` runs
the workflow's base graph with its default recipe applied under the request; a
run of pictures alone runs each picture's own graph with no workflow default.
Each `RunGroup` carries `workflow_id`: the one named, or the workflow of the
picture's variant (null for a picture in none). Then `prompt`, `negative`, `loras: [{node_id, field, sha256,
strength_model?, strength_clip?}]` (**one slot is a node AND a field**, so a
stacker's `lora_name_1` and `lora_name_2` are two slots), `values:
[{slot_label, input_name, value}]` addressed the way a card's defaults are,
`count`, `seed_mode: "new" | "keep" | "fixed"` with `seed`,
`destination: {set_id?, project_id?, character_id?}`, `character_id`,
`character_ids`, `inputs:
[{slot_label, input_name, picture_id}]`, `replay`, `stack`, `selection`,
`extend`, `expression`, `faces` and `allow_unchecked`.

**`selection` is where on the picture the run changes** (the lightbox Edit
tab's Paint tools): `{version: 1, steps: [...], refine: {grow, feather,
fill_holes}}`, the same JSON `POST /pictures/{id}/mask` renders as the Edit
tab's preview (`services/edit_selection.py` holds the schema). It runs on
exactly one picture (422 otherwise: a hand selection belongs to the picture it
was drawn on). The server renders it and uploads that picture as a PNG with
the mask in its alpha channel, which `LoadImage` and the ComfyUI-PixlStash
picture loader both hand on as `MASK` (`1 - alpha`); a PixlStash loader fed
the picture becomes a `LoadImage` of the upload, since it would fetch the
picture without the mask. A card where nothing reads the selected loader's
`MASK` output is refused with `mask_not_read`, never run over the whole
picture. The upload is named for the selection's digest as well as the
picture, so two selections of one picture never load each other's file. Crop
is not a run: it is the built-in `crop` image plugin (`POST
/pictures/plugins/crop`, `parameters: {left, top, width, height}` as fractions),
so a crop and an inpaint are each one small JSON request and can be saved and
repeated as they are.

**`faces` redraws several faces of the one picture in turn** (Detail faces):
`[{selection, add_loras?, values?, prompt?, expression?}]`, up to 20, in run
order. Each face is the request with its own fields over it: its `values` win
at the same address, its `add_loras` come before the request's, and its
`prompt` and `expression` stand in for the request's. Never with a request
`selection` or `extend` (422). It is **one prompt, one run and one picture**
(`services/face_passes.py`): the answer has one group speaking for every face
and one prompt per `count`, and nothing runs unless every face can. A workflow
that does not save exactly one picture is refused with `faces_not_chained`. An
`upscale` is applied once, to the finished picture. While it runs, the label
`GET /workers/progress` serves counts the face ("Detail faces · face 2 of 3").
Where a face fails, the run ends `failed`, its `message` names the face, and
its `picture_ids` hold the picture with the faces before it, if any. Open in
ComfyUI takes no `faces` (400).

**`expression` is what a face detailer draws the face with**, in place of the
description it writes from the face. A group's `prompt.expression_settable`
says the graph takes one (`pixlstash_expression_input`); on one that does not,
it is flagged `expression_not_applied` and the run goes ahead.

**`extend` is how far the run extends the picture** (the Edit tab's Extend
tool): `{left, top, right, bottom, feather}`, pixels of the upright picture,
each side rounded up to a multiple of 8 and `feather` 0-200 (default 40). One
picture, at least one side above 0, and never together with `selection` (422
for each: a run either inpaints or outpaints). A side past three times the
picture's size on its axis or past 16384 px, or a canvas past 64 megapixels,
is a 422 saying which; a picture whose file is not on disk, which the caps
cannot measure, is a 404. The sides
and the feather are written into every `ImagePadForOutpaint` whose `image` is
output 0 of a loader the picture feeds, so the submitted graph, and the recipe
recorded from it, carry the padding. A card with no such pad, including a pad
behind a resize (its pixels are at another scale), is refused with
`extend_not_read`.

**`character_ids` is who the run's pictures are of**, and when sent it is the
whole answer, whatever the LoRAs say (`[]` is nobody): the Run popup's
*Pictures are of* list, which the owner can shorten or add to. Left out, the
people whose LoRAs the graph loads are linked, or else `character_id`, the
older single person, for a graph whose LoRAs name nobody. One person is linked
as a drop onto a person links them (their largest face, once faces are read;
on a same-size edit of a picture, such as Detail face, the face where the
source shows them);
several are each given the face they look most like, strongest pair first,
once faces are read, and anyone left without one takes the largest face nobody
took. Neither is
`destination.character_id`, which files the pictures into the person's
reference set and names no face.

**`inputs` fills the card's picture inputs (#1457), and is usually empty.**
The server answers each input in order: the body's entry (`picture_id: null`
means "the selection goes here"), a `fixed` pin whose picture is still kept, on
a `replay` the picture's own original (below), a
stored `selection` fed from `picture_ids`, and then — over the whole card —
**the one input still open when exactly one is, which the selection fills with
nothing in the body saying so.** A two-input card with a pinned reference
therefore runs on a selection with an empty `inputs`, and so does "Make more
like these". The body needs an entry only for a picture picked for this run, or
to say which input the selection feeds when two or more are open. An entry
naming an input no resolved card has is a 400; one naming a picture that is not
kept, or whose file is gone, is a 404. At most one entry may take the selection
(422). Pictures are uploaded into ComfyUI's input folder **only after every
refusal is decided**, once per distinct picture per request; the pre-flight
uploads nothing.

**`inputs[].more_picture_ids` fans one input out over more pictures** (a
Studio scene's references, one per person or prop). Each is a further picture
for the same input as its `picture_id`, which it needs: a selection (`picture_id:
null`) is a 422. The server wires one clone of the input's loader (and of any
IMAGE-to-IMAGE node on its path to the slot, such as a resize) per extra
picture into the next image slot each node the input feeds accepts, by
ComfyUI's `object_info` (`services/workflow_fan_out.py`; backend architecture, "Fanning one picture input out over several pictures"). More than
the input can take is a 400 naming the capacity, before anything is uploaded;
nothing is truncated. Each `RunGroup.picture_inputs` entry gains `more_pictures`
(the capacity, 0 when it cannot fan out) and `picture_tag` (a template with
`{n}`: `<Picture {n}>` for a MiniMax H3 image conditioner or video reference
conditioner, else `picture {n}`), so
a client can say how many it may send and how a prompt names them. `box_lines`
is true when the graph's model was trained on box lines (Krea 2 BBOX, read off
its model file's name); the Studio then asks its shot with `grounded: true`. The extra
pictures are not listed in `picture_inputs`; they show in the submitted graph.

**`inputs[].composition` is a collage of boxed pictures on the input**, and
`canvas` sizes the run's scene. `composition` is a list of `{picture_id, box}`
or `{figure: "person", box}` (a person's grey figure, no picture; one of the
two, else 422) (at most 16; `box` is `[x, y, w, h]` as fractions of the frame, each in 0..1, with
`w` and `h` above 0), and needs the input's `picture_id` (422 otherwise). The
collage is drawn over that picture and stands in for it as picture 1, so it takes
no slot of the input's capacity.
The Studio's `POST /studio/scenes/{id}/shot` with `composition: true` answers the
list to send: a figure per boxed person and `{picture_id, box}` per boxed prop,
empty unless the shot is laid out.
Its pictures and the collage are never saved to the library. `canvas` is `{aspect,
megapixels}` (each one of the scene camera's values, or null for the workflow's
own): `aspect` centre-crops the input's picture 1 and `megapixels` sizes the canvas
node. `RunGroup` gains `canvas` (`{megapixels}` the workflow's own, or null), which
a client reads for "Workflow's own (16 MP)". The scene's `camera` gains `aspect`
(`16:9`, `1:1`, `4:3`, `3:2`, `21:9`, `3:4`, `2:3`, `9:16`, or null) and
`megapixels` (`1`, `2`, `4`, `8`, `16`, or null; 16 is the most ComfyUI's `ImageScaleToTotalPixels` takes), stored and returned by the
scene routes like `shot` and `view`.

**`replay: true` says the one picture named is the workflow's own output**
("Run recipe"), not a picture to run it over. A picture input then takes what
that picture's run loaded, where the library still holds it (`fill:
"original"`, with its `picture_id`), after the body's entry and a pin and ahead
of the selection; an input whose original is not known is filled as usual, and
once any original is named the picture itself goes only where the body sends
it. The Run popup sends it only for a picture opened on its own recipe (Run
recipe, Make more like these… on one picture), so an edit of an edit still
reads the edit. Ignored unless the request names exactly one picture.

Each `RunGroup` carries `picture_inputs: [{slot_label, input_name, title, mode,
pixel_sha, picture_id, picture_missing, fill}]`: every picture input of the
card, enumerated from the graph with the stored setup over it. `fill` is how
this run answers it — `request`, `fixed`, `original`, `selection`, `graph` (open, and the
file the graph already names is on this ComfyUI, so it runs as authored) or
`null` (unfilled). `picture_missing` is a pin whose picture has gone: an empty
slot to choose again, not a separate refusal.

Seven rules the client must not re-derive:

1. **With several pictures and no `target`, the server groups them by each
   picture's recipe.** A selection spanning three cards is three groups, each
   carrying the pictures that chose it — not one run of the first card over all
   of them.
2. **`reasons` empty is the only thing that means "this would run".** Each
   entry is `{code, …payload}` from a closed set: `comfyui_not_configured`,
   `comfyui_unreachable`, `ui_format: {file_name, detail?, problems?}` (an editor-format
   file the server could not convert: `detail` is the converter's first sentence,
   `problems` all of them, ComfyUI not answering being its own sentence),
   `missing_nodes: {nodes, packs?}` (`packs`, present only when non-empty, is
   `[{id, name, version, nodes}]`: a node pack PixlStash can have
   ComfyUI-Manager install, from the backend's `node_packs.KNOWN_PACKS`, and
   which of `nodes` it provides. `POST /api/v1/comfyui/node-packs/{id}/install`
   installs it, loopback callers only, and answers `{pack, version, manager:
   "v3"|"v4", restart: "requested"|"manual", detail}`, 404 for an id not on the
   list and 409 with the sentence to show when Manager is missing, refuses,
   already lists the pack or does not finish; `GET
   /api/v1/comfyui/node-packs/{id}` answers `{loaded}` for the wait while
   ComfyUI restarts, #2054),
   `missing_models: {models: [{file, folder, sha256?, downloadable?, on_shelf?, on_cloud?}]}` (read off the graph with
   the owner's model fixes applied; where a fix's replacement is missing too,
   `file` is the replacement and never the original it stands in for; `sha256`
   marks a model a ComfyUI-PixlStash loader names by digest alone and the shelf
   has no copy of, `file` then being the name the template list links it under,
   or the digest where it has none;
   `on_shelf: true`, present only when true, means PixlStash's model shelf
   has a present copy (by `sha256` where there is one, else by file name among
   shelf files of the folder's kind or not yet classified) that
   this run cannot load from there; without it the model is in neither
   PixlStash nor ComfyUI, which the Run popup and the Workflow tab say in
   those words;
   `on_cloud: false`, present only when the run goes to Comfy Cloud, means
   Comfy Cloud does not have it, and the notice says that and names no folder.
   No model is `downloadable` there, because a download lands on the owner's
   computer. `upload_sha256`, on a LoRA the shelf has one file of (here and on
   `bypassed_loras`), is what `POST /comfyui/connections/cloud/loras` takes to
   send it there, `upload_refused` says why a picked one cannot be, and
   `models_downloading` with `uploading: true` names one on its way;
   `downloadable: true`, present only when true, means `POST
   /api/v1/model-downloads {file}` can fetch it, which the Workflow tab and the
   Run popup offer as a download icon beside the name. The download's row is
   `downloads` on `GET /api/v1/workers/progress`, `[{id, file, host,
   folder_path, status, received, total, percent, error, page_url, model_id,
   sha256, directory, slot}]` with
   `status` `running`, `done`, `failed` or `cancelled`, an ended one listed for
   30 s (`sha256` the digest the template list records, null without one;
   `directory` the ComfyUI folder; `slot` the set slot it fills; `page_url`
   the Hugging Face page of a model whose download was gated, which the
   failure notice offers as *Open page*);
   `POST /api/v1/model-downloads/{id}/cancel` stops one; backend
   §25.12),
   `models_downloading: {models: [{file, folder, sha256?, percent}]}` (a model
   the graph names that a running download will deliver, matched by name or
   digest; moved out of `missing_models`, it blocks the batch, and a LoRA on
   its way keeps its loader rather than being bypassed),
   `pack_outdated: {models: [{file, folder}], can_update}` (a checkpoint or
   diffusion model ComfyUI lacks and the shelf holds, which the run would load
   through `PixlStashCheckpointLoader` but for a running pack from before its
   `shelf` widget, or, for a loader that casts, its `weight_dtype` widget;
   moved out of `missing_models`, it blocks the batch the same way. Only ever
   for a ComfyUI on this computer, so `can_update` is whether this PixlStash
   ships the nodes: the Workflow tab and the Run popup then offer *Update and
   restart ComfyUI* (`POST /comfyui/pack/install`, then
   `GET /comfyui/pixlstash-node` polled until `shelf_loader_current`, then the
   pre-flight asked again uncached; `usePixlstashPackUpdate`), and otherwise
   say to update the pack and restart ComfyUI), `a1111`,
   `picture_input_unfilled: {inputs: [{slot_label, input_name, title}]}`,
   `no_lora_loader`,
   `pixlstash_nodes: {nodes: [{node_id, class_type, title, why, kind?, id?}]}`,
   `no_save_node`, `no_runnable_source`,
   `lora_not_skippable: {node_id, field, file, message}`,
   `stage_not_skippable: {stage, message}`,
   `mask_not_read: {message}` (a `selection` on a card that reads no mask),
   `extend_not_read: {message}` (an `extend` on a card with no pad on the
   picture's loader),
   `faces_not_chained: {message}` (`faces` on a card that does not save exactly
   one picture made from the one it is given),
   `missing_choices: {choices: [{node_id, class_type, field, value, options,
   replacement}]}` - a `sampler_name` or `scheduler` this ComfyUI does not
   list, `replacement` being `euler` / `simple` when listed, else the first
   option. The body answers it with `choices: [{node_id, field, value}]`,
   applied after `values` and for that run only; the Run popup offers each as
   a select and re-asks.
   `unwired_inputs: {inputs: [{node_id, class_type, title, field}]}` - a
   required input that takes a link and has none, on a node some output
   reads, which ComfyUI would refuse the whole prompt for (a graph saved from
   a canvas that could not draw one of its nodes loses that node's links).
   `picture_input_unfilled` replaced `fixed_input_deleted` in #1457 with the
   same payload shape plus each input's `title` (a slot label is a hash); a client that only knows the old code no longer
   recognises the refusal and must fall back to its generic sentence. It names
   the open inputs the graph cannot run on as they stand, and blocks its group,
   not the batch.
   A code and never a sentence: one batch mixes sources, and a panel grouping
   "these four are missing the same model" cannot do it from prose.
   **Four group fields are facts rather than refusals** and must not be read
   as reasons: `substitutions`, `bypassed_loras: [{file, folder, node_id,
   class_type, field, requested, downloadable?}]`, `unplaced_loras: [{filename, sha256,
   node_id, reason}]` and `replaced_nodes: [{node_id, class_type, replacement,
   consumers}]`. Each says what this run will do differently from what the
   graph or the saved recipe says, on the pre-flight and on the run alike.
   `requested: true` marks a loader the owner skipped with `skip_loras`
   (#1478); `false` is one the server bypassed because this ComfyUI lacks its
   file, or, with `recipe: true`, because the default recipe leaves its LoRA
   out: that file is not missing, and a client must not print it as one.
   `unplaced_loras` names a saved recipe's LoRA that is not applied: the
   workflow has no loader left for it, or the shelf cannot identify it.
   `skip_loras` is refused (400) on a run spanning several cards: a node id
   names one loader on one graph.
   `swapped_loaders: [{node_id, class_type, file, sha256, requested}]` is a
   fifth fact of the same kind: a core LoRA loader whose file this ComfyUI
   lacks, loading the shelf LoRA through the ComfyUI-PixlStash loader by its
   hash instead of being refused. `requested: true` is a swap for a LoRA this
   request named (`loras`, `add_loras`); `false` is the workflow's own recipe
   LoRA. `replaced_nodes` and the `requested: false` swaps are repairs the
   server makes on every run and no set of changes can say, so the Run popup
   reports them and does not offer them for saving (#1850). What it does offer
   to keep is the run's `models`, `loras`, `skip_loras`, stages and changed
   `values`, through `POST …/save` and `…/save-as-new` (below).
   `add_loras: [{sha256, strength_model, strength_clip}]` adds shelf LoRAs in
   loaders of their own, spliced in after the model source on the run's copy:
   no slot is named and nothing the graph loads is replaced, so it works on a
   graph with no loader. A LoRA the graph already loads has its strengths set
   instead. A splice that cannot be made is the reason `lora_not_insertable`
   (`{detail}`, the server's sentence); with ComfyUI unreachable the run is
   refused as `comfyui_unreachable`, and `allow_unchecked` does not run it
   without the LoRA (400).
   **A run by `workflow_id` goes without any LoRA attached to a person**: the
   loader holding one is bypassed on the run's copy and not reported in
   `bypassed_loras`, and `default_recipe.loras` does not list it. A run from
   `picture_ids` or `saved_recipe_id` keeps it. `add_loras` is how a client
   says who a workflow run is of (the Run popup's person picker).
   `skip_stages: ["upscale" | "face_detailer" | "seed_variance" | "intermediate_save"]` (#1621)
   switches an optional
   stage off for the run: its nodes are bypassed on the run's copy and what
   only they read is pruned. A card that has no such stage runs unchanged; one
   whose stage cannot be taken out (a FaceDetailer's mask or pipe is read, a
   hires fix in pixel space, a SeedVR2 node that feeds a sampler, or ComfyUI
   is unreachable) is
   `stage_not_skippable`, never a full run. A resize that prepares an img2img
   input is not the upscale stage and stays. `seed_variance` (a
   SeedVarianceEnhancer on the conditioning) is a stage too, taken out with
   the sampler it feeds left in place.
   `keep_stages` (#1849) is the other half: a stage the default recipe has
   switched off stays in for this run. A stage named in both is a 422.
   `workflow_id` (#1622) is a source beside `picture_ids` and
   `saved_recipe_id` (`workflow_key` is not, since #1623): `auto:<64 hex>`
   or an owner's group id (422 when malformed, 404 when unknown). The server applies the
   workflow's **default recipe** under the body, so a client need not send
   defaults back; `values`, `models` and `loras` win over it address by
   address. `models: [{address, filename | sha256}]` loads a model at a loader
   address (`core:<label>/<widget>`). Each group carries `workflow_id` and
   `flags: [{code, address, was, now, ...}]`, facts rather than reasons:
   `family_mismatch` (a model for another family or modality than the one it
   replaced, still run) and `model_not_applied` (ComfyUI cannot load it,
   not even off the shelf through a ComfyUI-PixlStash loader; the loader
   keeps its file), and `prompt_not_applied` with its `side` (a
   `prompt` or `negative` the request sent that the graph has no place for;
   said, never dropped); `expression_not_applied` is the same for an
   `expression`. Each resolved group also carries `prompt:
   {positive_settable, negative_settable, expression_settable,
   positive_text}`: whether a prompt
   has anywhere to go, and the graph's own positive prompt before the
   request's was written. The Run popup offers no prompt box where
   `positive_settable` is false, and opens an otherwise empty box on
   `positive_text`. `prompt.enhancer` is true where a prompt enhancer (a
   `TextGenerate` language model) rewrites a prompt before its encoder reads
   it, and stays true on a request that switched it off: it is the Run
   popup's cue to offer the switch. `enhance_prompt: false` on the body runs
   without it: the prompt (or the graph's own words) goes to the encoder as
   written, and the enhancer's nodes, its model loader among them, leave the
   run's copy, so the pre-flight does not ask for that model and ComfyUI
   never loads it. Null or true runs the graph as it is. Per run only: no
   recipe, saved recipe or workflow default stores it.
   `prompt.enhancer_on` is the effective answer for this request: false
   where `enhance_prompt: false`, or `null` with the prompt assist applied,
   cut it; the checkbox draws from it.
   **The prompt assist** (backend §25.31), offered on every graph.
   `prompt.assist` is `{family, presets, context, preset_version,
   default_on, applied, categories, parts, recorded}`: `family` the graph's
   one base-model family or null, `presets` the file used (the family's own,
   else `_default`), `default_on` the file's answer for the context
   (`photo`: MiniMax H3 Image only; `sheet`: everywhere, as #2776's look is)
   with a settable prompt, and for `photo` a graph that takes no picture; the catalogue rides in the
   pre-flight, so no route of its own exists. `categories[].options[]` are
   `{id, label, text, finish}`, and `parts` are `{category, kind, id,
   text}`: a `kind: "choice"` per category, then `kind: "finish"` for a
   chosen option's closing sentence. The body's `prompt_assist:
   {context: "photo" | "sheet", on: true, choices: {<category>: "none" |
   {"id": <option>} | {"text": <typed>}}}` asks for it; **absent is off**,
   so every existing caller, a JSON layout prompt and a `prompt: null`
   replay are unchanged. A category left out takes the shipped default (`{}`
   is the defaults); `on: false` names the context to report and adds
   nothing. The parts are written after the request's `prompt`, only where
   it has words; `prompt` and `positive_text` stay the owner's words
   everywhere, and "Show full prompt" is `prompt` plus `parts`. A choice the
   family lacks is a 422 whose `loc` names it. Flags, never refusals:
   `prompt_assist_not_applied` with `why` (`layout_prompt`, a JSON layout
   that prose would break; `no_prompt`; `not_settable`; `no_presets`, a
   context no file has) and `prompt_assist_render_words` with `category` and
   `words` for typed text holding render vocabulary.
   `prompt.blank_picture` is the same kind of cue for a blank picture a
   conditioning encoder reads (MiniMax H3 Image's `images.image_1`): true
   wherever one is found. `blank_picture: false` on the body takes its input
   links off the run's copy and leaves the `EmptyImage` unread; null or true
   runs the graph as it is. Per run only, like `enhance_prompt`.
   `prompt.sampler_choice` says the sampler choice is offered: the graph samples
   with LCM and takes a picture input. `prompt.sampler` is what the run's copy
   samples with (`"lcm"` or `"euler"`; null where not offered). The body's
   `sampler: "euler"` samples the copy with Euler in place of LCM; `"lcm"` or
   null runs the graph as it is. Per run only, like `blank_picture`.
   `prompt.lightning` says the graph switches a speed LoRA in with a boolean
   (`lightning_switches`), and `prompt.lightning_on` whether the run's copy has
   it on. The body's `lightning` sets it either way; null runs it as saved.
   The Run popup and Studio's Shoot send `true` by default where it is found.
3. **A missing model blocks the whole batch**, mixed or not, and so does an
   unreachable ComfyUI. Every group's `runs` goes to zero and nothing is
   submitted — including the groups whose own `reasons` are empty.
   **A missing LoRA is the exception** (#1463). A LoRA is optional, so where
   its loader *can* be taken out of the graph — consumers rewired to its own
   inputs, ComfyUI's own bypass — it is, and then it is no longer missing from
   the graph at all: nothing blocks, `missing_models` does not mention it, and
   it is named in `bypassed_loras` instead. Everything else — a checkpoint, a
   VAE, a text encoder, a ControlNet — still blocks, because the graph cannot
   run without it. **Where the loader cannot be taken out, the LoRA keeps its
   refusal and is still a `missing_models` entry with folder `loras`**: a
   **stacker** whose other slots are filled (taking the node out would drop
   adapters that *are* installed), a loader nothing can be rewired around, and
   a reference this hub can no longer name (`(forgotten model)` — the file may
   be installed and only the name is lost). A LoRA the *request* asked to add
   is also never bypassed: the owner asked for that one by name.
   **`bypassed_loras` is only ever set on a group that is actually being
   submitted**, and is cleared again when a missing model elsewhere zeroes the
   batch — it says "the run goes ahead without this LoRA", which must not
   appear beside a refusal.
   **A missing seed node is repaired the same way** (#1463): a custom seed node
   this ComfyUI lacks (rgthree's `Seed (rgthree)` and its kin) is dropped, its
   links become literals the run's seed pass then writes, and it is named in
   `replaced_nodes` rather than in `missing_nodes`. Only where it feeds exactly
   one input, that input is a seed the run writes, and its own seed is a real
   value (not a `-1` placeholder); otherwise it stays a `missing_nodes`
   refusal, independent of `seed_mode`.
   `replaced_nodes` follows the same rule as `bypassed_loras`: set only on a
   submitted group, cleared when the batch is zeroed.
   **A bypassed run lands on its own card**, as a substituted one does: taking
   a node out changes the topology, so the pictures it produces carry the
   submitted graph and are filed under a different variant (and card) than
   the one that was run.
4. **A new run is NOT stacked with the picture it came from** unless the body
   says `stack: true`. This is where it differs from the retired
   `POST /comfyui/run_recipe` (#1410), which stacked by default: that replayed
   one picture's own graph, so the output genuinely was another take of it,
   while this runs a card. With `stack: true` and a selection feeding an input,
   **each selected picture is its own source**: its outputs join its own stack,
   not the first picture's.
5. **`allow_unchecked` is the consent rule and it does something.** Without it
   an uninspectable ComfyUI (`comfyui_unreachable` / `comfyui_not_configured`)
   blocks the batch and nothing is submitted. With it the runs go ahead **and
   the reason is still reported**, because the fact stays true. Consent reaches
   no other code: a missing model is a fact that *was* established, so a
   consented batch missing one is still refused. It does not reach a `loras`
   entry either: a filename slot is resolved against what that ComfyUI lists,
   so with nothing to resolve against the run is a 400 rather than one that
   quietly keeps whatever LoRA the stored graph named. A digest slot needs no
   list and goes through. `skip_loras` is not consented past either: with
   ComfyUI unreachable, a skip is `lora_not_skippable`, because nothing says
   what to wire in the loader's place.
6. **The two routes answer identically, including their errors.** A body that
   cannot be interpreted against this card is a `400`/`404`/`422` **on both** —
   two sources named, an unknown `saved_recipe_id`, a malformed key,
   `seed_mode: "fixed"` with no `seed`, `seed_mode: "keep"` on a source that
   keeps none, a LoRA addressed to a slot the graph has not, a picture input
   the card has not, a picture that is not kept, or the total runs over
   `MAX_RUNS_PER_REQUEST`. Everything else — including a LoRA that
   is on the shelf but not in this ComfyUI — is a reason code. A pre-flight
   that 400s where the run returns reasons would not be a dry run.

7. **A selection feeding an input is the run's repeat axis.** Such a group runs
   once per selected picture, times `count`, and `runs` (and the cap) count that
   product: 40 pictures at `count` 5 is 200 runs.

**`count` is the number of pictures.** The run sets every picture batch to a
literal 1 (`pin_batch_size`; the rule is `is_picture_batch`): a `batch_size` on
any node ComfyUI says outputs a `LATENT`, wired or not, except where it means a
chunk size or a multi-view count (`RebatchLatents`, the Zero123/SV3D batch
nodes). A graph saved with `batch_size: 4`, or with a primitive setting it,
therefore does not turn `count` 1 into four pictures, and the parameter list
offers neither. A batch the graph builds afterwards (`RepeatLatentBatch`) is
left as authored, and so is a batch of pictures in a graph that saves a video,
where it is the animation's frames; a video latent's batch (it counts frames in
`length`) is still pinned, to one video.

**Edited defaults are overrides applied at run time and never written back into
a graph.** The stored document is content-addressed, so rewriting it would
change the identity of the very card being run.

**`seed_mode: "keep"` needs a source that carries a seed.** Tiers 1 and 2 do;
tier 3 does not, because a stored instance document nulls its seeds by design,
so `keep` there is a 400 rather than `count` identical images at seed 0.

**`seed_mode: "keep"` on a recipe keeps the recipe's seed, not the graph's.**
Run for one picture that no input reads (`picture_ids` of one, the group's
source), the seeds are read off that picture's own embedded graph and written
by node id and input, whichever tier supplied the graph: a workflow's saved
document stores no seed, and a card's best picture is another picture. An
input the picture's graph numbers otherwise takes the picture's first seed.
With `saved_recipe_id` it is the row's kept seed. Only a run with neither
keeps the seed of the graph it resolved.

**A failure part way through the submissions answers `status: "partial"`** with
the prompt ids already queued. They are running in ComfyUI whatever the request
returns, and an id nobody was told about is a generation the owner cannot find,
cancel or attribute.

One rule the writes add to the ones below: a `{workflow_id}` is `auto:`
followed by a 64-hex core hash or `manual:` followed by a 32-hex uuid
(`utils/workflow_ids.WORKFLOW_ID_PATTERN`) — anything else, a card key or a
bare 32-hex id included, is a 422.

The file gestures (v1.12 B8, plus Clone with new models), all `OWNER_ONLY`. Each
one acts on the workflow's **base card** and resolves its graph the same three
tiers the run does, so a workflow the library only knows from its pictures
exports and duplicates like any other:

| Route | Purpose | Response |
|---|---|---|
| `GET /api/v1/workflows/{workflow_id}/export` | The workflow as a file to give away: its base graph with its default recipe applied - values and models written, LoRA loaders outside the recipe and stages it runs without bypassed where ComfyUI says how - then scrubbed, keeping the default recipe's LoRA slots (a loader that could not be bypassed is emptied) | `{filename, workflow, removed: [string], source: "file" \| "picture" \| "instance"}`; a loader taken out is reported as `"LoRA slots that are part of the look"` |
| `GET /api/v1/workflows/{workflow_id}/graph` | The workflow's one graph (a manual workflow's stored document, an automatic one's base card's graph) with its default recipe applied (values, LoRAs, stages, models, model fixes), as the owner would save it; **Run is this plus a count, a seed roll, the saver swap, the repairs and the import.** Built by Run's own `_plan(..., opening=True)` so the two cannot drift. It is built from the version PixlStash has stored, whatever the workflow's origin: ComfyUI is not asked for a newer one. What opens is linked to the workflow: a save of the file it is opened as comes back as the workflow's next version (`PUT …/graph`, #1852), and anything else in ComfyUI reaches PixlStash only when the owner hands it over (import, the watched inbox, the node's *Export to PixlStash*). Stated the other way round, the five things Run adds are what Open leaves out, each so the graph survives a save in ComfyUI or because a read must have no side effect: a ComfyUI-PixlStash saver is not swapped for `SaveImage`, the batch size is not pinned to 1 (there is no count), the picture inputs keep the graph's own values (filling them uploads pictures into ComfyUI's input folder), the repair registry does not run (a missing LoRA's loader stays for the owner to fix), and a graph Run would refuse is answered anyway. **When no graph could be built** (an editor document that will not convert) the answer is a 409 whose `detail` names the reason code and then the converter's sentence, whatever the workflow's origin; a graph nested too deeply to walk is a 409 too, as for Export. The seed is a parameter like the rest - the default recipe's, else the graph's own - and only a seed still null (a stored recipe's) gets a fresh one, so `seedless` is always false; credential widgets are blanked. For *Open in ComfyUI*: the Workflow tab opens the configured ComfyUI at `?pixlstash_workflow=<workflow_id>`; the ComfyUI-PixlStash node (`web/js/open_workflow.js`) strips the param so a reload does not refetch, fetches this through `/pixlstash/workflow_graph` with its configured API token, which must be an owner token (a scoped or READ token gets 403). It asks with `waiting=true&all_stages=true` and opens **`editor`**, the layout the workflow was last saved from ComfyUI with, when the answer has one **and it is that graph**: `app.loadGraphData`, `workflow`'s values written over the canvas node by node, then the canvas converted (`graphToPrompt`) and compared with `workflow`, nodes, links and values (`differsFrom`). PixlStash sends a layout only while `workflow` is wired as the graph the layout arrived with, but it stored the two on the saver's word, so this check at the moment of use is what binds them; a layout that fails it is dropped for `workflow` through `app.loadApiJson`, auto-arranged, as a workflow with no layout is. It then links the canvas to the workflow, **automatic or manual** (`extra.pixlstash_workflow_id`), and to the file it is about to become (`extra.pixlstash_file`), puts the loader for people where **`people_loader`** says (`{model: {node_id, output}, clip, rewires: [{node_id, field, type}], places: [{model, clip, rewires}], reason}`: `plan_lora_insertion`'s splice, one loader per entry of `places`, which holds several where the graph loads the same model several times; `model`, `clip` and `rewires` repeat the one place for a node from before `places`, and beside several places `model` is null and `reason` tells that node to update rather than let it place the first alone; `null` where the Run popup would show no Person field and on an open without `?pixlstash_nodes=true`, since the loader is a ComfyUI-PixlStash node, a `reason` and no `model` where the graph cannot be spliced, which the node toasts; a loader the layout kept is reused, with nobody picked), saves the tab as `pixlstash/<name>.json` in ComfyUI's workflows so Ctrl+S asks for no filename, and warns on `forgotten` (its `seedless` branch cannot fire any more). **A save of that file is sent back** (`web/js/save_workflow.js`, on the workflow store's `saveWorkflow` action) through `/pixlstash/workflows/save` to `PUT …/graph` below, **and of no other canvas**: ComfyUI writes `extra` into every picture a canvas makes and every duplicate of its tab, so the id alone names a workflow and authorises no save; a canvas whose path is not its `pixlstash_file` is told so and sends nothing (the menu's *Save to PixlStash* is the reader saying they mean it). An older node (no `save_workflow.js`; `GET /comfyui/pixlstash-node`'s `saves_back` false) opens a copy that never comes back, and the Workflow tab's button says *Open a copy in ComfyUI* for it. The answer no longer carries `comfyui_file`, `needs_conversion` or `detail`; a node that still reads them finds no `comfyui_file` and uses `workflow`. **`?pixlstash_nodes=true` puts ComfyUI-PixlStash nodes in place of stock ones** (`swap_in_pack_nodes`), last and only where this ComfyUI lists the pack's class: `SaveImage` becomes `PixlStashPictureSaver` and `SaveVideo` `PixlStashVideoSaver` on the same inputs, so a picture or video queued by hand in ComfyUI comes back to PixlStash (a setting the pack's saver does not take, such as a current Save Video's `codec`, is left to that saver's default; a wire it has no place for keeps the stock saver), and a core single-slot LoRA loader, a `VAELoader` or a `CLIPLoader` whose file the shelf holds a copy of becomes `PixlStashAdapterLoader`, `PixlStashVAELoader` or `PixlStashCLIPLoader`, keyed by its digest (the VAE and CLIP loaders on a model fix's terms, `run_service.plan_pixlstash_swap`: a CLIP on a `device` other than the default, of a `type` the pack's loader does not list, or a GGUF file stays). Ids and wiring are kept, and a title that was only the stock node's name becomes the new node's. The node sends it on every open unless the link also carries `pixlstash_original=1`, which the Workflow tab's *Open original in ComfyUI* (the More menu) adds; without the parameter the graph holds the workflow's own nodes, which is what the MCP server's export and an older node get. **Without it the answer also carries `shelf_only`** (#1950): the files the graph names that this ComfyUI does not list and the open with the parameter would load off the shelf (`_with_pack_nodes` tried on a copy, Load Image left out so no picture is fetched), so the node can say why ComfyUI shows them missing and point at the adapted open; empty with the parameter and where ComfyUI could not be asked. **The picture loader and the checkpoint loader go in with whose their id is** (#1912): each names a row by an id that starts at 1 in every library and on every shelf, so an id alone is not trusted in a graph read back out of a picture (#1521), and a picture queued from the opened graph is one the workflow may run from next. `LoadImage` becomes `PixlStashPictureLoader` on `picture_ids` and `library` (the library's uuid), naming the picture where the library is known to hold it: one pinned to the input (Fixed), else a file a run uploaded, whose name carries the picture's content, else a file in ComfyUI's input folder (or the `[output]`/`[temp]` folder its name is annotated with) whose content the library holds (fetched through ComfyUI's `/view` and hashed as a picture's `pixel_sha` is). Anywhere else it goes in empty (`picture_ids` blank, `library` set), even where ComfyUI holds the file: that loader then picks pictures by its own sort until the owner browses for one. `CheckpointLoaderSimple` and `UNETLoader` become `PixlStashCheckpointLoader` on `checkpoint_id` and `shelf` (the shelf's own id, `GET /checkpoints`' `shelf`), a `UNETLoader`'s `weight_dtype` cast carried onto the loader's own `weight_dtype` (a pack whose loader has no such widget, or a cast wired in from another node, keeps the stock node), only where the shelf holds one row of that file with a copy present **and ComfyUI is on this computer** (`comfyui_link_service.locate`), since that loader cannot fetch a file. Neither goes in on a pack whose node has no widget for whose the id is. The node's own pickers write the same two widgets, from what the two lists they already read say: `GET /pictures` names its library in the `X-PixlStash-Library` response header, for the owner and ComfyUI's link key only (a share link is not told), and `GET /checkpoints` answers `shelf`. Neither is a route the link key did not already reach. **A layout is matched whichever of a pair each node is** (`SWAPPED_CLASSES`: the stock node, or the one put in its place): which it is follows the shelf, the library and the pins on the day, so the layout is kept under the stock classes and the node that opens it replaces one with the other on the canvas before its check (`open_workflow.js::swapNodes`). `PUT …/graph` compares what it is sent with the stored graph as it opens with these nodes too, with numbers read as a canvas writes them (a default the swap wrote as `1.0` comes back `1`), so a canvas saved untouched stores no version, and a run of a graph that holds the pack's savers submits the stock ones again (`swap_pixlstash_savers`). `?waiting=true` applies the workflow's unsaved changes (#1849), so what opens is the unsaved graph (changes made before the workflow got another version are left out, and `waiting_applied` says so; `GET …/changes` says the same beforehand as `stale`, from the one test); `?all_stages=true` leaves in a stage the default recipe runs without, for a graph that will be saved back with `PUT …/graph`. `?run=<opening>` answers instead the graph the Run popup held for this workflow (`POST /workflows/run/opening`): the other parameters do not apply to it, and it is `404` once it is no longer held or for any other workflow | `{name, workflow, source, seedless, forgotten, shelf_only, version, waiting_applied, editor, people_loader}`; `workflow` is always the graph, and `version` is what `PUT …/graph` takes back as `read_version`. `editor`: the layout kept from the last save from ComfyUI, else, for a manual workflow imported from an editor file, that file (from the newest version holding it, back to the last save from ComfyUI, so a Save in PixlStash does not take it away); or null (neither, or the graph is wired otherwise now). `people_loader`: where the loader for people goes, `{model, clip, rewires, places, reason}`, or null for no loader |
| `POST /api/v1/workflows/{workflow_id}/duplicate` | A second copy of the base graph, as a new manual workflow. `?version=n` copies that kept version of its graph instead (#1792), named `… (version n)`; the workflow stays on the version it has. An optional body `{name, operation}` names it, and says which operation it is to be changed for (§2.3c). The three conversions below take `{name}` | `201 {name, workflow_id}`: the manual workflow's name and id (`from_name` on its card names the source); `404` for a version it does not keep |
| `POST /api/v1/workflows/{workflow_id}/inpaint-copy` | The base graph rewritten to inpaint with Crop & Stitch (#2446), as a new manual workflow named `… (inpaint)`; the original is not changed | `201 {name, workflow_id}`; `422 {detail}` with the reason a graph cannot be converted, which the grid shows as its error |
| `POST /api/v1/workflows/{workflow_id}/face-detailer-copy` | The base graph rewritten so Detail face can run it: around an Impact Pack detailer node, its model, prompts and sampler settings redrawing the face box the run sends; any other graph converted as `inpaint-copy` does. A new manual workflow of type `detailer` named `… (face detailer)`; the original is not changed | `201 {name, workflow_id}`; `422 {detail}` with the reason a graph cannot be converted |
| `POST /api/v1/workflows/{workflow_id}/sheet-copy` | The base graph of an image-edit workflow rewritten to draw on a canvas of its own size, its picture a reference only (#2679), or of a text-to-image workflow rewritten to encode its prompt with ComfyUI-PixlStash's Layout Text Encode (its card's `sheet_layout`), as a new manual workflow named `… (sheet)`; the original is not changed | `201 {name, workflow_id}`; `422 {detail}` with the reason a graph cannot be converted |
| `POST /api/v1/workflows/{workflow_id}/outpaint-copy` | An outpaint graph (`ImagePadForOutpaint`, every side 0, feather 40; the original pasted back): Qwen Image 2.1 or FLUX.2 Klein 9B for a source of that family, else FLUX.1 Fill carrying the source's positive prompt, as a new manual workflow named `… (outpaint)`; the original is not changed | `201 {name, workflow_id}`; `422 {detail}` with the reason a graph cannot be converted |
| `POST /api/v1/workflows/{workflow_id}/fixed-copy` | A copy with this ComfyUI's repairs applied, as a new manual workflow. No frontend caller since #1850, when the Run popup's *Save fixed workflow* went | `201 {name, workflow_id, changes}`, `workflow_id` the new manual one; 409 nothing to fix; 503 no ComfyUI |
| `GET /api/v1/workflows/{workflow_id}/changes` | What waits on the workflow, unsaved, and what its last run changed (#1849; `docs/backend_architecture.md` §13, "Saving over a workflow") | `{workflow_id, version, waiting, count, stale, ran, save: {open, reason}, save_as_new: {open, reason}, ran_save}`. `stale` is true when what waits was made against a version of the workflow that is no longer its current one (false when nothing waits): Save is then closed with that reason and `GET …/graph?waiting=true` opens the workflow without what waits, so it is what tells that case from a Save closed for a checkpoint change, where the opened graph does carry the changes. `ran` is only what the last run changed against the workflow, and `ran_save` is Save for `ran` by itself, the set a save with `from_run` writes (null when `ran` is). `waiting` and `ran` are `WorkflowChanges`: `{models: [{address, filename \| sha256}], loras: [{node_id, field, sha256, strength_model, strength_clip}], skip_loras: [{node_id, field}], stages: {stage: bool}, values: [{slot_label, input_name, value}]}`, the fields a run body already has. `reason` is the sentence to print when a verb is closed: a change of a checkpoint this machine has, or changes made before the workflow got another version |
| `PUT /api/v1/workflows/{workflow_id}/changes` | Replace what waits with a `WorkflowChanges` body; an empty one discards. A LoRA attached to a person is left out. `DELETE` discards | The same state. The card's `unsaved_changes` (grid and detail) is the count; `CHANGED_WORKFLOWS` names the workflow |
| `POST /api/v1/workflows/{workflow_id}/save` | Save: what waits, with `{changes?}` on top, written over the workflow as its next version; stages and parameters become its defaults and make no version by themselves. Body `{changes?, version?, from_run?, dry_run?}`; `version` is the one `changes` was made against and is checked when sent. With `from_run`, `changes` are what a run was made with (`ran`) and are saved by themselves, with nothing that waited laid under them: a run is the workflow with its request on top and never uses what waits, so a waiting change the run carried is in `ran` already and one the owner put back for the run is not saved. **Of what waits, that save clears only what the run had seen**: a change that waits exactly as it waited when the run was made (the server remembers that set with `ran`) goes, saved or not; a change that did not wait then, or waits with another answer, was made after the run and stays waiting, carried onto the version the save made, so Save is still offered for it. Of those, one the save has just written, or that the saved graph already holds, is dropped as done, and one the saved graph can no longer take (a LoRA set on a loader the save removed) is dropped and named in `not_kept`. With nothing remembered of the run, everything that waits is kept. A set that is `stale` already is left exactly as it is, and does not close this save. Every other save clears what waited. `dry_run` answers the verbs for the set the save would write and writes nothing | `{workflow_id, version, new_workflow: false, left_out, still_waiting, not_kept}`; `still_waiting` is how many changes wait on the workflow after the save (0 unless `from_run`), `not_kept` a `WorkflowChanges` of the changes made after the run that were dropped because the saved graph has no loader for them, or null; `409` with the verb's `reason` as `detail` when Save is closed, or when a change could not be made in the graph; `503` when a LoRA change needs ComfyUI and it does not answer |
| `POST /api/v1/workflows/{workflow_id}/save-as-new` | Save as new: the same graph stored as a new manual workflow, `{name, changes?, from_run?, dry_run?}`; this workflow is left as it was and what waited is cleared. Open for every set of changes. With `from_run`, `changes` alone are the set, as for Save, and of what waits on THIS workflow only what the run had seen is cleared: what was changed after the run waits on as it did, on the version this workflow still has | `201 {workflow_id, name, new_workflow: true, version: 1, left_out, still_waiting, not_kept}`, `workflow_id` the new workflow and `still_waiting` the count left on the one saved from (`not_kept` is always null here: its graph did not change); a dry run is `200` |
| `GET /api/v1/workflows/{workflow_id}/versions` | The versions kept, newest first | `{workflow_id, version, versions: [{version, created_at, source, reason, current}]}`; `source` is how the version arrived (`comfyui` for one saved from ComfyUI's canvas, which is what the Workflow tab's *Saved from ComfyUI* line reads) and `reason` its words: `LoRAs edited`, `models changed`, `saved from a run`, `from ComfyUI`, `from an assistant`, `went back to version 2`, `as PixlStash first read it`, or null for the version a workflow arrived as. Empty for an automatic workflow nobody has saved over |
| `POST /api/v1/workflows/{workflow_id}/versions/{version}/restore` | Go back: the earlier graph becomes the newest version; nothing is removed | The same list, as it is after going back: newest first, its first row the new copy (`current: true`, `source: "revert:<n>"`) and the row directly under it the version just left, which is what an undo goes back to. That holds at the cap too (going back prunes the oldest version after version 1, never the one left) and when the version left was saved from ComfyUI; `404` for a version it does not keep, `409` for the one it has |
| `POST /api/v1/workflows/{workflow_id}/versions/{version}/opening` | *Open in ComfyUI* on one kept version without going back to it (#1792). Owner-only | `{opening, workflow_id}`, as `POST /workflows/run/opening` answers: that version's graph built as `GET …/graph?pixlstash_nodes=true` builds the current one (the default recipe it had then, no waiting changes), held in memory for ten minutes and answered by `GET …/graph?run=<opening>`. The app opens ComfyUI at `?pixlstash_run=<opening>&pixlstash_of=<workflow_id>`, where the ComfyUI-PixlStash node (`open_run.js`) sends a save back `as_new`, as for a run's: a new workflow. That is the node's contract, not the server's: a `PUT …/graph` without `as_new` would store over the current version. Nothing is stored here. `404` for a version it does not keep, `409` where that version has no graph |
| `PUT /api/v1/workflows/{workflow_id}/graph` | A whole API-format graph saved over the workflow, for one edited outside PixlStash: `{workflow, editor?, opening?, read_version?, waiting_applied?, source: "comfyui" \| "mcp", name?, as_new?}`. `as_new: true` stores the graph as a **new** workflow and leaves this one as it was, whatever the graph holds: what the ComfyUI-PixlStash node sends for a canvas opened from the Run popup (`extra.pixlstash_save_as_new` in the canvas), whose graph is this workflow with one run's changes in it. The new workflow is named `<name> (from a run)` unless `name` says otherwise, takes the graph as sent (the run's prompt and seed with it), and the node links the canvas to it, so the saves after are its versions. `opening` names one opening in ComfyUI: the version a save supersedes is taken away when it was saved from the same opening and nothing was made on it (no picture ran it, no recipe was saved while it was current), so the saves of an opening are one version; no version is ever rewritten. `source` is the caller's to say only for a key not bound to an address: the ComfyUI link key always saves as `comfyui`. `editor` is the editor document `workflow` was converted from (ComfyUI's `graphToPrompt` hands over both): kept as the workflow's **layout**, one per workflow, scrubbed of people's picks and the graph's credentials, and handed back by `GET …/graph` while what opens is still wired as the graph it arrived with; it is never a version, so the same graph laid out another way answers `unchanged` and replaces only the layout. Refused with the save (`422`) when it nests past 64 levels. A multi-adapter loader holding no adapter (the loader for people, with nobody picked or its people just left out) is taken out of the graph before it is compared or stored. Versions with `source` `comfyui` are counted apart from the rest (49 kept, as for the rest), so they prune only each other. Both documents are held to the stored-workflow size before anything walks them. Callers: the MCP server's `import_workflow_graph` with a `workflow_id`, and ComfyUI saving a workflow opened from PixlStash (#1852) | `{workflow_id, name, version, new_workflow, reason, unchanged, replaced_newer, left_out: [{node_id, class_type, field, file, sha256, character_ids, lora, people}], parameters: [{label, slot_label, input_name, was, now}], not_saved: ["prompt" \| "seed"]}`. `parameters`: what the graph changed, which is the workflow's value from then on, also over one the owner typed. `not_saved`: the graph's prompt or seed differed and the workflow kept its own; a graph differing by nothing else is `unchanged`. `new_workflow`: the graph replaces a base model this machine has, or was sent `as_new`, so it was stored as a new workflow. `replaced_newer`: the workflow had a newer version than `read_version`, and was saved anyway. `left_out`: LoRAs attached to a person, which no workflow stores, with the names to say it in (`lora`, `people`). `422` for an editor document as `workflow`, or for an `editor` that is not one; `413` for either past the size a stored workflow may be |
| `POST /api/v1/workflows/{workflow_id}/cloud-copy` | *Open in ComfyUI* while Comfy Cloud is the connection. Owner-only | → `{folder, new_copy, unread, back}`. Saves the workflow (waiting changes and every stage in it, its own nodes) as an editor document among the account's saved workflows, alone in `folder`; the client then opens `https://cloud.comfy.org/?workflows=<folder>`. An earlier copy's changes are brought back first (`back`); when they cannot be, it is opened as it is and `unread` says why. No copy is ever written over: a workflow changed here since, or whose copy is not on this account, gets a new folder (`new_copy`), and the earlier one is no longer read back. 409 not on Comfy Cloud, or it cannot be laid out; 502 Cloud refused. |
| `POST /api/v1/workflows/{workflow_id}/cloud-copy/bring-back` | What was saved in that copy, stored as `PUT …/graph` stores a save from ComfyUI. The client asks when its window is focused again after an open. Owner-only | → `{state: "none" \| "gone" \| "unchanged" \| "saved", workflow_id, new_workflow, kept_apart, replaced_newer, left_out, not_saved}`. `kept_apart`: text that was not sent has no sure field in what came back, so it is a new workflow and this one is as it was. 409 with the reason while the copy cannot be read as a graph, such as a node Comfy Cloud lacks, or is refused (too large, no document, or your key is in it). `gone` keeps the record, since the copy may be on another account. |
| `GET /api/v1/workflows/{workflow_id}/people` | Who a run of the workflow can be of: each person with a LoRA for its checkpoint's base model. The one rule the Run popup's Person field and the people loader in ComfyUI share; the loader's people view asks it (through `/pixlstash/workflow_people`) on a canvas opened from PixlStash | `{workflow_id, family, family_label, people: [{id, name, loras: [{sha256, filename, name, trigger_words}]}], clash, unknown, note}`. `family_label`: what a person calls `family` (`Krea 2`), which the ComfyUI adapter loaders fill their `base_model` in with; null where `family` is. `note`: why nobody is offered, in the Run popup's words; null when somebody is |
| `GET /api/v1/workflows/{workflow_id}/lora-chain` | The LoRA chain in apply order, for the editor (#1478) and for the Run popup's LoRA rows on a run of a workflow by itself (#1850) | `{workflow_id, editable, refusal, source, clip_source, sink: {summary, consumers}, loaders: [{node_id, class_type, field, filename, name, strength, strength_clip, sha256, on_shelf}], added_loader_class, lanes: [{source, sampler: {node_id, class_type, title}, sink, loaders, added_loader_class}], branch_note}`; ComfyUI down is still a 200 with `editable: false`; where the model forks `loaders` is the trunk and `lanes` one entry per pass (empty for a straight chain; `source` null on the chain and set per lane when each pass loads its own model); `branch_note` says why loaders past a further branch are left as they are |
| `PUT /api/v1/workflows/{workflow_id}/lora-chain` | A copy with the chain as the owner left it: `{entries: [{node_id?, sha256?, strength?}], lanes?: [[entry…]…], name?, dry_run, overwrite?}`, `lanes` one list per lane of the read, in its order. `overwrite: true` saves over this workflow instead of as a copy (`name` is not read): it gets a new version, which is its graph from then on, and the versions before are kept (an automatic workflow's first overwrite keeps the graph read off its pictures as version 1). The card's `versions`, `version` and `version_at` say so | `201 {dry_run, name, workflow_id, overwritten, changes: [{kind, node_id, text}]}`; a dry run is `200` with `name` and `workflow_id` null; an overwrite is `200` with this workflow's id, `overwritten: true` and `name` null |
| `GET /api/v1/workflows/{workflow_id}/model-swap[?checkpoint_id=][&replacing=&slot_kind=[&cached=true][&grouped=true]]` | The graph's model files (each resolved to one shelf row or `null`), the shelf's checkpoints, VAEs and text encoders; with `checkpoint_id`, the companions recipes, and the ComfyUI runs already recorded (`history_runs`; nothing reads ComfyUI's history since #1854, so they no longer grow), have run beside it (or, when none has, the files whose layout its family declares, `via: "declared"`) and the LoRAs/ControlNets trained on another family **With `replacing`** (the Workflow tab's "Replace with…" for `PUT …/model-fix`, #1596, and the Run popup's model rows, its missing-checkpoint offer among them: one read per row, shared within one popup, #1850), `replacements: [{id, filename, display_name, via, loader, likely}]` answers instead (`likely`: the one shelf file of the kind whose name reads as the missing one's, renamed, by `SequenceMatcher` over the names without extensions, not where two do or the precisions differ; offered first, past the go-with and base-model filters but not the loader one), and `replacements_narrowed` says whether a checkpoint's offer was held to a base model, and `replacements_reason` (`no_checkpoint` \| `none_go_with_it` \| `none_loadable` \| `needs_pixlstash_nodes`) says why it is empty. With a `slot_kind` of `vae` or `text_encoder` and no `likely` replacement, `refile: {id, filename, display_name, file_kind}` (#1962) names the one shelf model whose name reads that way but which the shelf files as a checkpoint or Unclassified, so the offer cannot see it: only where both names carry a word for that kind (`vae`; `t5`, `clip`, `encoder`, …), nobody has decided its kind and no recorded workflow loads it as anything else. Filed as `slot_kind`, it is the `likely` replacement wherever the loader can load it; the read never re-files it. Every filter is required, a checkpoint's base model only while a loadable one has it: a VAE or text encoder must go with the graph's base model (`propose_companions`: the owner's workflow sets, then recipes and ComfyUI runs; `declared` is the untested cold case), a checkpoint must share the missing one's base model (its shelf row's, else the one base model the graph's LoRAs and ControlNets agree on, else the one its own file name reads as by whole tokens, `identify`'s `filename` source and never a fuzzy match, and then any checkpoint of that family counts, `maybe` included; unnarrowed when none says, or when no loadable checkpoint has it, so a guessed base model never leaves nothing to pick), and every kind must be loadable by every loader naming the file, checked with the rewrite's own rule (`listed_as`) when ComfyUI answers and by file type when it does not, so a core loader is never offered GGUF. Read off the graph with the owner's fixes applied; 409 when it loads the file in no slot a fix can fill (of `slot_kind`, when given), or in slots of two kinds and `slot_kind` does not say which. A file the loader does not list is offered anyway when a run can load it through a PixlStash loader (`PUT …/model-fix`'s swap rule, `plan_pixlstash_swap`; a checkpoint by shelf row through `PixlStashCheckpointLoader`, only with ComfyUI on this computer, `swap_in_pack_nodes`), with `loader` naming that node; `needs_pixlstash_nodes` says that is the only thing missing. Every candidate carries a `verdict` (`likely` \| `maybe` \| `unknown` \| `unlikely`, or null): a checkpoint's against `replacing_base_model`, the base model it is narrowed by (same base model, same family, base model never read, another), null when nothing says; a VAE's or text encoder's from its `via` (`grouped`/`checkpoint`/`base_model` likely, `family` maybe, `declared` unknown). A checkpoint also carries its `base_model`. With `&grouped=true` (the Workflow tab, for a missing checkpoint) nothing is held to the base model: every loadable checkpoint is offered, and `replacements_narrowed` says whether the ungrouped answer would have been narrowed. With `&cached=true` (the Workflow tab, which asks once per model row of every workflow selected) what each loader lists is read from the one-minute `/object_info` cache instead of from ComfyUI; the Run popup asks without it, and a run checks its picks against a fresh read either way | `{slots: [{filename, kind, model}], checkpoints, vaes, text_encoders, checkpoint_family, checkpoint_modality, proposals: {vae, text_encoder: [{id, filename, display_name, family, via, recipes, history_runs}]}, flags: [{filename, kind, base_model, family, modality}]}`, and with `replacing`, `replacements: [{id, filename, display_name, via, loader, likely, base_model, verdict}]`, `replacements_narrowed`, `replacing_base_model`, `replacements_reason` and `refile: {id, filename, display_name, file_kind} \| null`. `modality` is `image`, `video` or null (the base model does not fold to a known one); a LoRA or ControlNet is flagged when its family OR its modality differs from the checkpoint's, the flags name both modalities when they differ, and the `family` proposal step never crosses modalities. `checkpoints` is filled on the call without `checkpoint_id` only, narrowed to what the workflow's first base loader could load |
| `POST /api/v1/workflows/{workflow_id}/set-clone-plans` | What the Workflow tab's *Change model set…* reads (#1850; it turns a plan's `swaps` into unsaved model picks and writes nothing), and before it what Clone onto a workflow set drew: per set asked, the files the clone takes from it and the graph's model loaders before and after, run through the clone's own rewrite on a copy (nothing is written). **Read off the graph a run submits**, with the owner's replacements for models this machine lacks applied (`PUT …/model-fix`), so every file the plan names for the graph (`swaps` keys, `takes` keys, `loaders[].was`, `base_filename`, `unpaired_bases`) is the one its loader loads, the replacement where there is one, as the fix names it; and a set holding the original a replacement stands in for is no swap, since naming that file on this workflow loads the replacement. Body `{sets: [{key, checkpoint_ids, model_ids, picks?}]}`, the client's set keys, each set's checkpoints (or diffusion files; a two-model graph takes one per base loader) and its other shelf models; `picks` is the owner's own pairing, a VAE or text-encoder file of the graph -> the model of `model_ids` its loaders take (422 when it names another model, or one model twice) | `{base_filename, base_model, plans: [{key, fit, reason, warning, base_model, keeps_loras, swaps, unpaired_bases, takes, choices, maps_cleanly, loaders: [{node_id, kind, was_class, now_class, was, now, pack, installed, was_type, now_type}]}]}`. `fit` is `same_base_model` \| `same_family` \| `other` \| `wont_load` (with `reason`: no checkpoint, "Needs a <loader>", or a file ComfyUI does not list and a run would not load off the shelf); `warning` is "Used for <types>, not <type>" on a set that is **not** refused but whose checkpoints' recipes are all of another kind of workflow than this one, the kind being the workflow type with a video workflow told apart by whether its graph loads a picture, `Text to Video` or `Image to Video` (a checkpoint no recipe names is warned about nothing; null on a `wont_load` plan); `keeps_loras` is false whenever either base model is unknown; `takes` is each VAE or text-encoder file of the graph -> the set's model id its loaders take (changed or not: a file the graph already loads is kept, the rest are paired by name) and `choices` the set's model ids by loader kind (`vae`, `clip`), which together are what a re-plan's `picks` is built from; `maps_cleanly` is true when the set's checkpoints, VAEs and text encoders fill the graph's loaders of those kinds one for one and, onto another family, every CLIP loader takes the type the new model loads as (never for `wont_load`); `was_type`/`now_type` are a CLIP loader's `type` before and in the clone (null for other loaders); `pack` names the node pack a changed `now_class` comes from, `installed` whether ComfyUI has it (null when not asked) |
| `POST /api/v1/workflows/{workflow_id}/clone-with-models` | No frontend caller since #1850, when the clone dialogs went (a model is changed on the Workflow tab and saved). A copy of the base graph with model files replaced, named as asked, as a **new manual workflow** made from this one (`from_name`), never folded into it. A file of another type swaps its loader's class too (a `.gguf` into `UNETLoader` makes it `UnetLoaderGGUF`), and a class ComfyUI lacks gets its file unchecked rather than a refusal, as does a file ComfyUI does not list that a run loads off the shelf through the pack's loader (`_loads_off_the_shelf`, #2009). Body `{name, swaps: {graph filename: new filename}, loras?}`; `loras`, in `PUT …/lora-chain`'s `{entries, lanes}` shape and read against the original's chain, rewires the LoRAs (`{entries: []}` removes them) and needs ComfyUI (503). All or nothing: 409, and no file, when any swap could not be written (`not_in_graph`, `not_on_comfyui`, `several_on_comfyui`) or when every swap names the file already loaded. `verified` is false when any name went in unchecked | `201 {name, workflow_id, swapped, unswapped: [{was, now, reason}], loaders: [{node_id, was, now, pack, installed}], verified}` |
| `DELETE /api/v1/workflows/{workflow_id}` | Delete a **manual** workflow: its document goes to the trash by way of the watched inbox, its pictures return to the automatic workflow their graph is in and its saved recipes become unfiled | `{deleted, workflow_id}`, `deleted` the workflow's name; **409 on an automatic id** (hide it instead) |
| `POST /api/v1/recipes/{recipe_id}/extract-workflow` | Make a saved recipe a manual workflow: the graph Run would build for it (the run planner's own), seeds and picture inputs left for a run, ComfyUI not asked. Works for a recipe whose workflow is gone, on the graph it was saved from | `201 {workflow_id, name}`, the new manual workflow and the recipe's name; 404 no such recipe; 409 no graph left to build on |
| `GET /api/v1/recipes?unfiled=true` | The saved recipes on no workflow this machine holds (NULL, deleted or moved): the Workflows view's "Unfiled recipes", each offering Extract workflow and Delete. Extract is disabled, with its reason, on a row whose `extractable` is false: the card it was saved from is gone too (a deleted manual workflow's), so extraction would 409 | `[SavedRecipeOut]`, the list route's own shape, `pictures` always 0 (no credit), plus `extractable` (null in every other listing); 400 with a `workflow_id` |
| `GET /api/v1/recipes/{recipe_id}/export` | The saved recipe as a file | `{filename, recipe, shares: [string]}` |
| `GET /api/v1/recipes/used?workflow_id=…` | Every look this workflow's own pictures were made with (filed as the grid files them, `predicate_filter.filed_as`: a live manual workflow's are its runs, by `run_workflow_id`, and an automatic workflow's are its variants' less those), a saved recipe's included and flagged `saved`. `workflow_id` repeats for a selection of several and the answer is the union. **The Recipes tab's list, filled without anybody pressing Save** | `[{prompt, loras: [{filename}], pictures, cover_picture_id, saved}]` |

Five rules the client must not re-derive:

1. **The workflow export is scrubbed and the recipe export is not, and that is
   the whole difference between them.** The export blanks the prompt and
   caption targets **and every other widget a person could have written in**,
   nulls seeds, empties every LoRA slot that does not load a LoRA of the
   workflow's default recipe (#1623; before it, every slot not marked
   `structural`) — **by filename and by digest** — strips `_meta` titles, blanks picture file
   names and anything in a widget named like a key or a password, resets output
   paths (`filename_prefix` names a folder on the owner's disk), drops
   `checkpoint_id` (a row id in this machine's database), and drops any model
   name the model shelf cannot vouch for along with the *folder* of the ones it
   can. A recipe
   *is* the prompt and the LoRA names, so its export withholds nothing and
   says so in `shares` instead — which is the list the export dialog puts in
   front of the owner before they agree to it.
2. **`removed` names categories, never values.** "prompts", "seeds", "LoRA
   slots that are part of the look", "node titles", "picture file names",
   "where the pictures were saved", "the folders your models are filed in",
   "model names this machine does not hold", "values in fields named like a key
   or a password". "node titles" appears only when a title is not ComfyUI's own
   default (the node's class name), so a category in this list always means
   something a person put there. A forgotten model name sitting in
   a LoRA widget reports as the **model** category, not the LoRA one: it is a
   forgotten model name, and calling it "part of the look" would tell the owner
   the opposite of what happened. A response repeating the prompt
   it withheld would be the leak the scrub exists to stop, so a client wanting
   to tell the owner what came out renders these strings and has nothing else
   to render.
3. **A model name the shelf does not hold does not travel, and that is
   stricter than the Ghosts filter on purpose.** Forgetting a model's name
   deletes its hub rows and rewrites no graph, so a picture's embedded
   metadata still names the forgotten LoRA in full and resolving a source from
   that picture would carry it straight back out. The export checks the shelf
   rather than the ghost list, so a name nobody on this machine holds is blank
   in the file — including a name the ghost list can no longer see because
   forgetting it is what removed it from there. **Prose is found by widget
   name across the whole graph**, never by asking which node the sampler
   reads: that question returns nothing for a hires-fix graph with two
   samplers, and names widgets (`text`) that an SDXL encoder (`text_g`,
   `text_l`) does not have. Three further rules catch prose no widget name
   announces: a raw-string primitive (`PrimitiveStringMultiline`, `String
   Literal`) handing its value into an encoder, the reducer's own backstop (a
   newline, or longer than a filename can be), and whitespace — a combo token
   ComfyUI would offer has none, and a filename is tested for first. What is
   left is a single word, on an unknown node, in a widget no rule names.
4. **Duplicate and Insert loader make a manual workflow and never change
   one.** Each is a new record named `… (copy)` / `… (LoRA)` (identical copies
   are allowed; no file is written), both are **unscrubbed** — they stay on this machine
   and are meant to run — and both emit `workflows_changed` with
   `reason: "imported"`. Insert loader reaches the owner's ComfyUI for
   `object_info` (503 when it cannot) and answers 409, with the sentence, where
   the splice cannot be made honestly: no model source, several models or text
   encoders. A node that already loads a LoRA its own way does not stop it: the
   loader goes in the MODEL path alongside it. **It
   chooses no LoRA**: the loader lands at ComfyUI's own widget defaults, the
   way dropping the node in ComfyUI would leave it, so the client tells the
   owner to pick one rather than presenting the copy as ready to run.
5. **Delete is for a manual workflow only.** An automatic workflow is not a
   record, and `DELETE` answers 409 telling the client to hide it instead —
   its variants and its pictures always stay either way. A manual one's
   document goes to the system trash through the watched inbox; its pictures
   stay, back on their automatic workflow.

Five things the two sides have agreed and neither may drift from:

1. **The list is one row per topology, never per recipe.** ~192 rows against
   ~617 on the owner's library. The frontend never flattens the variants into
   the list, and the backend never returns them there.
2. **Both hashes are 64-character SHA-256 hex, checked and not trusted**, on
   every route. A malformed one is a 422 naming the parameter.

   A well-formed hash this machine has never filed is a **404 on the two routes
   that resolve a hub object** (`/variants` and `/recipes/{h}/graph`), because
   an empty 200 there would read as "this workflow has no variants" rather than
   "this machine does not have it". It is **200 with an empty list on
   `/pictures`**, and that is not an inconsistency: that route never opens the
   hub. It asks the vault which of *its* pictures carry the hash, and "none"
   is the true and complete answer for a topology this library never used —
   which is the same answer a topology the hub *does* know gets when its
   pictures are all in the Scrapheap. Making it 404 would buy a hub round trip
   per tile strip in order to distinguish two states the caller draws
   identically.
3. **`assets` is a SET and `adapter_slots` is a count, and they answer
   different questions.** A topology row's `assets` are the distinct files its
   variants name *between them*, de-duplicated server-side; `adapter_slots` is
   how many adapters **one run** loads. The frontend builds the row's only
   identifying line from the second, never from the length of the first — the
   owner's largest family is 159 character LoRAs in one slot, and a descriptor
   built from the names claims the graph loads all 159 at once. A **variant**
   carries no `adapter_slots` and needs none: every name on a recipe is a file
   that run actually loaded, so the client counts them there.

4. **An empty `assets` list is a state, not a missing field.** Forgetting a
   model's name is a row delete in the hub, so the graph stays and only the
   ability to say which model it was is gone. `forgotten_models` counts those
   (read off the document's unresolved asset references; a maximum over
   variants on a topology row), so the client says "3 models, names forgotten"
   (or "a, b, names forgotten", with no number beside a union of names) and
   keeps "no model names" for a graph that names none. `ghosts` (this
   library's picture ghosts) and `model_ghosts` (names for models not on the
   shelf) are what the toolbar's Ghosts toggle filters on, client-side.
5. **`runnable` is always `false`, and it is in the payload rather than in a
   comment.** The stored document has its parameters, seeds and prompts nulled
   and names its assets by an opaque reference — which is what lets a workflow
   outlive the pictures it made — so it describes the graph and will not open in
   ComfyUI. What ships as a download is
   `GET /workflows/{workflow_id}/export` below, which resolves a runnable graph and
   scrubs it; this route's document is for reading, not for opening.

Every route is `OWNER_ONLY`. That is a decision, not a default: the counts are
read across every non-deleted picture in the vault, so a scoped token holding
them would learn the size of the whole library one workflow at a time. There is
therefore no scoped/narrowed variant of these routes, and adding one means adding
a narrowing parameter and a policy to check it against.

**The cards (v1.12 B3) sit beside the topology list, not on top of it.** The
shipped Workflows shelf reads `GET /workflows` and keeps working until F1b
swaps the route; B9 then moves the grid onto `/workflows` itself. Six things
the two sides have agreed:

1. **The entry's shape is `frontend/src/utils/workflowCard.js`, and the
   backend serves that document** with no mapping layer. Since #1623 it is one
   entry per workflow keyed `id`, and the fields are the ones in the `GET
   /workflows` row above; each slot is `{name, title, icon, base_model,
   base_model_folded, sha256, base_model_family, base_model_canonical, mark, mark_tab, mark_colors,
   mark_icon, mark_letters, mark_band, kind, quant, slot_label}` (the `mark*` fields are #1951's named
   tile, not the pre-#1623 card mark), and the stack
   fields are gone. The historical notes below that speak of a card, a stack
   or a mark describe the contract before #1623.

   **`cover_ids` pairs with `covers` by POSITION, and that is the contract.**
   Same order, same length, built from one candidate list. It exists because
   the Workflows grid opens the picture a cover draws (#1455) and the only
   other route to that id is to parse it out of the thumbnail URL — a path
   shape, not an interface. A client pairs the two before it drops an empty
   entry, or the strip opens the wrong picture from the right tile
   (`utils/workflowCard.js:coverPictures`); the server side is asserted by
   `tests/test_workflows_api.py::test_cover_ids_name_the_pictures_the_cover_strip_draws`
   and, where an owner-chosen cover rebuilds the strip, by the chosen-cover
   test beside it.

   **`name` is never null**, and that is part of the contract rather than a
   convenience. `workflow_attr.name` is written only on an explicit rename, so
   most cards have none — and the card's name row is its only identifying text
   while `InfoPopover` puts it straight into an `aria-label`, so a null renders
   an empty row and the label "About null". The server resolves it: the owner's
   name, else the workflow file that runs the card (without its extension),
   else the card described from what it loads and does — `Krea 2: Text to
   Image + FaceDetailer` — else, with no base model to name, what it does
   (`Upscale`), else `Workflow`. The described one names the base model as the
   model shelf names it (every one of a two-loader graph such as a Wan 2.2
   high + low pair, joined ` + `, once each, never saying which is which) and falls back to the filename stem for a model this
   machine has never scanned. Two cards that would print one generated name are
   numbered (`Upscale (2)`, in `workflow_id` order); the ⓘ panel carries what
   the number does not say.

   **A slot's `name` is DERIVED, and `quant` is what was taken out of it.** The
   server serves `model_utils.derive_model_name(...)` — no folder, no
   extension, no quantization postfix — so a chip reads `t5xxl` rather than
   `t5xxl_fp8_e4m3fn.safetensors`, and the card's own generated `name` row
   (`_display_name`) loses the postfix with it. `null`, never `""`, for a slot
   whose name the recipe did not record; a name that is *nothing but* its
   quant falls back to the file's own string, the way a model shelf row does.
   `quant` is one canonical id (`bf16`, `fp8_e4m3`, `q4_k_m`, `int8`,
   `mixed`), null where nothing records it — the model shelf's own column
   where this machine holds the file, the filename postfix otherwise. **It is
   an id and not a label**: `FP8 E4M3` is display copy and lives in the client
   (`utils/modelShelf.quantBadge`), the way slot kinds already do. A client
   showing the name must show the badge beside it, or two quantization builds
   of one model read identically.

   `GET /pictures/{id}/recipe`'s `model_slots` carry the same `quant` under
   the same rules, so the lightbox and the card agree; its `name` stays RAW
   there, because it is the model shelf lookup's own key and what the chip's
   hover text shows.
2. **Two layers reach the client: a workflow and a recipe.** An entry is a
   **workflow** (`id`), and every value that used to tell cards or stack
   members apart - a checkpoint, a LoRA, a parameter, a stage on or off - is a
   **recipe** value: the workflow's `default_recipe`, a saved recipe's
   overrides over it, or one run's body. No route names a card key, a slot
   mark or a stack member any more; the card (topology plus non-LoRA models)
   and the `workflow_recipe` / `structural_hash` tier, which this API calls a
   **variant**, are internal storage a workflow's figures are counted over. A
   *saved recipe* is the look a person keeps, filed on its `workflow_id`, so
   `saved_recipe_count` is a real count rather than a placeholder.
3. **`rating` and `rank` are different numbers and neither substitutes for the
   other.** `rating` is the plain mean of the stars a card has and is `null`
   when it has none; `rank` is the Bayesian mean the grid is *ordered* by,
   smoothed towards the library's own mean rating, and is meaningless shown on
   its own. A card nobody rated has `rating: null` and a `rank` near the
   library average, which is the point of having both. `rating_counts` is
   the five integers behind `rating`: how many kept pictures carry each star,
   1★ first (a cleared 0 counts in none).

   **`last_used` (v1.12 F1a) is the third of these and is nobody else's job.**
   It is when a kept picture was last made by any variant of the card, in the
   same ISO spelling `GET /workflows` already serves, and `null` when the card
   has no kept pictures. The Workflows grid offers *Recently used* beside *Your
   ratings* and *Picture count*, and nothing already on the card carries it:
   `rank` is a rating and `covers` is an order, not a date. A client sorting by
   it puts `null` BELOW every dated card — reading "never" as a date is how a
   workflow with nothing to show would outrank every workflow made before 1970.

   **`created_at` and `changed_at` date the workflow itself**, for *Recently
   created* and *Recently changed*, with the same `null`-last rule. A manual
   workflow: its document's storing and its newest version (a graph saved
   over it). An automatic one: the first and the newest of its
   recipes the hub has seen (`workflow_recipe.first_seen_at`), a new variant
   being the workflow changing. The owner's edits to name, notes or defaults
   carry no date and do not move either.
4. **The grid draws one card per workflow (#1623).** A workflow is a group of
   variants sharing a core and a set of base-model families (`auto:<64 hex>`,
   opaque; one topology can hold several); its card is the base card's
   (`base_topology`), with counts, covers and rank over every card of every
   topology in it, and `topologies` lists them all. There are no
   stacks on the wire any more: `stack_size`, `stack_id`, `member_keys`,
   `members`, `differs_by` and `differs_by_detail` are gone, with the stack
   routes that addressed them. What used to tell stack members apart — a
   checkpoint, a LoRA — is a recipe value now: `recipe_values` counts the
   checkpoints and LoRAs the workflow's kept pictures used, and each name is a
   value `GET /pictures?workflow=<id>&comfyui_model=…` (or `comfyui_lora`)
   filters on.
5. **Nothing is precomputed, and `cards` is not everything.** The grid is three
   vault queries in one session — one `GROUP BY workflow_structural_hash`, one
   `ROW_NUMBER()` window and one `GROUP BY workflow_id` over the saved recipes,
   plus the model and LoRA values behind `recipe_values` — joined in memory to
   the hub's card rows, with no aggregate table, so no client may assume a
   figure is stable across a rating or an import. Hidden cards and one-offs are
   excluded and returned as the counts `hidden` and `one_offs`; both still open
   by key on the detail route, because hiding is a decision about the grid
   rather than a deletion.

   **A one-off is all four of**: fewer than three pictures, never rated, never
   imported as a file, and with no saved recipe on it. The fourth clause is
   B6's: saving a look is the plainest statement that somebody means to run a
   workflow again, so a card carrying one is never folded into the count.

   **Any stored workflow counts as imported**: One-Offs is for workflows
   known from their pictures alone, so a stored workflow is listed the
   moment it arrives. The test is the card's wire `imported`, "has a file".

6. **A card can have no variant at all, and `variant_count: 0` is how a client
   knows (#1466).** ComfyUI saves in *editor* format unless somebody
   deliberately exports the API one, and an editor-format file names its widget
   values by position: filing it writes a topology and no recipe, so its card
   key is the topology's alone and no `workflow_variant` row carries it. Such a
   card is a stored workflow file and nothing else — no pictures, no cached
   slot list, and a null `core_hash`, so it is a workflow of its own,
   `auto:<topology_hash>`, unless another card of its topology has a core.

   **Its `models` and `loras` are recovered from the file, not read off a
   recipe**, and they carry the same fields as any other card's: `name` is the
   graph's own string put through `derive_model_name` (see §2.3's slot note),
   `title`, `icon` and the two `base_model` spellings are
   the model shelf's where the shelf holds the file, and `kind` is the loader's real slot
   (`unet` for a Flux graph, never `checkpoint` by default). `slot_label` is
   null on every one of them, because a slot label is an address inside a
   stored topology and this card has none — so nothing here can be the target
   of a write. A LoRA recovered this way is named: it is in the file, and
   there is no recipe to fill it.

   **An empty row is "not read", never "has none" — and that is per ROW.**
   The recovery finds loaders by class, over `MODEL_FILENAME_FIELDS` (through
   `model_filename_fields`, which also reads a ComfyUI-MultiGPU wrapper as the
   loader it wraps), and no
   list of classes is every loader there is: a graph can have its LoRAs
   recovered and its base model missed, so a non-empty `models` does not mean
   the card was read either. A client renders any empty row on a
   `variant_count: 0` card as unread; `checkpointUnread` and `lorasUnread` in
   `utils/workflowCard.js` are the shipped reading of it.

   `mark`, `mark_tab`, `mark_colors`, `mark_icon`, `mark_letters` and
   `mark_band` (#1951) are the tile the server names for a slot of a known
   base model, the same six fields as on
   its `GET /checkpoints` or `GET /adapters` row
   (`known_base_models.model_tile`), so a client draws the tile without a
   table of its own; all null keeps the generated mark. The card draws it; the
   ComfyUI pack does not read these fields yet.

   `icon`, `base_model` and `base_model_folded` are served on **every** card's
   slots, not only
   these: they are what the model shelf draws a model with, and a card that has
   to draw itself out of its models rather than its pictures would otherwise
   need a second request per model to do it.

   `sha256` and `base_model_family` name the shelf file a slot loads and the
   family of the base model the shelf identified it as
   (`model_shelf_service.base_model_family`: filename guesses included, the
   same value as `base_model_family` on its `GET /adapters` or
   `GET /checkpoints` row, where `family` stays the stated-only one). `sha256`
   is null where the shelf does not hold the file or the name could be more
   than one file; a base model's `base_model_family` is then the one its
   filename names (`flux1-dev` is `flux1`), null only where that names none. They let a client narrow workflows to a LoRA's base model, and
   match the checkpoint against a hand-made workflow set, without another
   request: Create with LoRA… does both (`frontend/src/utils/loraWorkflows.js`).

   **Every way in makes a manual workflow, and no file.** `POST
   /api/v1/comfyui/workflows/import` answers `{status, name, matched: false,
   workflow_id}`, a new manual workflow (`overwrite` and `keep_both` are gone
   with the folder), or **409** `{code: "workflow_exists", message,
   workflow_id, name, hidden}` when its runnable graph is a manual workflow's
   saved graph already, layout aside (#2347; backend §5). The Workflows view
   lands on that card, turning on *Show hidden* for a hidden one, and pulses
   it beside a note naming it; the MCP import tool reports the same detail. The watched inbox
   deduplicates on `workflow_origin` only, so a restart
   re-imports nothing. `POST /api/v1/comfyui/workflows/{workflow_name}/card`
   (`OWNER_ONLY`) makes a **built-in** workflow file a manual workflow once
   (`origin: builtin`) and answers `{name, workflow_id}`. Start-up does the
   same for every built-in never listed (`list_builtin_workflows`), so this is
   only the explicit way back for one the owner removed. 404 for an unknown name or a user file (data step 7 made that a
   workflow already, and one deleted must not come back), 409 when it is not
   a workflow. A document past `MAX_WORKFLOW_FILE_BYTES` serialised is a 413
   on every route that stores one.

   **The first read that needs a manual workflow's graph converts it on the
   server and stores the conversion**: the inspector's defaults
   (`GET /api/v1/workflows/{id}` and every write answering with it), Run,
   preflight, Open in ComfyUI and the file gestures (`_card_source`). All of
   them read the document through
   `workflow_card_service.converted_manual_document`, which converts an
   editor document that has no conversion yet with `convert_ui_graph_to_api`
   against ComfyUI's `object_info` (cached a minute, failures too) and stores
   the API graph as `api_document` on the version it converted, exactly where
   the node's conversion goes. **Stored only while that version is still the
   current one and only where no conversion is stored**, both checked in the
   write transaction (`set_manual_api_document(..., keep_stored=True)`). Every
   later read, and every reader (parameters, defaults, models, the LoRA
   chain, Run), then sees the same graph whether or not ComfyUI answers. A
   refusal (ComfyUI not answering, a node it lacks, a widget count that does
   not match) stores nothing, still answers `ui_format`, and the next read
   tries again. There is no manual step. Extract workflow from a saved recipe
   asks ComfyUI nothing, so it converts nothing. An editor-format workflow FILE is
   still converted per read and never stored (`_converted_document`).

   **A conversion from ComfyUI wins over the server's (#1530).** `POST
   /api/v1/comfyui/workflows/convert` (`OWNER_ONLY`) takes `{name, workflow,
   output}`: what ComfyUI's own `app.graphToPrompt()` returns for the workflow
   on its canvas, sent by the ComfyUI-PixlStash node one workflow at a time,
   the gesture starting in ComfyUI. `workflow` is matched against the manual
   workflows' documents by content (stored first, as an import would, when
   nothing matches), and `output` is stored as the API document of every one
   holding it; the document itself is never changed. A manual workflow then
   runs and takes parameters from the API graph. The response is `{name,
   matched, workflow_id, left_out}`: the (first) manual workflow, whether it
   already held the document, and the LoRAs attached to a person that the
   graph loaded (`{node_id, class_type, field, sha256, character_ids, lora,
   people}`). Those are no part of a workflow (rule 4 of #1846): they are
   taken out of the stored `output` row by row, the loader for picking people
   comes off, and the editor document is stored without the picks (#1852).
   It is never a version of another workflow. It replaces a conversion the server stored; the
   server's never replaces one already there, so whichever arrived first,
   ComfyUI's is the one kept. Parameters and defaults are read from the stored
   conversion only; a client reads a manual workflow with no defaults and
   which will not run (`ui_format`) as an editor document the server could
   not convert, and offers Open in ComfyUI.

**The file-keyed workflow routes are retired (#1410).** `GET` / `PUT
/api/v1/comfyui/workflows/{workflow_name}/inputs` (#1305), `GET .../parameters`
and `PUT .../pins` (#1306), `POST .../run` (#1307), and `POST
/api/v1/comfyui/run_i2i`, `run_t2i` and `run_recipe` are gone. They addressed a
workflow by **file name**; a card is content-addressed and carries its own
defaults, pins, inputs and slots, so the contract for all of it is the card
routes above plus `POST /api/v1/workflows/run` (§2.2 and §11.2). The hub's
file-keyed `workflow_picture_input` and `workflow_parameter_pins` tables stop
being read; the hub is append-only, so they are not dropped.

**Where a LoRA loader would go (#1376).**
`GET /api/v1/comfyui/pictures/{id}/recipe` carries `lora_insertion: {plan,
reason}` when its `lora_slots` is empty, `plan` being `{model: {node_id, class_type, output}, clip: … | null,
rewires: [{node_id, class_type, field, type}], also: [{model, clip, rewires}],
pixlstash_loader}` (`also` holding one more splice per further copy of a model
the graph loads several times, empty otherwise) and `null`
with a `reason` when no loader can go in (several different models or text encoders, a
second model chain of another kind, a CLIP source that reads the model, no
model, a link neither end can type - a node this ComfyUI lacks read by an input
whose type is unknown too - ComfyUI unreachable). A node loading a LoRA its own
way, or a missing node whose reader declares a non-model type (a seed from an
uninstalled pack), does not stop it.
`pixlstash_loader` says the digest loader could be the one
inserted, which needs the ComfyUI-PixlStash pack installed. A run recomputes
the plan rather than trusting one sent back, and the loader is the run's, never
written into the stored file.

**The list's LoRA slots carry no `value`** (#1310). Each row of
`GET /api/v1/comfyui/workflows` reports `lora_slots` as `{node_id, class_type,
field, by}`, `by` being `filename` for a core loader and `digest` for a
ComfyUI-PixlStash one; a stacker's slots share a `node_id` and differ by
`field`, and an empty list means the graph has no loader. The values are on
the card detail read and on the picture-scoped
`GET /api/v1/comfyui/pictures/{id}/recipe`. The list is `OWNER_ONLY`, like
`GET /api/v1/workflows`: it names every stored workflow file, whatever the
Workflows view hides, so no share-link token reads it.

`GET /api/v1/comfyui/workflows` carries `has_selection_input` and `runnable`
(a save node, in API format). The selection path offers a runnable workflow
where `has_selection_input` is true, and the toolbar one where it is false.

**The pictures a workflow made (v1.12 B5; `workflow` since #1623).**
`GET /api/v1/pictures` takes `workflow=<workflow id>`, which is how a workflow
opens onto its own grid without a route of its own: the server resolves the
workflow to the variants filed under its topologies
(`workflow_card_reads.variants_in_workflow`) and matches
`picture.workflow_structural_hash` against them. It narrows like every other
filter on that route, so `workflow=<id>&comfyui_model=<value>` is "this
workflow's pictures made with that checkpoint" - which is what a
`recipe_values` entry is for - and `workflow_lora=<asset:…>` narrows it to one
LoRA file. `workflow` is repeatable (#1797): `workflow=<a>&workflow=<b>` is the
pictures of either, OR'd like `comfyui_model`; `workflow_lora` narrows only a
single workflow and matches nothing beside several. **A workflow no picture was made with answers with an empty grid,
never the whole library**; a client that treats "no results" as "filter
ignored" would be reading it backwards. The id itself comes from a workflow
read, or from `GET /api/v1/comfyui/pictures/{id}/recipe` (§11.2), which reports
the workflow the picture's own variant is in. `workflow_key` and
`workflow_stack` are gone with the card and the stack.

---

**Templates from the owner's ComfyUI, and drafts (#2000).** The Workflows
view's Templates tab reads `GET /comfyui/templates` (`listTemplates`):
`{comfyui_url, reachable, detail, templates}`, always 200. `reachable: false`
with `detail` means no ComfyUI answered, and `templates` is then the copy
PixlStash ships (built-ins that download files; no packs); only an empty list
is the tab's empty state. Each template is `{key, module,
name, source: builtin|pack|partner, pack_loaded, title, description,
category, media_type, tags, model_names, date, usage, size, tutorial_url,
providers, thumbnail, files: [{name, directory, url, present, downloadable}]}`,
`providers` being who a partner template's API nodes call, from ComfyUI's
`logos`; a partner card wears ComfyUI's own "Partner API" crown badge.
`downloadable` is `POST /model-downloads`' own lookup by name (the committed
template list), so a pack file with a `url` can still be false; the card menu's *Download
missing models* sends each missing one. `present` is
worked out on every read, and a `models_arrived` re-reads the list the tab
holds (`onModelsArrived`) without `refresh` (so ComfyUI is asked again only
once the server's ten-minute listing has lapsed), keeping the list it has if
ComfyUI does not answer. Readiness (ready,
missing, partner, pack not loaded) is the client's reading of `source`,
`pack_loaded` and `present`, and the server sends no sizes per file. Its
picture is `GET /comfyui/templates/thumbnail?module=&name=`, built by
`templateThumbnailUrl` and never as a raw path. `POST /comfyui/templates/add`
takes `{templates: [{module, name}]}` (1 to 50) and answers `{added:
[{module, name, workflow_id, title, draft, problems}], failed: [{module,
name, detail}]}`, announcing the new workflows as `imported` like an import.
When ComfyUI does not list its nodes (it is down, the shipped list) each is
stored as a draft whose `problems` say so; it converts on the next run or open
with ComfyUI answering.
A stored template that did not convert is a **draft**: `WorkflowCard.draft`
on the grid and detail reads, until ComfyUI saves it. The client offers no
Run on one and offers *Open in ComfyUI* as the way to finish it; the server
refuses a run of it with the `ui_format` reason all the same.
`GET /workflows/{id}/graph` answers a draft with a 409 unless asked with
`drafts=true`, which ComfyUI-PixlStash does from #2000 on: then `draft: true`,
`workflow: null` and the template as `editor`.

### 2.3b The ComfyUI connections contract (#2167, #2194, #5396)

Every ComfyUI the owner can run on is a connection, and each one linked to the
ComfyUI-PixlStash nodes has **its own key**, kept when the owner switches.
Switching is still a `comfyui_url` PATCH of `/users/me/config`, which Run on
and Settings' radio both send.

**A connection is on this computer, or it is Comfy Cloud** (#5396): a
`localhost` or loopback address, or `host.docker.internal` when PixlStash runs
in Docker. Every route that takes an address answers 400 with the reason for
any other, and asks it nothing. A connection an older build saved on another
computer stays listed with `unsupported` (the reason), has its key revoked at
start-up, fails a link at `reach` with reason `other_computer`, and a run on
it is a 409 with the same reason. Link `exposure` is `"listening"` or null.

| Route | Policy | Answers |
|---|---|---|
| `GET /comfyui/connections` | `owner_only` | `{connections: [{id, name, url, status, gpu, vram_mb, nodes, cloud, link, unsupported}], current}`. `cloud` is true for Comfy Cloud, which has no nodes, link or address to edit. `status`, `gpu`, `vram_mb` and `nodes` are what the newest probe of that address said (`nodes`: whether the ComfyUI-PixlStash nodes can open a workflow there; null when not known). `link` is that connection's own link in `GET /comfyui/link`'s shape, `{linked: false, …}` when it has none. `unsupported` is why PixlStash no longer works with it (on another computer), null otherwise. |
| `POST /comfyui/connections` | `owner_only` | Adds `{url, name?}` without switching; the list. 400 for Comfy Cloud's address and for one not on this computer. |
| `POST /comfyui/connections/cloud` | `local_owner_only` | `{api_key}`: checks the key with Comfy Cloud, keeps it on the server, and makes Comfy Cloud the current connection; the list, never the key. Again replaces the key. 400 when the key is refused (not 401, which signs the client out), 502 when Cloud does not answer; neither changes anything. |
| `GET /comfyui/connections/cloud/credits` | `owner_only` | `{connected, credits}`: the credits left on the Comfy Cloud account, read there on each call. Nothing is asked without a key (`connected: false`); `credits` is null when Comfy Cloud did not say, never 0. |
| `POST /comfyui/connections/cloud/loras` | `owner_only` | `{sha256}` of a LoRA on the shelf: starts sending it to the Comfy Cloud account and answers `{id, file, sha256, status, sent, total, percent, error}`, as `uploads` on `GET /workers/progress` lists it (an ended one for 30 s). 404 not on the shelf, 400 not a `.safetensors` LoRA, 409 not connected, no readable copy or already on its way. |
| `POST /comfyui/connections/cloud/loras/{upload_id}/cancel` | `owner_only` | `{cancelled}`; false when none is running. Once Comfy Cloud has the whole file it may still add it: the upload then ends `failed` and says so. |
| `PATCH /comfyui/connections/{id}` | `local_owner_only` | `{name?, url?}`; the list. A new `url` on a linked connection revokes its key first and leaves it unlinked (the client opens the Link dialog on it next). 400 bad address, one not on this computer, or blank name, 404 unknown id, 409 address taken. |
| `DELETE /comfyui/connections/{id}` | `local_owner_only` | Revokes the key first, then removes; the list. A current connection hands Run on to the first one left. 500 with the reason, and the row kept, when the key cannot be revoked. |
| `POST /comfyui/connections/{id}/link` | `local_owner_only` | `POST /comfyui/link`'s reply for that connection at its own address, current or not. |
| `DELETE /comfyui/connections/{id}/link` | `local_owner_only` | Unlinks that connection: `{linked: false}`. |
| `GET`/`POST`/`DELETE /comfyui/link` | unchanged | The same, for the current connection. The frontend no longer calls them. |
| `POST /comfyui/probe` | `owner_only` | Gains `can_open_workflows` (null when ComfyUI did not answer), recorded on the listed connection as `nodes`. 400 for an address not on this computer. |
| `POST /comfyui/pack/install`, `GET /comfyui/node-packs/{id}`, `POST /comfyui/node-packs/{id}/install` | unchanged | Take an optional `?connection_id=`, defaulting to the current connection. |

`PATCH /users/me/config` answers **409** to a `comfyui_url` that would clear
or re-address a linked current connection, since its key would be left
without a connection or bound to the old address; switching to another listed
address passes.

### 2.3c Each operation's workflow menu

Character sheet, Object sheet, Image to Image, Inpaint, Outpaint and Face
detailer each list workflows in a menu. The owner chooses what each lists on the operation's page
in the Workflows screen.

- `GET /workflow-operations` answers `{operations: {<id>: {listed, off,
  default_id}}}` for the six ids: `character_sheet`, `object_sheet`,
  `img2img`, `inpaint`, `outpaint`, `face_detailer`. An operation never chosen for has empty lists.
- `PUT /workflow-operations/{operation}` replaces one operation's choice and
  answers every operation's. Ids are kept in order, with repeats dropped. An
  id that names no workflow today is kept, as a favourite's key is. An
  unknown operation, an empty id or more than 500 ids is a 422.
- `listed` is the owner's own workflows, in menu order. `off` is PixlStash's
  own workflows they switched off: those are listed unless switched off.
  `default_id` is the one the menu starts on.
- **Which workflows fit is the client's rule** (`utils/workflowOperations.js`),
  the one the dialogs apply. The server stores the choice and checks nothing.
  The menu is PixlStash's own that fit (by name, less `off`), then `listed`
  that still fit, with the default moved to the front.
- Both routes are `owner_only`, per hub (workflow ids are per hub).

**Making a workflow fit.** A row that does not fit, and lacks more than a model,
has a button that works on a copy and asks for its name first.

- *Convert* posts `{name}` to `inpaint-copy`, `outpaint-copy`,
  `face-detailer-copy` or `sheet-copy`,
  then checks the copy by the rule above. A copy that fits, or only lacks a
  model, goes on the end of `listed`. One that does not is deleted again.
- A 409 or a 422 is the change failing. Its `detail` is the reason shown, and
  the button becomes *Clone & edit* until the workflow's version or
  `changed_at` moves. Any other error leaves *Convert* in place.
- *Clone & edit* posts `{name, operation}` to `duplicate` and opens ComfyUI at
  `?pixlstash_workflow=<id>&pixlstash_guide=<operation>&pixlstash_guide_why=<reason>`.
  The operations with no converter start on it.
- The ComfyUI-PixlStash pack then posts the canvas, `{graph}`, to
  `POST /workflow-operations/{operation}/steps` as it changes. The answer is
  `{label, title, steps: [{id, title, text, done, node_id, hint, wire_from,
  wire_to}], guide_path}`. The pack ticks the last step, `save`, itself. A
  graph past 2000 nodes is a 413, one that will not read a 422.
- `guide_path` is the Guide's entry on the address the pack already has. The
  Guide's concept pages open without signing in (`Root.vue`).

### 2.4 The `/libraries` contract

Six routes, and the split between them is a locality split rather than a
read/write one.

| Route | Tier | Shape |
|---|---|---|
| `GET /libraries` | `owner_only` | `{ libraries[], can_manage, in_docker, cli_hint, importing_uuid, importing_name, importing_path }` |
| `GET /libraries/inspect?path=` | `local_owner_only` | one verdict (below) |
| `POST /libraries` | `local_owner_only` | `{ path, name? }` → the library, `201` |
| `PATCH /libraries/{library_uuid}` | `local_owner_only` | `{ name }` → the library |
| `DELETE /libraries/{library_uuid}` | `local_owner_only` | `{ status, library, inert_share_links }` |
| `POST /libraries/active` | `local_owner_only` | `{ uuid }` → the library |
| `POST /libraries/active/downgrade` | `loopback_owner_only` | no body → `{ version, library, backup }`; every build after 2.0.4 (`GET /version`'s `downgrade_to`) |

**`can_manage` is the single gate the frontend reads.** The listing is
`owner_only` so the Settings tab renders for any owner; every management verb is
`local_owner_only` because four of the five take or write a host path and the
other two exercise authority over other principals' state. Rather than have each
control guess, `GET /libraries` answers `can_manage` from the same predicate the
authz gate applies, and `LibrariesSection` hides the whole management surface —
the Add button and the per-row `⋯` menu — when it is false. A remote session is
given a visible reason instead of controls that each fail.

**`inspect` returns one of five verdicts**, and the client branches only on
`can_add`:

| `verdict` | `can_add` | Means |
|---|---|---|
| `attached` | `false` | This exact folder is a registered library (`library` names it). `picture_count` is still what is on disk, indexed or not: a desktop first run creates the vault in a folder that may already hold pictures, and the empty library asks this to know whether to offer bringing them in |
| `overlaps` | `false` | A registered library contains it, or it contains one (`library` names it); or it overlaps a watch or reference folder of any registered library (`library` is `null`, `detail` names it) |
| `vault` | `true` | A vault nothing is using — `POST /libraries` attaches it |
| `pictures` | `true` | Pictures, no vault — `POST /libraries` starts a library over them |
| `empty` | `true` | Neither — `POST /libraries` starts a fresh one |

`headline` and `detail` are written server-side and rendered verbatim, so the
sentence naming the library that covers a folder exists once, where the rule
lives; only the button label is the client's. `picture_count_capped` is `true`
when the recursive count stopped at its entry cap, so `picture_count` is a floor
and the copy says "at least".

**The verdict is advisory.** `POST /libraries` re-inspects the path itself and
answers `409` with the same sentence if the folder became covered in between, so
a client cannot skip the rule by not asking. It requires the folder to exist
(`404` otherwise) and creates no directory: the picker makes one with `POST
/filesystem/folders`, which it already used.

Both path-taking routes answer `400` for a relative path or one resolving into a
blocklisted system directory (resolved **then** checked, so a symlink cannot
smuggle one past), and `403` for a path outside `filesystem_roots` when that is
configured. `POST` also accepts an optional `name`; without one the server uses
the folder's own, and **the picker sends one** — library names are unique among
attached libraries, so two folders both called `2024` would otherwise be
unaddable from the dialog.

**`DELETE` removes no file.** The registry clears the attached flag and keeps
the row, so the `inert_share_links` it reports stop working rather than being
revoked, and adding the same folder again revives the row — same uuid, same
tokens live again. The active library is refused (`409`); switch away first.

**A token is good in one library unless the owner says otherwise (#1787).** A
bearer token used while another library is active is answered `403 Token
belongs to a different library`, and for a token that names no resource the
detail goes on to say how to lift that. `PUT /users/me/token/{token_id}/libraries`
with `{"all_libraries": true}` makes the token act on whichever library is
active; `false` pins it to the library active now. It answers `{status, id,
all_libraries}`, `400` for a share link (its ids mean something else in the
next library) or a full-access ComfyUI link key from before the ComfyUI scope (`source_bound` with scope `ALL`), and `403` to anyone but the owner's own session on the local
network (`LOCAL_OWNER_ONLY`, and never a token, not even a full-access one
asking about itself), which is why minting cannot set it and the client makes
two calls. `GET
/users/me/token` reports `all_libraries` per row. `AccountSection` shows it as
the **Every library** switch and `ConnectAgentDialog` as **Use in every
library**; both read `can_manage` from `GET /libraries` to know whether this
caller may change it, the same answer the Libraries tab is told.

`PATCH` and `DELETE` take the **uuid only**, and only of an **attached**
library. The registry's `get` also accepts a row id and a name, which is right
for a CLI a person types at; over HTTP the handlers resolve through `by_uuid`,
because a client left open across a detach and attach would name a different
library by row id. `by_uuid` does return detached rows — that is how a uuid stays
meaningful for the tokens stamped with it — so the handlers filter them: a
library already forgotten is a `404`, not a second `200`.

`DELETE` answers `503` while a library switch is in flight. The other three do
not: these routes are hub-only and deliberately keep answering when no vault is
open, which is the state an owner recovers from. Detach is the exception because
it reads which library is active, and mid-swap that is the one thing moving.

**Moving pictures between libraries is a picture route, not a library one.**
`POST /pictures/move-to-library` (`local_owner_only`, the switch's tier) takes
`{ picture_ids, library_uuid }` and answers
`{ library_name, moved_count, moved[], skipped_locked[], copied_but_locked[],
copied_but_not_moved[], copied_source_unknown[], skipped_already_there[],
skipped_scrapheaped[], failed[] }`.
`moved[]` names the pictures that left for this library's Scrapheap, in one undo
batch, so the
grid treats them exactly as it treats a `DELETE /pictures` (ghosted tiles, one
Undo) and `ImageGrid.deleteSelected` serves both. The four `skipped`/`failed`
lists say why the others are **still here**: a locked set freezes them, the
other library already has the same file, has it in its Scrapheap, or the file
could not be copied. An id in `copied_but_locked[]` was copied into the
destination, but a set became locked before the source soft delete, so it
remains in both libraries. The
notice reports this separately and explains that Undo does not remove the
destination copy. `copied_but_not_moved[]` reports copies whose sources stayed
live after source Scrapheap processing failed, with the same destination-copy
warning. On a processing exception, the server re-reads deletions and locks
in one source read task: committed deletions go in `moved[]`, still-live locked
sources in `copied_but_locked[]`, and other live sources in
`copied_but_not_moved[]`. If that recovery read also fails, committed destination
copies are reported in `copied_source_unknown[]` instead: the source may be live
or soft-deleted, so neither `moved[]` nor a kept-source list can be asserted.
`moved_count` counts confirmed moves only. The client warns about this
uncertainty and refreshes source grid/sidebar state rather than dropping or
ghosting unknown IDs as confirmed moves. Undo does not remove destination
copies. These outcome lists do not overlap. Chunked moves share one
`X-Operation-Batch-Id` gesture id, so one Undo restores every completed chunk.
The client refreshes the grid and
sidebar after a failed chunk, including when its server outcome is unknown.
The client drops and counts `moved[]` and nothing else: an
id the server did not act on (already deleted from another tab) is in no list,
and inferring "moved" from that absence would announce a move that did not
happen. `404` for an unknown library, `409` when
it is the active one, cannot be opened, or a switch or another move is running,
`403` for a remote owner or a token that covers only the active library. The
menus list `libraries[]` minus the active and the unreachable, and nothing
unless `can_manage`, so the entry is absent with one library and for a session
the route would refuse. Backend: `docs/backend_architecture.md`
§14, *Moving pictures to another library*.

### 2.5 The share-copies contract (#2417)

Every desktop way of handing pictures to another app goes through a staging
batch made by `POST /pictures/share-copies`, never the vault's own paths.
**Copying as files and dragging out hand over the originals** (owner ruling
2026-10-31): `link_originals: true` hard-links each one into the batch under its
share name, nothing is copied and nothing is stripped, at any selection size;
stripping generation data is the job of an explicit export (the Share dialog,
the Export panel). Without that flag the route writes stripped copies:

```
{"picture_ids": [..], "keep_generation_data": false, "max_long_edge": null,
 "watermark": false, "file_names": "original" | "pixlstash" | "made",
 "link_originals": false}
-> {"batch", "directory",
    "files": [{"picture_id", "path", "name", "size", "metadata", "resized", "watermarked"}],
    "skipped": [{"picture_id", "reason": "missing" | "unreadable" | "not_found"}]}
```

`metadata` is `removed`, `kept`, or `unchanged`: a video, or an image format
the stripper does not handle (GIF, TIFF, HEIC, AVIF, BMP), goes as it is and
says so, so the dialog can tell the owner instead of promising a clean file.
An animated image and a video are never resized or watermarked, and report
`resized`/`watermarked` false, so a dialog that asked for either can say it
was not applied. A re-encode with `keep_generation_data` keeps the PNG text,
EXIF, XMP and JPEG comment, and transparency always.

**Staging root, and why main can trust it.** The copies land in
`<dir of server-config.json>/share-copies/<batch>/`. The Electron main process
starts the backend with `--server-config serverConfigPath()`, so it knows the
root on its own (`shareCopiesRoot()` in `electron/src/config.ts`) and never
takes it from the renderer. A path that reaches main for a drag or the
clipboard comes *through* the renderer, so the IPC handler that hands it to the
OS must resolve it and check it is inside that root before using it
(`requireShareCopyPaths` in `electron/src/fileClipboard.ts`, which follows
symlinks and refuses anything that is not a regular file); copy and drag-out
both use it. That keeps the `main.ts` rule: the renderer never supplies
a filesystem path main acts on unchecked.

**Copy as files (#2419).** Ctrl/⌘+C on a grid selection in the desktop app
(`useGridKeyboardNav` → `utils/copyAsFiles.js`) links the originals into a
batch (`link_originals`), then
hands their paths to `media:copyFiles` (app-window gated). There is no
Electron API for a file list on the clipboard, and `clipboard.writeBuffer`
keeps one custom format per call (each call replaces the clipboard), so main
writes the one the file manager reads:

| OS | Format |
|---|---|
| Windows | `CF_HDROP`, via `Set-Clipboard -LiteralPath` in Windows PowerShell 5.1 (paths passed in a temporary UTF-8 list file). A `writeBuffer('CF_HDROP')` would register a new format by that name, not the standard one. |
| macOS | `NSFilenamesPboardType` (a plist array of paths) |
| Linux | `x-special/gnome-copied-files` (Nautilus, Nemo, Caja, Thunar); `text/uri-list` when `XDG_CURRENT_DESKTOP` names KDE (Dolphin) |

So files and a bitmap cannot share the clipboard here. The grid copies files;
the lightbox's Ctrl/⌘+C stays "Copy picture" (a PNG via `media:copyPng`) for
apps that only take images. On Linux a GTK desktop's chat apps that read only
`text/uri-list` get no files; offering both would need a native helper.

**Drag-out (#2420).** In the desktop app a picture drag from the grid started
with Ctrl held (Option on a Mac) is an OS file drag of the selection's original
files, so it lands in a file manager, a mail or a chat as files, the way a file
manager's own drag does. A plain drag stays the in-app HTML5 drag with its JSON
payload: the OS drag can only begin once the backend has linked the files, so
every drag onto a set or a stack waited for that and carried a small icon
instead of the tile, which is the regression the key removes. Not Alt off a
Mac, because Linux window managers take Alt+drag to move the window, and not
Ctrl on a Mac, where Ctrl+click is a right click; selection changes on click,
which a drag never fires, so the key leaves the selection alone. A plain drag
let go outside the window with nothing taking it shows a notice naming the key
(`useGridDragDrop.handleDragEnd`). It stages
through the same `stageShareFiles` as copy-as-files (`utils/copyAsFiles.js`),
so the names are the same: `file_names: "made"` names every file after when
the picture was made, `PixlStash-2026-10-24-14.22.42.png`, with `-2`, `-3` only
where two pictures share a second (owner ruling: sensible and unique, so a drop
into an empty folder never asks to replace anything; an imported picture's
original name is not used). Neither has a cap: the route links rather than
copies, and reads the ids in chunks under SQLite's parameter limit. A hard link
works only within one drive, so the links go **inside the library**, in
`<image_root>/.pixlstash-share/<batch>/` (`share_links_root`): every walk of a
picture tree skips dot-folders, so nothing there is read back as a picture.
Failing that the link goes into the staging root, and only an original on a
drive neither is on is copied (logged). Linking 981 pictures takes about 11 ms
on an NVMe drive whatever their size; the receiving app does the copying, with
its own progress, after the drop. Main cannot know every library's folder (its
config names only the first), so it trusts a library link by its shape,
`.../.pixlstash-share/<32-hex batch>/<name>`, after resolving symlinks
(`requireShareCopyPaths`). A link is the original under a second name: the sweep removing the
batch removes that name only, and the OS drag offers copy and link, never move.
The paths go to `media:startShareDrag` (app-window gated,
`requireShareCopyPaths`), which calls `webContents.startDrag({files})` with the
tile's thumbnail as the icon. The files must exist before the OS drag begins,
so the HTML5 `dragstart` is cancelled, the request is made with a busy cursor,
and the drag starts once it answers, unless the button was let go meanwhile. A
browser or a read-only session, or a remote backend, keeps the HTML5 drag.

`startDrag` replaces the HTML5 drag and its JSON payload, so for a drag-out
the in-app targets (sets, people, projects, stack reorder) read the payload through
`readInternalDragPayload` and judge it with `isPictureDrag` /
`isInternalImageDrag` (`utils/media.js`), which answer for a drag-out from
`utils/shareDrag.js`. During dragover the files are hidden and the drag in
flight is all there is; on drop every file must be one the drag handed out
(matched by batch folder and name), so a stranger's file can never be filed as
the dragged pictures. Electron's Linux and Windows `startDrag` run the OS drag
in a nested loop and return when it ends, which is when the renderer forgets
it. A `startDrag` that returns within 300 ms did not (macOS), so the drag ends
at the first sign it is over: a pointer press or a move with no button held, a
drop on the window, or 30 s. Until then a file dragged in from outside is
refused on dragover, never filed as the dragged pictures: dragover sees only
the in-flight drag, so this is the price of not being told. Over a spot no
target claims, the window refuses the drag-out, so the browser never opens the
file. The copies themselves never import: `extractSupportedImportFilesFromDataTransfer`
returns nothing for a drop made only of them, and the project files panel,
which reads `dataTransfer.files` itself, checks `isOwnShareCopyDrop`.

**Only an export strips.** Copying as files (#2419) and dragging out (#2420)
always hand over the generation data: stripping during a drag costs too much,
so stripping is what an explicit export does (owner ruling 2026-10-31). Whether
an export keeps it is one user-config boolean, `keep_workflow_on_export`, false
by default, held as `useUserPrefsStore().keepWorkflowOnExport` and saved with
`saveKeepWorkflowOnExport(value)`, which changes the local value only once the
PATCH succeeds. The Export panel sends it as `keep_generation_data`; the backend
does not look it up. It is set in Settings › Privacy & sharing (`SharingSection.vue`) or
by the Export panel's *Keep the workflow* switch, which reads and writes it.
A copy receipt whose files kept their data (`metadata` other than `removed`)
carries the notice `badge` (`KEPT_DATA_BADGE` in `utils/copyAsFiles.js`), a
shield in warning ink that `NoticeHost.vue` reads out by its label.

Batches outlive the drop or paste (a receiving app may read the file later) and
are removed after 12 hours, at start-up and before each new batch. The route
answers `409` if the root sits inside a library, a reference folder or an
import folder, the folder export's rule. It is `loopback_owner_only`; remote and
scoped sessions use the ZIP export (`GET /pictures/export`). Backend:
`docs/backend_architecture.md` §5, the *Share copies* paragraph under
`pictures/` package.

**Open with (edit copies).** *Open with ▸* on one picture, in the grid and the
lightbox context menus, opens a copy in an app the server's OS offers for the
file type and brings each save back as a new picture on top of the original's
stack. Two routes, both `loopback_owner_only`, and the Electron shell is not
involved: the backend lists, copies, launches, watches and imports, so no path
crosses the renderer.

```
GET  /open-with?picture_id=42
-> {"apps": [{"id", "name", "default", "editor"}], "other": bool}
POST /open-with  {"picture_id": 42, "app_id": str} | {"picture_id": 42, "other": true}
-> {"session", "app_name"}       400 unknown app · 404 · 409 root in a library · 415 video
```

Not `/pictures/{id}/open-with`: the listing is owner data about the host, so
the GET is also on the READ-token belt (`READ_BLOCKED_GET_PATHS`), which an id
in the path would have kept it off.

The `id` is opaque (a desktop id, a bundle path, a handler name) and the POST
only launches an app the OS lists for that file type, re-read through a
10-minute per-extension cache; nothing a request names is executed. `editor` is
false only when the app says it is a viewer or a browser, and the menu puts
editors first under *Editors* / *Other apps* labels when both kinds are there
(the OS default for an image is usually a viewer, which cannot save an edit
back). `other` says whether the OS has its own chooser. Per OS
(`pixlstash/utils/open_with.py`):

| OS | List | Viewer / browser | Launch | Other app… |
|---|---|---|---|---|
| Linux | `gio mime`, Recommended then Registered, names from each `.desktop` file | `Categories=Viewer` / `WebBrowser` | `gio launch <desktop file> <copy>` | none (the XDG portal needs fd passing) |
| macOS | JXA over `NSWorkspace.URLsForApplicationsToOpenURL` | `CFBundleTypeRole=Viewer` for the type; apps that open `https` | `open -a` | `choose application` |
| Windows | PowerShell `Add-Type` helper over `SHAssocEnumHandlers` | browsers only (`Clients\StartMenuInternet`) | the handler's `IAssocHandler.Invoke` | `OpenAs_RunDLL` |

The copy is byte-identical, in its own session folder under
`<dir of server-config.json>/edit-copies/<session>/` with a `session.json`
(picture, library, the hash last imported per file). That root is separate from
`share-copies/` because those are swept after 12 h, which would delete a file
still open in an editor; a session lives 24 h after the last change to its
folder or any file in it, and the start-up import runs before the start-up
sweep, so an edit saved while the server was down is never swept unread.
A save over the copy, a temp-file rename over it, or an export to a new image
file in the same folder is imported after a 2 s quiet period and a full decode,
once per distinct content, through the same import an image plugin's output
takes (so a reference-folder picture's edit is written beside it as
`<stem>_edit<n><ext>`); an edit of a picture deleted meanwhile is still
imported, unstacked. Each pass pins one vault and checks it is the session's
library; an edit for a library that is not active waits for its next save or a
restart with that library active. The sweep removes only what PixlStash made or
has imported, so that edit, or a project file the editor saved beside the copy or
in a folder below, keeps the whole session folder however old it is. The
grid hears about it as a UI-sourced `PICTURE_IMPORTED` plus `CHANGED_PICTURES`
with no origin client, so every tab inserts it. The row shows only in the
desktop shell or on a loopback page (`utils/serverLocation.js`), never for a
video, a read-only session or a multi-selection. Backend:
`docs/backend_architecture.md` §5, the *Open with* paragraph.

### 2.6 The `/tag_groups` contract (#2469)

The library-wide map from a tag **name** to a group (Character, Copyright, Meta…). All six
routes are `OWNER_ONLY`; `GET /tag_groups` and `GET /tag_groups/tags` are on the
read-blocked belt. Backend: `docs/backend_architecture.md` §6.1.

| Method | Path | Body | Answer |
|---|---|---|---|
| `GET` | `/api/v1/tag_groups` | — | the map (shape below) |
| `GET` | `/api/v1/tag_groups/tags` | query: `group`, `q`, `sort`, `offset`, `limit` | one page of the listing (shape below). `group` is a group id, `none` or `all`; unknown id → 404; malformed `group` → 400; `limit` 1–500 (default 200), `offset` ≥ 0, `sort` `pictures` (default) or `name` → 422 otherwise |
| `POST` | `/api/v1/tag_groups` | `{"name": str}` | the map plus `"group": {id, name, position, tag_count}`; new group last. Name trimmed, 1–64 chars (else 400); case-insensitive duplicate → 409 |
| `PUT` | `/api/v1/tag_groups/order` | `{"ids": [int]}` | the map; `ids` must be exactly the existing group ids (else 400) |
| `POST` | `/api/v1/tag_groups/assign` | `{"tags": [str], "group_id": int \| null}` | the map; `null` makes the tags Ungrouped; unknown `group_id` → 404; pending-retag markers → 400; over 5000 tags → 400 |
| `POST` | `/api/v1/tag_groups/import` | multipart: `file` (`.xlsx` or `.csv`, ≤ 64 MB), `dry_run` (bool), `overwrite_user` (bool) | a dry run: `{"plan": {...}}` only. A real run: `{"plan", "groups", "tags", "ungrouped_count", "all_count"}`. Wrong type or unreadable → 400; missing `english`/`category` column → 400 naming it; DTD in the workbook → 400; over 64 MB → 413; more than 50 new categories → 400 |

**The map** (`GET /tag_groups`, and the answer of every write above):

```json
{
  "groups": [{"id": 3, "name": "Character", "position": 2, "tag_count": 114066}],
  "tags": {"arisel uwu": 3},
  "ungrouped_count": 3728,
  "all_count": 214134
}
```

- `groups`: position order. `tag_count` counts every tag filed in the group, library or not.
- `tags`: **only** tags some picture carries (sentinels excluded), name → group id. A
  filed tag no picture carries is not here; read it from the listing.
- `ungrouped_count`: tags some picture outside the Scrapheap carries, with no filing.
  `all_count`: distinct known tags, filed or in the library.

**The listing** (`GET /tag_groups/tags`):

```json
{"total": 114066, "tags": [{"tag": "arisel uwu", "count": 18, "group_id": 3}]}
```

- `group=<id>`: every tag filed there; `count` is the pictures outside the Scrapheap
  carrying the tag (0 when none). `group=none`: library tags with no filing
  (`group_id` null).
  `group=all`: the union, with `group_id` null for an unfiled tag.
- `q`: case-insensitive substring (max 200 characters). `total` counts every match,
  not the page. `sort=pictures`: count descending, then name; `sort=name`: name ascending.
- Measured on the 221 789-row file (214 134 known tags, 20 000 pictures): a page of 200
  is 175–210 ms; the map 310 ms.

**Import plan.** `plan` is `{rows, filed, from_defaults, from_ungrouped, user_conflicts,
user_conflict_sample (≤10 names), user_overwritten, groups_created (names),
skipped_uncategorised}`. Every row with a category is filed, whether or not
a picture carries its tag. An adult subcategory (Chest, Genitals, Sexual Actions,
Adult Toys) files under **Adult**, a group the import creates when it needs it and
the defaults never hold: the user's file is filed whole, and nothing in the import
drops a row for its words. Only a row with no usable category is skipped. A Character row also files its franchise (the last
parenthetical of its name) under Copyright. Counts are distinct tags except `rows`.
The `*_en` columns are preferred when non-empty.

**Default groups.** Each library is seeded once per defaults version on open (not an
endpoint): the default groups in their order (Anomaly, People, Character, Copyright,
Artist, then the visual groups), their tags filed with `is_default` true. The map
answer carries no provenance flag; a filing made by the user is the same shape as a
default one.

A move that changes something is one undoable operation: `op_type` `tag_groups.move`,
`target_type` `tag_group`, `target_ids` `[]`. An import is the same op type, with
the summary `Import N tags from <file>`. Undo and redo answer with that `target_type`,
which is the signal to re-read `GET /tag_groups` (no picture events are sent for it). A move
that changes nothing records nothing.

**Filter terms** travel inside the existing picture-listing params, not new ones:

- `tag=__group:<id>`: the picture has any tag filed in that group.
- `rejected_tag=__group:<id>`: the picture lacks every tag filed in that group.
- `tag=__group:none` / `rejected_tag=__group:none`: the picture has / lacks any tag filed nowhere.

Any other value, including a malformed `__group:abc`, is a literal tag name as before.

### 2.7 The training-set suggestion contract

`GET /training/character_set_suggestion?character_id=&include_<reason>=&min_likeness=&min_score=&framing_variety=&expression_variety=`
(owner-only) answers `{character_name, set_name, has_clips, targets, stills,
clips}`. Each group carries `candidates`, `passing`, `picks` (up to 50, best
first: `{picture_id, rank, likeness 0-100, buckets: {framing: [...],
expression: [...]}}`), `excluded` and `would_add` per reason, and `available`
(passing pictures per label). The reasons are `other_people`,
`near_duplicates`, `low_quality` and `low_likeness`. The first two have an
`include_<reason>` flag, false by default, so they set their pictures aside
unless the client lets them in. The other two are floors the client sets:
`min_likeness` (0-100, default 30) and `min_score` (1-5, default 3.0; the
rating where one was given, the smart score where not). `framing_variety` and
`expression_variety` are each `unimportant`, `somewhat` or `important` (the
default). `limits` holds the highest `min_likeness` and `min_score` that still
let one of the character's pictures through, for the client to stop its
sliders at. `kept` holds, per floor, how many pictures each step would leave
by itself (`min_likeness` 101 counts, `min_score` 9), which the client shades
the slider tracks with.
`targets` holds a share per label: a set of N wants `max(1, round(share * N))`,
and the client applies the same rule to draw its coverage bars. The client
takes a prefix of `picks` per group and creates the set itself
(`POST /picture_sets` with `parent_character_id`, then
`POST /picture_sets/{id}/members`). Backend: §25.28 of the backend document.

### 2.8 The label ledger read (#2675)

`GET /api/v1/tag_predictions/labels` pages through the tag verdicts recorded across the
library, for a tool that trains or evaluates a tagger. `OWNER_ONLY`, and on the
read-blocked belt. Read-only.

| Query | Meaning |
|---|---|
| `tag` | exact tag name, as stored (no trimming or case folding), 1–200 characters; omitted: every tag |
| `label_source` | `human` (default), `propagated` or `model` |
| `label_state` | `POS` or `NEG`; omitted: both. `UNKNOWN` rows are never returned |
| `labeled_since` | ISO 8601 time; keeps verdicts recorded at or after it. No offset means UTC |
| `offset`, `limit` | `limit` 1–5000, default 1000 |

```json
{"total": 2, "labels": [{"picture_id": 7, "tag": "bad hands", "label_state": "NEG",
  "label_source": "human", "labeled_at": "2026-11-13T09:30:00+00:00",
  "label_model_version": "v43", "label_confidence": 0.81}]}
```

- Ordered by prediction id. `total` counts every match, not the page. A verdict
  withdrawn between two page reads shifts the rows after it by one, so a client that
  needs every row re-reads from the start when `total` changes between pages.
- `label_model_version` and `label_confidence` are what the tagger said when the verdict
  was given; both are null when there was no prediction to judge.
- Pictures on the Scrapheap are left out.
- A value outside the table above is a 422.

### 2.9 Face clusters and the reference cluster

`GET /face-clusters?character_id=&threshold=` (owner-only; `threshold`
0.05-0.95, default 0.45; the client's *Loose / Normal / Strict* send 0.35 /
0.45 / 0.55) answers `{threshold, faces, reference_cluster: [picture_id] | null,
clusters, unclustered}`. A cluster is `{members: [{picture_id, centrality,
score, format, width, height, thumbnail_width, thumbnail_height, orientation}],
size, cohesion, reference_share, is_reference,
similarity_to_reference, from_sheets}`, members most typical first, largest
first; saving a reference never reorders them. `reference` is the saved
reference as such a cluster (null without one), its members ranked by likeness
to `reference_centre`'s face, or to their own centre when that is null. `unclustered` is
`[{picture_id, score, similarity_to_reference, format}]`. With
`centre=<picture_id>` it also answers `centred`: every face of the person as a
member row, `centrality` being the likeness to that picture's face, most alike
first (null without `centre`); a picture that is not one of the person's faces
is a 422. With `seed=<picture_id>` repeated (at most 500) it also answers
`seeded`, a cluster of every face of the person ranked by likeness to the
centre of the seeds' faces, and `seeds_ignored`, the seeds with no face of the
person (none with one is a 422). Its members carry `pinned` (a seed) and, for
unassigned look-alikes merged into the order, `probable` with their `face_id`;
`size` counts the person's own. Every member row has `pinned` / `probable`
false and `face_id` null otherwise. `seeded` is never in `clusters`, so
"Cluster N" keeps the grid filter's numbering.

`PUT /characters/{id}/reference-cluster` with `{picture_ids, centre?}` stores
the reference cluster, and `centre` (one of the ids, else a 422) as the face it
was picked round, and answers `{picture_ids}`; `[]` clears it, and an id
without the person's face is a 422 whose `detail.picture_ids` names them. It
fires `CHANGED_CHARACTERS`. Only the GET above serves the stored ids; other
clients see the effect, through `GET /characters/{id}/reference_pictures` and
the training-set suggestion's likeness. Backend: §25.30 of the backend
document.

A picked cluster is the person's reference: the answer also carries `set_id`,
the set `<name> reference` under the person that now holds exactly those
pictures and is linked as the reference (`[]` unlinks it). `PUT
/characters/{id}/reference-set` with `{set_id}` links any set instead (the
reference then follows it, and the cluster is cleared), `null` for automatic;
404 for no such person or set, 422 for a person's own hidden set,
`CHANGED_CHARACTERS` on success. A cluster pick on a locked cluster set is a
423 that stores nothing. `GET /face-clusters` answers the link as
`reference_set_id`, the cluster's set as `reference_cluster_set_id`, and
`reference_is_cluster` when the reference is a picked cluster (whichever set
holds it);
characters carry them as `reference_set_link_id` and
`reference_cluster_set_id`, and `GET /training/dataset` answers it as the
character's `reference_set_id`, so Edit person's Reference menu, the cluster
view and the Train dialog's "Reference set" all show the same pictures.

### 2.10 Smart picture sets (#2148)

`POST /picture_sets` with `smart_filter` (the query string the grid sends to
`GET /pictures`, as `useGridFetch.buildPictureIdsQueryParams` builds it) and an
optional `smart_summary` (the chips in words, at most 500 characters) creates a
smart set; a filter with nothing that narrows the library is a 400. The server
keeps only the filter keys that say which pictures and never `project_id`: the
set's own `project_ids` scope the rule. Set reads carry `smart: {filter,
summary, removed}` (null for an ordinary set and for a scoped token), and the
set list adds `smart.custom` and `smart.refused` (why the listing refused the
set's filter on its last refresh, so the set stops changing; null otherwise). `PATCH /picture_sets/{id}` with
`{"smart_reset": true}` is *Reset to automatic* (423 while locked). Members are
ordinary members, so every other set route is unchanged; membership changes
made by the refresh arrive as `CHANGED_PICTURES` with `source: "smart_set"`
(an `external` envelope). A refresh that a request ran (create, `PATCH` of the
set, `DELETE /projects/{id}`) carries that request's `origin_client_id`, so the
acting tab takes it for its own echo and shows no "View changed externally"
pill. That tab reads the grid again itself after the actions whose new members
it cannot know: Reset to automatic, unlocking a smart set, changing its
projects, deleting any project (the set list may already have been read
again without it), and saving a smart set (new or existing) in the editor.
The grid holds a read asked for inside its 1200 ms refresh window until the
window ends, so two quick actions both get one, and a realtime reload skipped
because the grid was scrolled does not cancel a read held with it. A
background refresh has no `origin_client_id`, so every tab treats it
as an external change.
Backend: the *Smart sets* paragraph in §5 of the backend document.

### 2.11 The character sheets contract

`POST /characters/{id}/sheets/rank` with `{picture_ids, reference_picture_ids?}`
answers `{sheets, references}`; each sheet carries its `cells` (the six photos
it would cut to, `[left, top, right, bottom]` fractions) and `cuts_cleanly`
from the moment the sheet has a readable file, before its `faces_read` turns
true. `POST /characters/{id}/sheets/use` with `{picture_ids, boxes?}` answers
`{picture_ids}`, the six panels of each sheet, passport photos first. `boxes`
is an object keyed by sheet picture id (JSON keys are strings), each value six
`[left, top, right, bottom]` fractions of that sheet in panel order: the
photos are cropped at exactly those boxes. A sheet with no entry is cut
automatically, and `boxes` may be left out altogether. A 422 whose `detail`
names the reason refuses the whole request, filing nothing, when a sheet's
boxes are not six, not inside the sheet, inverted, under 32 px a side on the
sheet, or keyed by a picture not among `picture_ids`. Both routes are
owner-only. Backend: §25.29 of the backend document.

### 2.12 Playable video copies and the waveform (#2807)

A video the browser refuses (`<video>` error `MEDIA_ERR_SRC_NOT_SUPPORTED`
while showing the original, or a 0 x 0 picture on a clip the library knows
the size of: sound it can decode, picture it cannot) can be played from an H.264/AAC MP4 copy made by
an ffmpeg found at run time (backend §3). Every copy route except the `.mp4` answers one status
object:

```json
{"state": "none" | "offered" | "preparing" | "ready" | "failed" | "unavailable",
 "format": "ProRes" | "MKV" | ... | null,
 "estimate_seconds": 3.2 | null, "remaining_seconds": 1.4 | null,
 "duration_seconds": 252.0 | null, "detail": "..." | null}
```

| Route | Does |
|---|---|
| `GET /pictures/video-copies/{id}/status` | The status. Never starts anything. |
| `POST /pictures/video-copies/{id}` `{"confirm": bool}` | `confirm: false` starts a copy estimated at 10 s or less (`preparing`) and only offers a longer one (`offered`, nothing started); `confirm: true` starts it regardless. A copy already made or being made is answered, not restarted. |
| `GET /pictures/video-copies/{id}.mp4` | The copy (`FileResponse`, so Range and seeking work); 404 when there is none; 403 for a token that must show the watermark. |
| `GET /library/video-copies` | Owner only: `{"count", "bytes"}` of the open library's copies. |
| `DELETE /library/video-copies` | Owner only: removes every finished copy, `{"deleted", "bytes"}`. |

`none` carries `estimate_seconds` when OpenCV can read the frame count;
`preparing` carries `estimate_seconds` and `remaining_seconds` (the estimate
minus the time ffmpeg has run). `failed` is answered once and then forgotten,
so the next POST retries; `detail` says why in user words. `unavailable` means
no ffmpeg on this install, an ffmpeg with no H.264 encoder, a picture that is
not a video, an original that is missing, or a token that must show the
watermark (`detail` says which, except for a picture that is not a video).
`format` names the original's codec when it is one browsers rarely play
(ProRes, HEVC, MPEG-4, ...), else its container
(MOV, MKV, AVI), else null. The picture routes are picture-scoped; **a READ
share token is refused the POST** by the read-only middleware (POST is not in
`READ_SAFE_POST_PATHS`), so a share viewer can watch an existing copy through
the status and `.mp4` routes but cannot start one: the frontend treats a 403
from the POST like `unavailable`, or reads the status instead. **A token whose
grant carries `watermark` is refused both video routes**: no watermark is drawn
on video, so `GET /pictures/{id}.{ext}` of a video and the copy's `.mp4` both
answer 403, and the status answers `unavailable` with the reason.

`GET /pictures/waveforms/{id}.json` answers `{"duration", "peaks"}`: 512 peaks
in [0, 1] of the first audio track, `duration` being the audio's length in
seconds, or both null for a clip with no sound (cached too). 404 for a still,
503 with no ffmpeg; it reads the original, so a refused clip still has one.
The frontend draws no lane for any non-200 or null peaks, and spans the peaks
over `audio duration / video duration` of the lane, clamped to 1. Backend:
§13 Caches of the backend document.

---


### 2.13 The skin-detail contract

A person's skin detail is saved as **layers** (what is drawn) and **sets** (a
name, a colour and an ordered list of layers, each with a strength). A layer
can be in several sets; a layer in none is "Not in a set". Drawing is order-free,
so a set's order is display order only. The storage and the drawing are in
backend §8.3.

**Objects**

```
Layer = { id, character_id, name, kind: "moles"|"freckles"|"blemishes",
          set_ids: [set id...],                 // [] = Not in a set
          amount, nose, size, uneven, colour, edges, paler,   // freckles only
          sizes_mm, darkness, colours,          // freckles only: [low, high] ends
          colour_swatches: ["#rrggbb" x 251],   // freckles only: the colour dial's mark per 0.01 step, 0 to 2.5
          moles: [{id, u, v, d_mm, part}],      // moles only
          blemishes: [{id, kind, u, v, d_mm, seed, part}], seed,   // blemishes only
          light_angle,                          // blemishes only: degrees; null on a layer saved before it
          created_at, updated_at }
Set   = { id, character_id, name, colour: int,  // index into the set palette
          layers: [{layer_id, strength}],       // display order
          created_at, updated_at }
Limits = { strength: {freckles: [min,max,default], moles: [...], blemishes: [...]},
           freckles: {amount: [...], nose: [...], size: [...], uneven: [...], colour: [...], edges: [...], paler: [...],
                      sizes_mm: [min, max, [low, high]], darkness: [...], colours: [...]},
           freckle_presets: {subtle: {...}, medium: {...}, full: {...}},   // slider values; subtle = defaults
           blemishes: {light_angle: [...]},
           moles_d_mm: [min, max, default], max_moles, max_blemishes,
           blemish_count: [min, max, default] }
```

`part` is a plain name for where a mark sits. Strength and dial ranges are the
core's (`STRENGTH_LIMITS`, `FRECKLE_LIMITS`, `BLEMISH_LIMITS`), and they are returned, not
repeated by the client. A mole's `d_mm` is a diameter in mm of skin.

**Routes** (all under `/api/v1`; reads are character-scoped, writes owner only,
the preview and the face map picture-scoped; see `authz-coverage-matrix.md`)

| Method | Path | Answer |
|---|---|---|
| GET | `/characters/{character_id}/skin-detail` | `{limits, layers, sets}` |
| POST | `/characters/{character_id}/skin-detail/sets` | 201 Set. Body `{name, colour?, copy_of?: set id}` |
| PATCH | `/characters/{character_id}/skin-detail/sets/{set_id}` | Set. Body `{name?, colour?, layers?: [{layer_id, strength}]}`; `layers` replaces the list |
| DELETE | `/characters/{character_id}/skin-detail/sets/{set_id}?delete_layers=true\|false` | `{deleted_set, deleted_layers: [ids]}`; `true` also deletes layers used by no other set |
| POST | `/characters/{character_id}/skin-detail/layers` | 201 Layer. Freckles and blemishes take an optional `seed`; a freckle map is made on the server from stored numbers in about a second, with no picture. Optional `set_id` adds the layer to that set at the kind's default strength |
| PATCH | `/characters/{character_id}/skin-detail/layers/{layer_id}` | Layer. Body `{name?, amount?, nose?, size?, uneven?, colour?, edges?, paler?, sizes_mm?, darkness?, colours?, moles?, count?, reshuffle?, light_angle?}` (the three ends are `[low, high]`). A blemish layer saved before the light rule takes it when `light_angle` is set |
| POST | `/characters/{character_id}/skin-detail/layers/{layer_id}/copy` | 201 Layer. Body `{name?, replace_in_set?: set id}` |
| DELETE | `/characters/{character_id}/skin-detail/layers/{layer_id}` | 204; the layer's map file goes too |
| POST | `/pictures/{picture_id}/skin-detail/preview` | `image/jpeg`, saved nothing. Body `{people: {"<character_id>": {set_id, strengths?, layers?, hidden?}}}`. `hidden` lists layer ids of that set left out of the drawing (the eye in a layer row); the plugin's `people` parameter takes it too. `layers` maps a layer id in that set to its unsaved settings, drawn as if saved: `{amount?, nose?, size?, uneven?, colour?, edges?, paler?, sizes_mm?, darkness?, colours?}` (freckles), `{moles: [{u, v, d_mm}]}` (moles) or `{count?, light_angle?}` (blemishes); a setting the kind lacks or one past its limits is a 422. Headers `X-Skin-Detail-Drawn`, `X-Skin-Detail-Skipped` |
| GET | `/pictures/{picture_id}/skin-detail/original` | `{original_id, format, people}`: the picture a skin-detail result was drawn on and the `people` it was drawn with (null for a result made before they were kept); all null for any other picture, `original_id` null to a token that cannot see the original, and `people` null to any resource-scoped token |
| GET | `/pictures/{picture_id}/skin-detail/versions` | `{original_id, stack_id, versions: [{picture_id}]}`: the pictures in its stack made from the same original, the original first, then the results in the order they were made. Empty for a picture outside a stack and for a resource-scoped token |
| GET | `/pictures/{picture_id}/skin-detail/paint` | `{paint: [{character_id, layer_id, selection, hidden}]}`: each person's body freckles on the picture. `selection` is the Mark where document (`{version, steps, refine}`); `layer_id` is null once that layer is deleted. A resource-scoped token gets `[]` |
| PUT | `/pictures/{picture_id}/skin-detail/paint/{character_id}` | The entry. Body `{layer_id, selection, hidden?}`; the layer must be that person's freckle layer (404 another person's, 422 another kind). Owner only |
| DELETE | `/pictures/{picture_id}/skin-detail/paint/{character_id}` | 204, or 404 when the person has none there. Owner only |
| POST | `/pictures/{picture_id}/skin-detail/face-map` | `{face_id, bbox, to_picture: [{x, y, d_px}], to_map: [{u, v, d_mm, part}]}`. Body `{character_id, face_id?, to_picture?: [{u, v, d_mm}], to_map?: [{x, y, d_px}]}` (picture pixels) |

A layer or set id is always looked up under the person in the path. Another
person's layer or set is a 404 in a path and a 422 in a body.

**Mutations** of any of these broadcast `characters_changed`, so other tabs
re-read the person's skin detail.

**Errors** are `{detail: "a plain sentence"}`.

**A layer already on the picture is not drawn again** unless that person's
entry has `reapply: true`, in the preview and in the plugin's `people`. The
preview's `X-Skin-Detail-Applied` header lists the named people's layer ids
already on the picture (comma-separated, empty for none).

**A run draws on the original.** `POST /pictures/plugins/skin_detail` swaps a
skin-detail result for the picture it was drawn on before it runs. The earlier
results stay: nothing goes to the Scrapheap by itself. The preview and
the face map draw the picture in their path, so the client asks
`…/skin-detail/original` first and sends them the original.

**The preview's people map** uses the same keys as the plugin's `people`
parameter, so a preview and a saved "Apply" draw the same pixels. A person with
no face on the picture is ignored.

**Body freckles** are a person's entry's `paint: {layer_id, selection, hidden?}`
in the preview and the plugin's `people`: the selection is filled on
the picture's skin of the face's colour, in that freckle layer's look, unless
`hidden` (kept in the spec, so a result keeps its area while it is hidden). The
client saves the area with the original (`…/skin-detail/paint`). A preview
names at most 32 people; the plugin's `people` text is at most 1,000,000
characters.

**A result's file never changes.** The plugin run keeps its `people` with each
result. On a result the Edit tab reads them from `…/original` and draws each
change as a preview of the original; Apply makes a new picture.

**Comparing versions.** When the two pictures of a Lightbox comparison are both
in `…/skin-detail/versions`, it lists them all in two trays (frontend §8, *Skin
detail*). The trays' button sends the ones going in one `DELETE /pictures`, so one
Undo brings them all back.

**Detail face, then the skin detail.** A workflow run's `skin_detail` (the
people spec as JSON text) makes the server draw it on each output of the
source's size, as a skin-detail result over it. The client runs Detail face on
a result's original, so the face is detailed without its freckles.

### 2.14 What an undo or redo skipped

`POST /operations/undo`, `POST /operations/{id}/undo`,
`POST /operations/batches/{batch_id}/undo` and `POST /operations/redo` return
`skipped` and `nothing_applied` next to the operations and picture ids. An
operation whose set, project or person was deleted since is still offered. The
restore applies what still has a target and lists the rest:

```jsonc
{ "skipped": [ { "kind": "set", "count": 1, "target_ids": [12] } ],
  "nothing_applied": true }
```

- `kind` is `picture` (deleted for good), `face` (no longer exists), or `set`,
  `project`, `person` or `pending` (a picture waiting for a person), whose
  target was deleted. `count` is the pictures or faces skipped, and
  `target_ids` the deleted targets they named (empty for the first two).
- The server sends counts, not sentences. `skippedNote` in the operation store
  adds the counts of every response of one gesture per kind and joins the
  target ids, then words the note. So an `undoTo` over two steps that each
  skipped one picture says two.
- `nothing_applied` is true only when something was skipped and the restore
  changed no picture. The server works it out from what it wrote, without
  reading the pictures again.

### 2.15 The plugin catalogue contract (#3297)

Settings › Plugins lists the published plugins and installs one by name. The
backend half is in backend §8.4.

| Method | Path | Policy | Answer |
|---|---|---|---|
| GET | `/plugins/catalogue` | owner only | `{plugins: [{kind: "captioning"\|"image", name, display_name, summary, author, license, installed, problem}], can_install}`. 502 when the plugins repository cannot be downloaded |
| POST | `/plugins/install` | local owner only | The install status, at once. Body `{name, skip_packages?, accept?: [key...]}`; any other field is a 422, so there is no URL, ref or path. 409 while another install runs |
| GET | `/plugins/install` | local owner only | The install status |

The install status is `{status: "idle"|"running"|"needs_confirmation"|"done"|"failed",
name, display_name, kind, step, message, changes: [{name, version, installed,
moves, url, key}], options, warnings, packages_skipped,
restart_required, pending_restart: [display name...]}`.

- **The client polls.** There is no WebSocket event; the pane reads
  `GET /plugins/install` about once a second while `status` is `running`.
- **Confirmation.** A plugin that needs any package stops at
  `needs_confirmation`, with nothing written. The client shows the `changes`
  and sends the same `name` again with every `key` in `accept` (or
  `skip_packages: true`). A resolution that changed in between stops again.
- **`failed`** means the plugin was not installed, so the same request can be
  sent again.
- **`can_install`** is the install route's own locality test. When it is false
  the pane shows why instead of the buttons; the install routes would answer
  403.
- **`pending_restart`** lasts until the process restarts. An image filter is
  never in it unless pip replaced a package or a loaded module; it loads on
  the next `GET /pictures/plugins`.

---

### 2.15 The training computer and Vast.ai contract (#4581)

`/training/computers` (`routes/training_computers.py`; backend §25.32,
frontend `api/trainingComputers.js`, `useTrainingComputerStore`). Every write
answers the whole listing, which the store keeps.

| Route | Policy | Body → answer |
|---|---|---|
| `GET /training/computers` | owner | → `{default: "this"\|"vastai", this: {gpu_name, vram_mb}, vast: {connected, balance_usd, balance_error, countries, preference, limit_usd, idle_timeout_minutes, referral_url, keys_url}, huggingface: {connected, new_token_url}}`. Never the key or the token. |
| `PUT /training/computers/default` | owner | `{computer}` → listing |
| `POST /training/computers/vastai/key` | local owner | `{api_key}` → listing. 400 when Vast refuses the key (not 401, which signs PixlStash out), 502 when it does not answer; neither stores it. |
| `DELETE /training/computers/vastai/key` | local owner | → listing, `default` back to `this` |
| `PATCH /training/computers/vastai/settings` | local owner | any of `{countries: [CC]\|null, preference, limit_usd, limit_kind: "cost"\|"time", max_run_hours: 1\|2\|4\|8\|12\|24, send_hf_token, idle_timeout_minutes: 30\|120\|240\|480\|null}` → listing; 400 on a bad value, 422 on another timeout |
| `POST /training/computers/vastai/quote` | owner | `{preset, subject, effort, picture_count, pins}` → `{recommendation, reason, preference, limit_usd, limit_kind, max_run_hours, countries, offers_found, cheapest_usd}`. 409 with no key or no places chosen. A recipe with a gated HuggingFace model answers a `reason` and asks Vast nothing. |
| `POST /training/huggingface/token` | local owner | `{token}` → listing. 400 when it is not a token or HuggingFace refuses it, 502 when HuggingFace does not answer. |
| `POST /training/huggingface/licences` | owner | `{preset}` → `{models: [{repo, access, url}]}`: each gated model the recipe downloads, `access` one of `open`, `accepted`, `needs_licence`, `no_token`, `unknown`, `url` the page its licence is accepted on. |
| `DELETE /training/huggingface/token` | local owner | → listing |
| `GET /training/output-folder` | local owner | → `{path, chosen, is_default, default_path, problem}`: where every trained LoRA lands; `problem` is why this computer cannot use it, else null. On `READ_BLOCKED_GET_PATHS`. |
| `PUT /training/output-folder` | local owner | `{path}` (an existing absolute folder, or null for PixlStash's own) → as GET. 400 for a folder this computer cannot use. The other training folders stay on the shelf as ordinary ones. |

`recommendation` is `{offer_id, gpu_name, country, place, vram_mb, seconds,
cost_usd, storage_usd_per_day, retrieval_days, reliability, dph_total, basis,
profile_label, parts: {start, download, train, collect}}`, or null with a
`reason` the dialog shows beside Retry. `basis` is `measured` or `rough`.

**Start on Vast.ai** is the ordinary `POST /training/jobs`. With Vast.ai the
default, the server quotes again with the run's own pictures and prompts and
rents the pick: 409 with the quote's `reason` when nothing fits, or when
Vast.ai is not connected or has no places. The run then follows the usual
training events and job routes; its `trainer` is `ai-toolkit-vastai`.
While it brings files back from the machine in a catch-up (after this
computer slept, and its checkpoints at the end), `GET
/training/jobs/{id}/live` answers `fetching: {done, total}`, null otherwise
and for every other trainer; the run page shows it as a toast keyed to the
run and drops it when `fetching` goes null.

## 3. API Client ([apiClient.js](../frontend/src/utils/apiClient.js))

Single shared **axios** instance with:

| Setting | Value | Rationale |
|---------|-------|-----------|
| `baseURL` | derived from `window.location` (or `VITE_BACKEND_URL`) | Same-origin assumption |
| `withCredentials: true` | always on | Required so the browser sends the JWT cookie |
| `timeout` | 60 000 ms | Many endpoints are slow (import, plugin runs) |
| Default `Content-Type` | `application/json` | Overridden for `multipart/form-data` uploads |

### Request interceptor

1. Skip absolute URLs to other origins (avoids leaking the share token to third-party hosts such as a local ComfyUI).
2. If a share token is active, inject `?token=<token>` as a query param.
3. On **mutating** requests (`POST`/`PUT`/`PATCH`/`DELETE`) inject the per-tab **`X-Client-Id`** header (the same-origin guard above applies, so it is never leaked off-origin). See §8.1.
4. Prepend `/api/v1` to any relative URL that doesn't already start with it.

### Response interceptor

On `401 Unauthorized`, the client calls `logout()` automatically — **except**:
- The probe endpoint `/users/me/auth` (used to test credentials without side-effects).
- Requests made under a share token (a 401 just means that endpoint is outside the token's scope).

All frontend code **must** route HTTP traffic through this client; bypassing it skips auth, share-token injection, and 401 handling. The only legitimate bypass is direct `<img src>`. Such a URL **must** be built from `API_BASE_URL`, since the `/api/v1` prefix is added by the request interceptor that only Axios requests reach; without it the request lands on the SPA fallback, which answers 200 with HTML rather than an error. It also passes through `appendShareToken()` wherever the resource is reachable under a share token — which is most of them, but not the shelf's own (a model icon is `OWNER_ONLY`, a training-run sample `LOCAL_OWNER_ONLY`), where a share token could never resolve anyway.

---

## 4. Authentication & Session

### Authentication modes

1. **Cookie session** (browser SPA): `POST /api/v1/login` with `{username, password}` returns a JWT in an **HttpOnly cookie**. The browser sends it automatically thanks to `withCredentials: true`.
2. **Bearer token** (programmatic clients): a `UserToken` (long-lived API token) passed as `Authorization: Bearer <token>`.
3. **Share token** (public read-only): a scoped `UserToken` passed as `?token=<token>` query param. See §5.

### Session bootstrap

On app mount, the SPA calls:

- `GET /api/v1/login` — determines whether registration is needed.
- `GET /api/v1/check-session` — validates the current cookie; on `401`, the SPA renders the login screen. Its answer is `{status, epoch}`: `epoch` is the updates socket's (§7), read before the tab's first reads (and again right after a login), so the first socket can tell a library switch that landed before it opened.
- `GET /api/v1/users/me/config` (or equivalent) — fetches the user's settings (`sessionContext` ref).
  `ai_toolkit_repo_path` / `ai_toolkit_python` are host paths: they are `null`
  unless the request passes the §16.3 local rule, and `ai_toolkit_configured`
  says whether an install is saved. The Train dialog's setup state reads the
  flag, never the paths (#2295).

### Logout

`POST /api/v1/logout` clears the session cookie; the SPA wipes `isAuthenticated` and `sessionContext`.

### Reactive state

`apiClient.js` exports reactive refs that the rest of the SPA reads:

| Export | Type | Meaning |
|--------|------|---------|
| `isAuthenticated` | `Ref<boolean>` | True after successful login or `check-session` |
| `sessionContext` | `Ref<object \| null>` | Current user/scope/limits |
| `isReadOnly` | `ComputedRef<boolean>` | True when `sessionContext.scope === 'READ'` |

Components must respect `isReadOnly` for any mutating UI (hide edit/delete affordances when true).

---

## 5. Share Tokens (Public Read-Only Access)

- Activated via `activateShareToken(token)` when the SPA detects a `?token=` query param at boot.
- Stored in module-scope (not persisted) — refreshing without the query param exits share mode.
- Injected automatically into:
  - Every same-origin axios request (request interceptor).
  - Every `<img src>` / `<video src>` URL built through `appendShareToken(url)`.
- A share token is a `UserToken` with `scope=READ` and an optional `resource_type`/`resource_id` (picture set, character, project). The backend enforces scope per request; the SPA hides all write affordances when `isReadOnly` is true.
- Backend never logs the token; frontend never sends it cross-origin.
- A READ token's `strip_metadata` (#3143) decides whether pictures leave without EXIF, XMP and generation text. It is applied as the last step on every path that sends a picture to that token: `GET /pictures/{id}.{ext}` (as stored, or after the turn/watermark cache read), `/share/{token}.{ext}`, and the picture and project ZIP exports. The same token is also not given the generation data as JSON: `GET /pictures/{id}/metadata` leaves out the embedded metadata, every picture row has `comfyui_positive_prompt`, `comfyui_models` and `comfyui_loras` blanked (`redact_generation_fields`), and `GET /pictures/{id}/{field}` for those columns and `GET /comfyui/pictures/{id}/workflow` and `/recipe` answer 403. A search by that token does not match the words of a prompt (§22). The orientation is kept. A format the stripper does not handle (a video, a GIF) goes as stored, and the share dialog greys the box for it. `POST /users/me/token` defaults it to `true` for a READ token tied to a resource (a share link) and `false` for any other, such as the read-only AI agent key; tokens from before the column keep `false` (full metadata), and the token list marks them *Sends full metadata*. `PATCH /users/me/token/{id}` changes it. Off sends the file as stored, and a re-encoded PNG keeps a real `eXIf` chunk.

---

## 6. CORS Policy

Configured in [server.py](../pixlstash/server.py) (`CORSMiddleware`):

- `allow_origin_regex` always permits **`localhost`**, **`127.0.0.1`**, and the host's detected **LAN IP**, on any port and over `http` or `https`. This lets the Vite dev server (default `:5173`) and other dev clients talk to the backend without manual configuration.
- Additional explicit origins can be added through the server config `cors_origins` list.
- `allow_credentials=True` — required because the SPA uses cookie auth.
- `allow_methods=["*"]`, `allow_headers=["*"]`.

**Rule**: any new dev environment must satisfy the regex above or be added to `cors_origins`, otherwise cookies will be dropped.

---

## 7. WebSocket Channels

Two endpoints, both under the API prefix:

| Endpoint | Used by | Purpose |
|----------|---------|---------|
| `GET /api/v1/ws/updates` | [App.vue](../frontend/src/App.vue) | Vault-wide events (pictures, tags, characters, plugin progress) |

### Lifecycle (`/ws/updates`)

1. Frontend opens the socket after auth succeeds.
2. The server's first frame is `{"type": "connected", "epoch": "<16 hex>"}`. The epoch is new at each server start, library switch and full restore, so a tab whose reconnected socket brings a different epoch has missed one of them and reloads. The first socket compares its epoch with the one `GET /check-session` gave before the tab's first reads, and reloads on a difference too (a share session has no such check and only records it). A full restore replaces it once its drain has closed every socket, not when it starts, so a tab that reconnects in between reloads once, when the drain closes it. With the same epoch it re-reads what the stream feeds, since the events sent while it was down are not replayed.
3. On `open`, the SPA sends a `set_filters` message with the current view filters (selected character, set(s), search query). The backend stores them with the connection but does not use them to choose what to push (see **Backend filtering** below).
4. The server pushes JSON events as state changes occur.
5. On `close`, the SPA auto-reconnects after 2 s (`updatesReconnectTimer`).

### Filter message format

```json
{
  "type": "set_filters",
  "client_id": "<opaque per-tab uuid>",
  "selected_character": "<id|null>",
  "selected_set": "<id|null>",
  "selected_sets": ["<id>", ...],
  "search_query": "..."
}
```

When filters change in the UI, the SPA re-sends a `set_filters` message.

`client_id` carries the tab's `X-Client-Id` over the socket because browsers cannot set custom headers on a WebSocket handshake. The server stores it on the per-client record (capped at 200 chars, ignored if longer). It is **forward-looking only** — for v1 the frontend matches the echoed `origin_client_id` against its own id locally, so the server does not yet need it to route events. See §8.1.

---

## 8. Real-Time Event Contract

The backend's [EventType](../pixlstash/event_types.py) enum names are **not** sent verbatim. Wire payloads use **snake_case** `type` strings. Both sides must agree on these strings — they are the integration contract.

### Uniform event envelope

`_broadcast_ws_event` ([server.py](../pixlstash/server.py)) stamps **every** picture/mutation event with the same origin-aware envelope so the SPA can decide *who* caused a change and *what* changed, and drive the grid by intent instead of doing a full reload on every event:

| Field | Type | Description |
|---|---|---|
| `type` | string | Wire type. Picture/mutation events: `picture_imported` \| `pictures_changed` \| `tags_changed` \| `descriptions_changed` \| `characters_changed` \| `plugin_progress`. Snapshot/restore events (carry snapshot/restore info rather than `picture_ids`): `snapshot_created` \| `snapshot_deleted` \| `restore_started` \| `restore_completed` \| `restore_failed`. Machine/vault events (carry neither): `vram_oom` \| `external_moves_pending`. Library-object events (carry their own ids rather than `picture_ids`): `workflows_changed` \| `models_arrived`. |
| `event` | string | Backend `EventType.name`; diagnostic only, not part of the behavioural contract. |
| `source` | `"ui"` \| `"external"` | Coarse origin class. `"ui"` = an attributable owner action through the SPA; `"external"` = work that originated outside the UI (watch/reference folders, external API writes, background ML finishers, externally-run ComfyUI). Defaults to `"external"`. |
| `origin_client_id` | `string` \| `null` | The `X-Client-Id` of the originating tab, or `null` for background/external work. **The primary signal** — a tab recognises the echo of its own change by matching this against its own id. |
| `picture_ids` | `number[]` | Affected picture ids. |
| `fields` | `string[]` (optional) | Columns that changed (e.g. `["smart_score"]`); drives the silent-vs-sort-changed decision. Omitted for edits that may affect any view (user edits, imports). Five values are **not** columns and name a routing class instead: `detections` and `faces` (card content; a face redetect's event also carries `new_faces`, the count of faces it added), `pixels` (the picture's own bytes were rewritten — see §8.3), `stack_count` (the stack's live member count, derived by the listing endpoint and re-read by its own targeted call) and `set_ids` (the sets the picture is in, a listing value re-read the same way). See §8.2. |
| `change_kind` | `"added"` \| `"updated"` \| `"removed"` \| `"restored"` (optional) | Set at the emit site where cheap (`removed` on deletes is free; `added` is implicit for `picture_imported`). **Omitted entirely when unset** — the SPA infers `added` for `picture_imported` and falls back to `updated` otherwise. `"restored"` is a scrapheap comeback (undo of a move, `POST /pictures/scrapheap/restore`, or the folder scan finding a vanished picture's file back, backend §18.7): the card returns, but the picture is **not** new to the vault, so the sidebar must not raise its NEW marker for it. The value set is a closed allowlist on **both** ends — `WsBroadcasterMixin.CHANGE_KINDS` and `resolveChangeKind` — and each silently degrades an unknown kind (the backend drops the field, the SPA falls back to `updated`), so the two move together or not at all. |

Per-type payload specifics (all carry the envelope fields above):

| Wire `type` | Trigger | Type-specific fields | Frontend behaviour |
|-------------|---------|---------------|--------------------|
| `pictures_changed` | Picture metadata/score/quality updated | optional `fields: string[]` | Routed through the decision rule (§8.2). When `fields` is present and **none** of the named fields affect the SPA's current sort/filters (e.g. `["smart_score"]` under a date sort), a same-view change is applied silently or ignored. Omit `fields` for changes that may affect any view (user edits) so the SPA always reconciles. |
| `picture_imported` | New picture entered the vault (ComfyUI, watch folder, API) | — | Slick in-place insert for the initiating tab, targeted insert for a foreign owner tab, or the **"New pictures"** pill for external imports (§8.2). |
| `characters_changed` | Character created/updated/deleted or face reassigned | — | Refresh sidebar (character list), and the Studio's overview while the Studio is shown |
| `tags_changed` | Tags or tag predictions changed | `picture_ids: number[]` | Bump `wsTagUpdate` so affected grid cards re-render |
| `descriptions_changed` | A picture's description changed. Every server path that writes one sends it with the changed ids: a caption run, a description saved or read in from its file through `PATCH /pictures/{id}`, a reset to "Generating description" (one picture or many), a reference folder's metadata import and its scan reading in a changed description file, and the undo or redo of an edit | `picture_ids: number[]` | Refresh affected descriptions. The grid's rail and an open lightbox hold their picture's description apart from the card and re-read it on this event (the rail also on `tags_changed`). Grid cards show no description: above 50 ids the grid re-reads no card |
| `plugin_progress` | Image plugin run progress; with `plugin: "ComfyUI"`, how a run ended (`status` `completed` or `failed`, `run_id` `comfyui-<prompt_id>`, `workflow_id` the workflow that ran; a `failed` one carries the sentence to show in `message`, naming the node that failed and why, and `stopped: true` when the run was interrupted or taken off ComfyUI's queue; a `completed` one carries `notice`, null or the sentence saying it made a picture the library already had, counted only for pictures imported before the run began so a watched output folder's import of the run's own file is not one) | `plugin`, `progress`, `total`, `picture_id` | Update `wsPluginProgress` for the plugin progress UI (not for `plugin: "ai-toolkit"`, a training run, whose progress is its lease's row in the Tasks tab); for a ComfyUI run `App.vue` asks `useTasksStore` for a poll at once, so the run's row goes with its ending (the row itself is `GET /workers/progress`'s `runs`), raises a failure as a notice (and a `completed` run's `notice` as an info one), and records it on its workflow (`useRunDialogStore.failures`), which the workflow's card and the Workflow tab show until it is dismissed or run again |
| `vram_oom` | A GPU task ran out of VRAM: emitted before each retry, then once more to close the sequence | `attempt` (the attempt this frame is about, 1-based), `max_attempts`, `gave_up`, `recovered`, `task_type` (diagnostic only), `other_processes` (`[{name, used_mb}]`, who else is on the card where NVML can say; the broadcaster dropped it until the VRAM arbiter landed) | One keyed notice (`vram-oom`), updated in place by the later frames. Exactly one closing frame: `recovered` (that attempt succeeded) or `gave_up` (the sequence ended without the work). **`gave_up` with `attempt < max_attempts` is an early stop** — the task died of something else, or the app is shutting down — and the SPA promises no later retry for it; only an exhausted sequence says the work will be tried again. The retry frames carry an explicit timeout longer than the backend's pause, or the card would expire between frames and stop coalescing. |
| `resource_lease` | A VRAM lease changed state, PixlStash's own GPU work was paused to make room, or a lease carries a new warning (§11.3) | `lease_id`, `tenant` (`pixlstash` \| `comfyui` \| `aitoolkit`), `label`, `kind`, `state`, `change` (`waiting` \| `granted` \| `released` \| `preempted` \| `warning`), `worker_type`, `run_id`, `workflow_id`, `code`, `text` | Re-poll `GET /workers/progress` (its `resources` block is the state). `change: "warning"` with `code: "vram_oom_exclusive"` raises a warning notice with Undo (`PATCH /workflows/{workflow_id}` `{exclusive: false}`); with `code: "aitoolkit_memory_not_released"` (a trainer exited and its processes kept GPU memory, #2120) a warning notice with the event's `text`; `preempted` stays quiet. Machine-level: never filtered by the grid view, and it does not wake the work planner |
| `external_moves_pending` | A reference-folder scan queued one or more moves the owner made outside PixlStash for reconciliation (v1.11 Phase 5) | — (no count; the queue is reclassified live, so a number on the wire could already be stale) | Debounced (3s) re-fetch of `GET /moves/pending`, so a burst of scans settling around the same time re-fetches once |
| `workflows_changed` | A workflow changed (v1.12 B4, workflow ids since #1623): a workflow file imported or dropped in the watched inbox, a workflow named/annotated/hidden, its default-recipe parameters, pins or picture inputs written, a model fixed, or a saved recipe written; and (#1696) the background base-model family pass (`reidentify_families`, run by `WorkflowCardBackfillFinder`) moving variants, which retires `auto:` ids at runtime; and the ComfyUI extraction filing new pictures onto workflows (`MissingComfyUIExtractionFinder`, reason `pictures`) | `keys: string[]` - **workflow ids** (`auto:<64 hex>` or `manual:<uuid hex>`) since #1623, never card keys; the field keeps its name. May be empty; for `regrouped`, every old and new id involved. `reason: "imported" \| "changed" \| "stacks" \| "recipes" \| "regrouped" \| "pictures"` (`stacks` has no producer since the stack routes went; `regrouped` is the family pass and `pictures` the extraction, both `source: "external"`, `origin_client_id: null`). `renamed: {[retired id]: string}` - each retired id and the id that took most of its variants, so a tab holding one (a selection, an open inspector) can follow it; string keys and values only, **always present**, `{}` for every other reason and for a pass whose old ids all live on | Every tab but the writer (the `origin_client_id` echo is skipped) hands it to `useWorkflowsStore.onWorkflowsChanged`, debounced (1s) so an inbox burst re-reads once: the selection follows `renamed`, `reason: "recipes"` bumps the Recipes tab, and `GET /workflows` is re-read only if the grid has been read. That re-read keeps every card that reads exactly as before as its old object, so only the changed cards redraw. **Deliberately carries no workflow**: its counts, cover strip and rank are computed per request across the whole vault, so anything on the wire would be re-read anyway. `reason` is a hint about what moved, not a contract — the value set is a closed allowlist on the backend (`WORKFLOW_CHANGE_REASONS`, module level in `ws/broadcaster.py`) that **degrades an unknown value to `changed`** rather than rejecting it, so a client must treat any value as "look again" |
| `models_arrived` | Models were moved onto the shelf from the watched Downloads folder (backend §25.10) | `model_ids: number[]` - the hub `model.id`s registered; `from_downloads: boolean` - true when the Downloads intake moved them (false for a folder scan or a model download). A "look again" nudge: no row and no name on the wire | Owner sockets only (`!isReadOnly`): `useModelShelfStore().onModelsArrived(model_ids, {fromDownloads})` raises the dot on the title bar's Models segment (cleared when the shelf is opened) and, if the shelf has been read, re-reads it with `markNew` so the arrivals wear the row `New` badge. It also reads `GET /models/workflow-templates` and raises a sticky notice with *Make workflow set* for each template an arrived file completed whose head just arrived (`new`, #2001). With `from_downloads` it raises a success notice, *A new model arrived from your Downloads folder.* (or *N new models…*), whose *Show* opens `/models?model=<first id>`, and the arrivals keep the `New` badge until the shelf is left |
| `snapshot_created` / `snapshot_deleted` | Vault snapshot created or deleted | snapshot info (id, kind, …) | Refresh the snapshots panel |
| `restore_started` / `restore_completed` / `restore_failed` | Vault restore lifecycle | restore info | Drive the restore progress/result UI |

> **`source` migration:** the import emit's legacy value `"user"` is migrated to `"ui"`. During the transition the frontend (`normaliseSource`) accepts **both** — the real signal is the `origin_client_id` match, so accepting the legacy value just over-notifies (safe). Drop the legacy acceptance once both ends have shipped.

**Rules for adding a new event:**
1. Add the enum to `event_types.py`.
2. Use a snake_case wire `type` and document it here.
3. Always include enough context (`picture_ids`, and `change_kind` where cheap) so the SPA can do targeted updates rather than full reloads.
4. For a `pictures_changed` event raised by background work that only touches non-visible/non-sortable columns (embeddings, scores), tag it with `fields` (pass `{"picture_ids": [...], "fields": [...]}` to `notify`) so the SPA can skip the refresh under unaffected sorts. Map the field in `App.vue#pictureChangeFieldAffectsView`.
5. Mutating in-request emits must pass `source`/`origin_client_id` (and `change_kind`) into the event `data` dict — see §8.1.
6. Handle it via `useGridRealtimeSync` (picture events) or the remaining `App.vue` branches (tags/descriptions/characters/plugin).

**Backend filtering**: by event type only. The server keeps the client's last `set_filters`, but every owner socket receives every event type the broadcaster forwards, whatever view it is showing; the SPA decides what an event means for its view (§8.2). The stream is **owner-only** — scoped/READ tokens may connect but receive nothing past the `connected` frame.

### 8.1 Client id & origin attribution

Each browser **tab** generates one opaque id (`crypto.randomUUID()`), persisted in `sessionStorage` (survives reload; in-memory fallback in private mode). The detached Lightbox window keeps its own under another key, because `window.open` copies the opener's `sessionStorage` and one shared id hid each window's changes from the other (#3773). A tab made with the browser's "Duplicate tab" also starts with that copy, so at load each page posts its id on the `pixlstash:clientId` `BroadcastChannel`; when an open page answers that it holds the id, the new page generates another one. A reload finds no other holder and keeps its id. It is:

- stored in `useWsStore` and mirrored into `apiClient.js` module scope (to dodge Pinia-init timing);
- sent on **every mutating HTTP request** as the `X-Client-Id` header (≤200 chars — an oversized value is **dropped, not truncated**, so a crafted long value can never collide with a legitimate short one);
- sent over the socket via `set_filters.client_id` (§7), because browsers can't set headers on a WS handshake.

The backend's `OriginClientMiddleware` captures the header into `request.state.origin_client_id` (and a contextvar). Mutating handlers thread it into the event `data` dict so `_broadcast_ws_event` echoes it back as `origin_client_id`, letting the originating tab suppress the reload for its own optimistic op.

**Security:** `X-Client-Id` is attacker-controllable and is used **only** for echo-matching — **never** for authorization or scoping. It is length-capped and not logged at INFO. The WS stream stays owner-only. Signed off by the CSO when the origin-aware envelope shipped (PR #468).

### 8.2 Frontend decision rule

The picture-event policy lives in [`useGridRealtimeSync.js`](../frontend/src/composables/useGridRealtimeSync.js) (App.vue keeps only socket lifecycle). For each picture event, in order:

1. **Own-origin echo** (`origin_client_id === myClientId`) → **suppress** (the optimistic local op already applied it). **Exception:** an `updated` event whose `fields` include a *server-computed* sort field (`smart_score`, `character_likeness`) that is also the **active sort** → single-card `refreshSmartScoreForImage`/`refreshGridImage` reconcile, never a reload (the optimistic guess can diverge from server truth).
2. **Foreign owner UI** (`source: "ui"`, different origin) → targeted op: `added` → insert at sorted position + highlight (a refetch of the view instead when more than 1,000 of the pictures are not on screen, since every id rides in one URL; the "New pictures" pill instead while search results show, since an insert cannot place a picture in a search's ranking); `updated` → `refreshGridImage`/reposition, gated by `pictureChangeAffectsView(fields)` (ignored when the changed fields don't affect the current view); `removed` → `removeImagesById`.
3. **External** (`source: "external"`) →
   - `added` → the primary-coloured **"New pictures"** pill (never auto-inserts under the user);
   - `removed` → removed **silently** in place (never leave a 404-clickable card); an open lightbox steps past the removed pictures too, for this and the foreign-UI `removed` alike;
   - `updated` with `pictureChangeAffectsView(fields) === true` (would reorder the grid) → the sibling **"Sort order changed externally — click to refresh"** pill, instead of reshuffling under the user;
   - `updated` with known fields that are **invisible** to the current sort/filter → **ignored** (e.g. a background `smart_score` recompute under a date sort) to avoid a per-card `/metadata` + thumbnail **refetch storm** for values that aren't even displayed.
4. **Unrecognised shape** (e.g. a bulk sort/filter-defining change) → a rare, **logged** full-reload fallback.

Three field classes are decided **before** the origin dispatch, because for
all of them the origin makes no difference to what has to happen:

- **Card-content fields** (`detections`, `faces`, `pixels`) → never a pill and never a
  reshuffle. `detections` and `faces` take a targeted per-card `refreshGridImage`; `pixels`
  takes `applyRotatedCards` instead, and is the one card op that is **not**
  deferred under an open lightbox. See §8.3.

  `file_path` counts as card content **beside `pixels` and outside a folder
  view** (no `selectedFolderFilter.pathPrefix` / `referenceFolderId`): only a
  folder view selects on where the file lives, so a layout move
  (`["file_path", "pixels"]`) elsewhere is the same card with a new thumbnail
  URL, for every origin. The sidebar is still refreshed for it, because the
  Folders counts are read from the stored paths. `LayoutMoveTask` emits
  with no origin, typically seconds after a workflow run when a face assignment
  makes the new output's folder untrue; classing the path as an unknown field
  raised the "View changed externally" pill after every run. In a folder view
  the move can take the card out of the view, so it keeps the ordinary dispatch
  (and the pill, from outside the UI).
- **Stack facets** (`stack_count`) → **one batched** `refreshStackFacets(ids)`
  read for the whole event, never a pill, never a reshuffle, and never the
  per-card path: `stack_count` is derived per stack by the listing endpoint and
  is absent from `GET /pictures/{id}/metadata`, so `refreshGridImage` cannot
  repair a stack badge. Uniform across origins for the same reason `restored`
  is: the acting tab has no optimistic local copy of a server-computed count,
  and an undo (Ctrl+Z, the toolbar, the lightbox) has no local grid op at all.
  With `stack_id` in the list the membership moved: the acting tab still takes
  the badge patch (it refetches after its own write), even under the
  stack-time sort, another UI tab re-reads its grid in place (deferred under the
  lightbox), and an external change raises the "View changed externally" pill.
  `stack_position` is a reorder: the same for every other tab, and nothing at
  all for the acting one, which already shows it.

  There is no `MAX_TARGETED_UPDATE` escalation here, deliberately: one read is
  not a fetch storm, and the reload it would escalate to is precisely what must
  not happen while a ghost window is open.
- **Set facets** (`set_ids`) → **one batched** `refreshSetIds(ids)` read
  (`POST /picture_sets/membership`) that rewrites the named cards' set tabs,
  for every origin, so this tab's own undo lands too. Only the tabs change, so
  it is not deferred under an open lightbox.

All three require **every** named field to be in the class. Mixed fields fall through
to the ordinary dispatch, so a cover that also gained a score still gets the
sort treatment its own (separate) announcement carries.

### 8.3 `pixels` and `orientation`: the picture's own bytes

`fields: ["pixels"]` means the FILE was rewritten, so two things the client
holds are stale at once: the thumbnail URL and its cache token (which come from
`POST /pictures/thumbnails`, never from `GET /pictures/{id}/metadata`) and, for
a turn, the `orientation` every surface builds its display URL's `?v=o<n>` from.
A client told only `updated` re-reads metadata it already has and goes on
painting the picture it was already painting.

**Five producers stamp `pixels`, and only two of them are turns — those two
stamp `orientation` alongside it, which is how a client tells them apart:**

| Producer | Fields | A turn? |
|---|---|---|
| `POST /pictures/rotate` | `["orientation", "pixels"]` | yes |
| the operation-log restore behind undo/redo (`_emit`) | `["orientation", "pixels"]` for an orientation; `["pixels"]` for a location | orientation only |
| `ThumbnailGenerationTask` | `["pixels"]` | no — a regenerated bitmap, up to 64 ids per batch |
| `POST /pictures/layout/move-to-match` and `LayoutMoveTask` | `["file_path", "pixels"]` | no — the path moved (card content outside a folder view, §8.2) |

The grid does not care which it was: the thumbnail is re-read either way, so it
keys its applier on `pixels` and uses `orientation` only to decide whether to
defer. The **lightbox** cares about nothing else — its `<img>` URL is built from
the picture id, the format and the orientation, so a regenerated thumbnail and a
moved file leave it untouched, while a turn moves the `?v=o<n>` AND invalidates
the boxes and the text drawn in the file's own coordinate space. Its
`wsOrientationUpdate` signal therefore fires on `orientation`, not on `pixels`.

**Naming the turn is what removed the guesswork.** An earlier revision of this
feature raised the lightbox's signal on `pixels` and inferred the turn by
comparing the orientation before and after a metadata read. That was wrong three
ways: the read can be discarded by the shared request-id counter (leaving the
lightbox stale with no retry, i.e. #1419 again), navigating away and back
rebuilds the record under it, and a NULL orientation — every video, and any row
`MissingOrientationFinder` has not backfilled — read as "turned", so a background
batch re-read the boxes and cleared the viewer's word selection for a change that
turned nothing. Neither `fields` nor a client should have to guess this.

Because the signal is now precise, it is **id-gated** like `ocr_text` and unlike
the score and detection signals: those are ungated because two of their frames
can coalesce into one watcher flush, which cannot happen to a socket-driven ref
(one write per `ws.onmessage`, one macrotask each, Vue's pre-flush queue drained
on the microtask between).

**A TURN's applier runs under an open lightbox**, unlike every other deferred op
in §9.1 of the frontend document: `applyRotatedCards` is fields-only — it writes
the shape and bitmap of cards already present and never inserts, removes or
reorders, a turned photo having nowhere to move to — so there is no
restructuring to keep off the frozen filmstrip, and deferring it only queued a
whole-grid refetch for lightbox close. The exception is a grid list already
parked for close (`pendingGridImages`): that branch of `closeLightbox` assigns
wholesale and clears the deferral flags with it, so an in-place write made then
is discarded with nothing queued to repair it, and the turn defers after all.

A **non-turn** byte rewrite keeps the ordinary deferral. Its card still needs the
applier rather than a metadata refresh — the thumbnail URL is not on
`/pictures/{id}/metadata` — but it is background work arriving in a steady stream
for the length of an import, not a gesture waiting to land.

**`MAX_TARGETED_UPDATE` does not apply to the applier.** That cap is written for
the per-id `refreshGridImage` loop ("one /metadata + thumbnail fetch each"), and
the applier is one batched `POST /pictures/thumbnails` for the whole set.
Escalating it sent the tab that *issued* a 51–200 picture rotate
(`ROTATE_MAX_IDS` is 200) into a whole-library reload of a change it had already
applied optimistically.

**The lightbox must survive that write.** `applyRotatedCards` replaces the
`allGridImages` array, and the lightbox re-seeds its open card from the sequence
frozen at open whenever that prop moves - so without care an undo turns the
picture and the grid's own repaint turns it straight back (#1419). Two things
stop it, both on the frontend: `fetchLightboxMetadata` patches that snapshot's
`orientation`, and the re-seed preserves `orientation` / `pixel_sha` for rows
the patch cannot reach, exactly as the metadata merge excepts the same two
fields from local-wins. See `frontend_architecture.md` §9.1.

**The grid is not the only destination.** `useUpdatesSocket` routes each `pictures_changed` frame to every store that holds a snapshot of a server read, and each destination owns its own decision, the grid's table above is *not* shared. The other subscriber is the **Duplicates queue** (`useDedupStore.applyPictureEvent`), whose rows are groups rather than cards:

- `removed` **with ids** → **surgical**. The named pictures are taken out of every loaded group (candidates, the group's `member_count`, and each deck's depth/`matched_picture_ids`/leader), then any group left spanning fewer than two stack units is removed, the client-side twin of `live_groups_filter`'s HAVING clauses. A full `loadFirstPage` is deliberately *not* used: the queue is windowed and keyset-paged, so rebuilding it throws a triage in progress back to row 1.
- `removed` **with no ids**, and `restored` → **not applied to the list**. A returning group lands at a position in the confidence ordering the client cannot compute (there is no per-signature read), and the queue has never been a live insert surface, a scan's new groups arrive by paging too. The badge, which refreshes on `useSidebarRefresh`'s own `pictures_changed` path, carries the change and the row returns with the next page. The one exception is an **empty window**: "nothing left to review" while the badge says otherwise is a lie, and there is nothing on screen to disturb, so the first page is reloaded.
- **Origin is not consulted.** Unlike the grid, this store never applies a scrapheap move optimistically (no queue action deletes a picture), so its own tab's echo is as new to it as another tab's.
- The **decided page** keeps its thinned rows and only loses their dead tiles, matching the server: the verdict already happened and "clear this decision" is the only route back to it.

**ComfyUI classification:** the **in-app** runner is **UI-initiated but async** — there is no optimistic client-side copy to suppress, because the generation completes server-side after the request returns. `routes/comfyui.py` therefore emits a **single** `picture_imported` with `source: "ui"` and **no origin echo** (`origin_client_id` omitted), so **every** owner tab — including the initiating one — performs a slick in-place insert via `handleForeignUi` rather than the originator suppressing its own echo. It does **not** fire a second `pictures_changed`/`CHANGED_PICTURES` broadcast; the field-scoped `Missing*Finder` events (smart_score/quality) emit their own targeted events later. Externally-run ComfyUI lands via the watch/reference finders, which stay `source: "external"`, origin `null` → the "New pictures" pill.

---

## 9. Image & Thumbnail Serving

Browser-native `<img>` tags **cannot** use the axios interceptor, so the integration relies on:

- **Cookie auth** (sent automatically by the browser on same-origin GETs).
- **Share-token injection** via `appendShareToken(url)` — every component that builds an image URL for direct browser fetch must wrap it.

### Endpoint patterns

| URL | Purpose |
|-----|---------|
| `GET /api/v1/pictures/thumbnails/{id}.webp` | Cached WebP thumbnail, made on demand under a per-picture async lock and kept on disk in `<library root>/.pixlstash-thumbnails/`. |
| `POST /api/v1/pictures/thumbnails` | Batch thumbnail metadata (JSON). |
| `GET /api/v1/pictures/storyboards/{id}.webp` | A video's 11 frames, left to right in one WebP (#2147): tile `i` is the frame on screen at `i / 10` of `GET /pictures/{id}/metadata`'s `duration_seconds` after the first frame, so a client seeks a tile to the first frame's time plus that. Made on demand and cached beside the thumbnail; picture-scoped; the thumbnail's cache headers; 404 for a still or a clip whose frames cannot all be read. |
| `GET /api/v1/pictures/waveforms/{id}.json` | A video's audio peaks as JSON (§2.12). Made on demand and cached beside the thumbnail; picture-scoped. |
| `GET /api/v1/pictures/video-copies/{id}.mp4` | A browser-playable copy of a video the browser refuses (§2.12); 404 until one is made. Build the URL with `appendShareToken` like any other media URL. |
| `GET /api/v1/pictures/{id}.{ext}` | Original file (optionally watermarked). A format no browser draws comes as a render a browser can show (HEIC as JPEG, TIFF as PNG); `?original=1`, as a download asks (`downloadPicture`), sends the stored bytes instead when the response needs no watermark, turn or metadata strip. A TIFF download that needs a watermark or turn is encoded again as a TIFF; such a HEIC download is the JPEG. |

### Generated thumbnails: the URL is stable, so the *response* carries the freshness contract

`GET /characters/{id}/thumbnail` and `GET /picture_sets/{id}/thumbnail` serve a **generated** image from a server-side cache file whose bytes change under an unchanged URL (the face crop is rebuilt when a better picture wins **or when the user pins a different one** — `PATCH /characters/{id}` with `thumbnail_picture_id`, cleared with `null` — the set collage when its top members change). Two facts make this a trap:

- Starlette's `FileResponse` sets an `ETag` but **answers no conditional request** — its only conditional logic is `If-Range` (verified against starlette 1.3.1).
- With no `Cache-Control` at all, browsers fall back to **heuristic** caching, so a regenerated thumbnail can stay stale for an unbounded window with no revalidation.

The client used to paper over this with a per-request `?cb=<Date.now()>`, which guaranteed freshness by re-downloading every character thumbnail on every sidebar refresh — against a route whose picture lookup is already expensive (issue #651).

**Contract (both routes, via `pixlstash/utils/http_cache.py`):** the response carries `Cache-Control: private, no-cache` plus a weak `ETag`, and a matching `If-None-Match` is answered with a bodyless `304` that repeats the `ETag` and the policy. So the browser revalidates every time but transfers bytes only when they actually changed. **The frontend must therefore NOT cache-bust these URLs** — `getCharacterThumbnail(id)` (`frontend/src/api/characters.js`, called by `SideBar.fetchCharacterThumbnail`) exposes no cache-buster, and adding one would restore the download-per-refresh cost the header exists to remove.

Note the contrast with `/pictures/thumbnails/{id}.webp`, which is *content-addressed* (`?v=WxH-<file digest>` changes when the bitmap is regenerated, and differs for a new picture given a deleted one's id) and may therefore be cached for a while: `private, max-age=3600, must-revalidate`. Stable-URL generated images get `no-cache`; version-tokened ones get a max-age.

### Watermarking

The decision to watermark is made server-side per request based on `User.embed_watermark` and the token's scope. The frontend does **not** need to know whether a given URL will be watermarked, but it must regenerate URLs (cache-bust) when watermark settings change.

A video cannot carry the mark, so both video routes (`/pictures/{id}.{ext}` of
a video, and `/pictures/video-copies/{id}.mp4`) answer 403 to a token whose
grant carries `watermark`; `utils/watermark.request_requires_watermark` decides
it for both. Previews (thumbnails, storyboards, face crops, set collages) are
unmarked by design.

---

## 10. File Uploads (Import)

- **Endpoint**: `POST /api/v1/pictures/import` (multipart/form-data).
- **Content**: image files or `.zip` archives (extracted server-side).
- **Deduplication**: server computes `pixel_sha` (SHA-256 of decoded pixels) and skips content it already has, **including content sitting in the Scrapheap**. See below.
- **Async**: the response includes a `task_id`. The frontend polls `GET /api/v1/pictures/import/status?task_id=…` for completion percentage.
- **Real-time**: as pictures are persisted, the backend also broadcasts `picture_imported` over the WebSocket carrying the uniform envelope (§8). The SPA distinguishes its **own** upload (drives the arriving tiles in the grid) from a **foreign owner tab** (slick insert) and from **external** imports (the "New pictures" pill) via `source`/`origin_client_id`.

**Contract**: the SPA sets `isUploadInProgress` for the duration of its own upload so that incoming `picture_imported` events don't double-count.

### 10.1 Three outcomes, not two: the Scrapheap bucket

A file whose `pixel_sha` matches a **soft-deleted** picture is neither imported nor an ordinary duplicate.
Importing it again would put a second copy of every scrapheaped picture back on disk (a bulk "Keep cover only"
cleanup makes that a predictable way to undo the cleanup and double the bytes). Re-importing it means the user
wants it back, so the server **restores** the picture and reports the file in its own bucket.

Both status endpoints carry it, and the buckets are disjoint and sum to the total (never derived by subtraction,
so no summary line can overstate what happened):

| Endpoint | Fields |
|---|---|
| `GET /pictures/import/status?task_id=…` | `imported_count`, `duplicate_count`, `scrapheaped_count`, `failed_count`, `scrapheaped_picture_ids[]`; per-file `results[].status` is `success` / `duplicate` / `scrapheaped` / `failed`; a `failed` entry carries the uploaded file name in `file` and why in `error` |
| `GET /pictures/import/staging/{id}/status` | the same four plus `cancelled_count`, and live per-file `outcomes[]` (below) |

**Per-file outcomes on the staging path (#2512).** Each `file` part of `POST .../staging/{id}/files` may carry a
`key` form field (same order); the status then returns `outcomes[]`, `{key, outcome, picture_id}` per file in the
order the task decided it, `outcome` one of `new` / `duplicate` / `scrapheaped` / `failed`, `picture_id` the matched
picture for the two match outcomes. `?outcomes_from=N` returns only the tail, so a poll costs what changed. A zip's
entries share the zip's key; a cancelled run's unreached files have no entry.

**A damaged file inside a zip.** On the staging path, a picture or caption in a zip that cannot be read or written
(damaged, password protected, an unknown compression method, a full disk) does not stop the others: it counts in
`staged` and ends as `failed`. A zip with no readable picture or video is listed in `skipped`. The one-shot import
refuses the whole request with `400` instead. Both paths leave out the `__MACOSX/` files macOS adds to a zip.

**Captions pair within one folder.** A `.txt` caption tags only the picture with the same stem in the same folder,
on both import paths. On the staging path each `file` part may also carry a `relpath` form field (same order): the
path the file had in the drop, such as `/holiday/x.png`. The server reads only its folder, as a label for this
pairing; it is never joined to a path, opened or stored, and the staged file is still named by the server. A zip's
members sit in the zip's own folder plus their folder inside the archive. The field is optional: a client that sends
none (an older desktop app, the CLI) has every loose file at the top of the drop, which pairs as before. A `relpath`
with a `..` segment, a NUL or more than 4096 characters answers `400` with `detail.code: "invalid_relpath"` before
anything in the request is staged. The one-shot `POST /pictures/import` takes no `relpath`: its loose files are at the
top, and its zip members in their folder inside the archive.

**Cancelling after commit.** `DELETE /pictures/import/staging/{id}` on a committed session stops its
`PictureImportTask` at the next file and answers `stage: "importing"`. The pictures it had already copied in
are kept (inserted, and added to the drop's set, character and project); the files it never reached are counted
in `cancelled_count` and removed with the staging dir. The import then ends as `completed`, so the client keeps
polling and lands the run. Once the task has ended (polled or not) the DELETE answers 409. This drives the grid's arriving
tiles; the pictures still arrive through the `CHANGED_PICTURES` broadcast, not this list. While the commit request
itself is still checking the session, the status reads `committing` and the DELETE also answers 409, so a client whose
commit got no answer keeps polling instead of discarding the files being handed off; a refused commit puts the session
back to `staging`, with the refusal's `detail` in the status's `error`.

**Both status endpoints are `OWNER_ONLY`** (corrected 2026-08-01; they were
`ANY_TOKEN`). The table above is the reason: `results[].picture_id`,
`results[].file` (the vault-relative filename) and `scrapheaped_picture_ids[]`
are per-object data about pictures anywhere in the vault, which is precisely
what `ANY_TOKEN` promises a route does not return. Neither task id nor
`staging_id` being unguessable changes that; a capability URL is not an access
policy. Every `POST` sibling that starts an import is already owner only, so no
caller that could have a task to poll loses access.

`scrapheaped_count` is per **file**; `scrapheaped_picture_ids` is per **picture**, so several incoming copies of one
scrapheaped picture name its id once; they are the pictures the import restored. Both import paths restore through
`scrapheap_service.restore_pictures`, the same function behind `POST /pictures/scrapheap/restore`, so the restore
is one undoable `pictures.scrapheap.restore` operation and broadcasts `CHANGED_PICTURES` with
`change_kind: "restored"` (§8), which the grid already consumes.


---

## 11. Long-Running Operations

Two complementary mechanisms; most workflows use both:

1. **Task-id polling** — for client-initiated operations with a clear end state (import, export, bulk score apply, plugin run on many pictures): the endpoint returns `{task_id}`; the SPA polls `…/status?task_id=…` until completion, then fetches the result (e.g. download the ZIP via `/pictures/export/download/{task_id}`).
2. **WebSocket events** — for backend-initiated state changes (watch folder ingest, background quality/tag/embedding work, plugin progress): the SPA refreshes affected views from events without polling.

**Rule of thumb**:
- If the user triggered it and expects a result file → polling.
- If it changes vault state that other clients also need to see → WebSocket event.
- For UX (e.g. plugin progress bar), emit both: polling for the initiator and WS broadcasting for everyone else.

### 11.1 Object detection (Segment) & bbox export

The **Segment** action runs Florence-2 object detection over the selected pictures and stores labelled boxes per picture (see [backend_architecture.md §6/§7](backend_architecture.md)). It follows the WebSocket-event branch of the rule above — it is a backend task, not a downloadable result.

- **Enqueue**: `POST /api/v1/pictures/detect` with body `{ "picture_ids": [int, …], "prompt": "optional phrase" }`. An empty/omitted `prompt` runs dense object detection; a non-empty phrase runs open-vocabulary grounding for that phrase. Scoped tokens have `picture_ids` filtered to their grant (deny-by-default; all-out-of-scope → 403). Returns `{ "status": "queued", "task_id", "picture_ids", "prompt" }`. Progress surfaces in the existing task-manager UI.
- **Completion**: the task fires a `pictures_changed` event (`{picture_ids, change_kind:"updated"}`) over the WebSocket; the SPA refreshes affected views.
- **Detect faces again** (Analyse menu): the same route with `"target": "faces"` (and `"sensitive": true` for a lower detector threshold) queues a `FaceModelRefreshTask` in redetect mode instead; `prompt` is ignored and the response adds `target` and `sensitive`. A detected face that matches a stored one by place or likeness keeps its row and person, a stored face naming a person that matches nothing is kept, and hand-drawn boxes are untouched. Completion is `pictures_changed` with `fields: ["faces"]` and `new_faces`; the asking tab (`useFaceRedetect`) offers "Try more sensitive" when `new_faces` is 0.
- **Read**: `GET /api/v1/pictures/{id}/detections` returns a **bare JSON array** (object-scope enforced before any read):
  ```json
  [ { "id": 1, "picture_id": 42, "frame_index": 0, "detection_index": 0,
      "label": "dog", "bbox": [x1, y1, x2, y2], "score": null,
      "source": "florence2:od" } ]
  ```
  `bbox` is pixel `xyxy` in the **original** picture coordinate space (same convention as faces). `score` is `null` for Florence (it emits no per-box confidence). The overlay (`Lightbox.vue`) renders these as a toggleable layer next to the face-bbox layer.
- **Export sidecar** (`GET /api/v1/pictures/export?bbox_mode=…`, FULL exports only): writes a per-image `{stem}.json` into the ZIP. `bbox_mode=none` (default) writes nothing. Two formats:
  - `bbox_mode=coco-json` — a COCO-subset sidecar (pixel `xyxy`), written *alongside* the `.txt` caption. Boxes and `width`/`height` scale to match the exported image when a reduced `resolution` is selected.
    ```json
    {"image":"IMG_0001.jpg","width":1920,"height":1080,
     "schema":"pixlstash.detections/v1","bbox_format":"xyxy_px",
     "objects":[{"label":"dog","bbox":[x1,y1,x2,y2],"score":0.0}]}
    ```
  - `bbox_mode=ideogram-json` — an **Ideogram-4 structured-JSON caption** ([official schema](https://github.com/ideogram-oss/ideogram4/blob/main/docs/prompting.md)): this `{stem}.json` *is* the caption ai-toolkit consumes (set `caption_ext: json` in the dataset config). Boxes are **normalized `[y_min,x_min,y_max,x_max]` on a 0-1000 grid** (resolution-independent, so the `resolution` setting does not affect them). Each detection is a `type:"obj"` element with its label as `desc`; key order (`type, bbox, desc` / top-level order) is preserved because the model was trained on a fixed key order. The picture's caption becomes `high_level_description`; `style_description` is omitted (optional). The `.txt` caption is still written per `caption_mode`, so the user picks which one ai-toolkit reads via `caption_ext`.
    ```json
    {"high_level_description":"a dog on grass",
     "compositional_deconstruction":{"background":"",
       "elements":[{"type":"obj","bbox":[y_min,x_min,y_max,x_max],"desc":"dog"}]}}
    ```

### 11.2 Replaying a picture's recipe

A picture's own recipe can be run again through the shipped ComfyUI engine. It follows the WebSocket branch of the rule above: the dialog submits and closes, the backend follows the run and reports it in `GET /workers/progress` (`runs`), which is what the Tasks tab draws; the output arrives as a normal `picture_imported` event and is inserted in place (§8).

**The dialog that owned this pair of round trips was `RemixDialog` ("Generate variants…"), deleted in v1.12 F5 (#1407).** The recipe read below is unchanged and is still what the lightbox's Recipe tab and the Run popup prefill from; what changed is the *submit*. The Run popup sends `POST /api/v1/workflows/run` (§ the one run route, B7) rather than `POST /comfyui/run_recipe`, so the reason codes it renders are that route's, not this one's `preflight`. `run_recipe` itself was then deleted by B9 (#1410), which leaves `POST /api/v1/workflows/run` the only way to replay a recipe.

Two round trips, both scoped to the source picture (`PICTURE_SCOPED` in `ROUTE_POLICIES`):

- **Ask** `GET /api/v1/comfyui/pictures/{id}/recipe`. Answers whether the file carries a *replayable* recipe — the embedded API-format `prompt` chunk, never the UI `workflow` chunk — and pre-flights it against the user's ComfyUI:
  ```json
  {"available": true, "reason": null, "source": "comfyui",
   "summary": "API Workflow · 12 nodes",
   "positive_prompt": "…", "negative_prompt": "…", "seed": 12345,
   "settings": {"steps": 25, "cfg": 7.5, "sampler_name": "euler",
                "scheduler": "normal", "denoise": 1.0},
   "workflow_id": "…", "models": ["…"], "loras": [],
   "node_count": 12,
   "node_classes": ["CheckpointLoaderSimple","CLIPTextEncode","KSampler","SaveImage"],
   "node_class_counts": {"CLIPTextEncode": 2, "CheckpointLoaderSimple": 1,
                         "KSampler": 1, "SaveImage": 1},
   "lora_chain": {"branches": false, "trunk": [{"node_id": "10", "name": "…"}],
                  "passes": [], "note": null, "refusal": null},
   "source_is_imported": true, "source_label": "Watched folder",
   "seed_inputs": [{"node_id":"3","class_type":"KSampler","field":"seed","value":1}],
   "preflight": {"ok": true, "checked": true, "missing_node_classes": [],
                 "missing_models": [], "missing_input_images": [],
                 "has_save_image": true, "unchecked_fields": 0,
                 "unchecked_models": 0}}
  ```
  `node_classes` (distinct `class_type`, sorted) and `source_is_imported` / `source_label` exist for the owner's **consent** decision, not for display polish — see the untrusted-graph note below. `node_classes` is read from the file, so unlike everything under `preflight` it is populated even when ComfyUI was unreachable.
  `node_class_counts` is the same list with how many nodes of each class, so a second sampler pass shows where the distinct list names its class once. `lora_chain` is the Edit LoRAs chain reader's view of the picture's own graph (#1579): `trunk` holds the LoRAs every pass reads, and `passes` holds one `{node_id, class_type, title, loras}` per sampler pass where the model forks, with `branches` true exactly then. It is typed from the same `/object_info` read the pre-flight makes, so with ComfyUI unreachable, or `preflight=false`, `branches` is `null` and `refusal` says why, as it also does for a chain the reader refuses. `null` is "not known", never "straight". `null` for an A1111 or unconvertible editor recipe.
  **Three distinct negative answers, and the SPA must not collapse them**, because they send the user to three different places:
  | Response | Meaning | UI |
  |---|---|---|
  | `available:false`, `reason:"no_prompt_chunk"` | Ordinary photo or stripped metadata: nothing was made in ComfyUI here. **The lightbox hides its Recipe tab entirely on this answer** | Recipe mode disabled: "No executable workflow embedded" |
  | `available:false`, `reason:"editor_graph"` | The file carries ComfyUI's editor graph and PixlStash could not rebuild it exactly — a node class this ComfyUI does not have, a widget array it cannot account for, a subgraph whose definition is missing or whose values do not match its inputs. `conversion_problems` is one sentence per reason | Recipe mode disabled, the recipe still shown (prompt, models, seed read off the editor graph), with `conversion_problems` printed under the refusal |
  | `available:false`, `reason:"a1111"`, `source:"a1111"` | A1111 output: its recipe is readable (prompts, settings, LoRAs, seed) but is not a graph ComfyUI can be handed | Recipe mode disabled, the recipe still shown. A client that does not know this value falls through to the row above, which stays true |
  | `available:false`, `reason:"no_seed_input"` | The graph has no seed to change, so a re-run would be byte-identical (and would be deduped on `pixel_sha`, emitting no event — the user would see nothing at all) | Recipe mode disabled, with that reason |
  | `preflight.ok:false` | Checked, and this ComfyUI cannot run it | Recipe mode disabled, naming the missing node types / models / input images |
  | `preflight.checked:false` | ComfyUI was unreachable — **the check did not run; this is NOT a pass** | Recipe mode stays *selectable* but is **refused by default**: the run needs an explicit acknowledgement (below) |

  **`settings`, `negative_prompt` and each `lora_slots[].strengths` are read from the picture's own file**, like `positive_prompt` beside them. `settings` holds whichever of `steps` / `cfg` / `sampler_name` / `scheduler` / `denoise` the graph names — read from any node, since split-sampler graphs spread them over a scheduler, a `KSamplerSelect` and a `CFGGuider` — so **treat every key as optional** and do not read the block as "the settings of the pass that made this picture": a graph that samples twice can report one pass's steps beside another's CFG. `strengths` is always numbers (`{"model": 0.8, "clip": 0.6}`), on both branches, and a key is absent rather than of another type when the graph wires it or the value cannot be rendered. Each settings key is reported **at its own type** — `steps` an int, `cfg` and `denoise` numbers, `sampler_name` and `scheduler` strings — and a value of the wrong type is absent rather than passed through, so `steps` is a number on both branches and never a string to be parsed. `workflow_id` names the workflow the picture's variant is in (#1623 replaced the card's `workflow_key`): an automatic workflow's id is `auto:<64 hex>`, a digest of the stripped graph and its base-model families, which this token can already read from `/workflow`, and a manual one is a random uuid that says only that the owner grouped this topology by hand — see the backend note. What a `workflow_id` *groups* is an owner-only question, answered by the Workflows routes and never by this one.

  On the `a1111` branch the values come from the infotext instead. a value that is wholly a number is reported as one (`steps`, `cfg_scale`), and anything else stays the text A1111 wrote (`size: "512x768"`, `sampler: "Euler a"`). `settings` then carries **A1111's own field names, as an open set** — `steps`, `sampler`, `cfg_scale`, `size` and whatever else that build wrote (`denoising_strength`, `clip_skip`, ADetailer and ControlNet fields) — so render it as a list of name/value pairs rather than reaching for named keys. **One key is PixlStash's own**: a ControlNet field names its model inside its own value, and that name is lifted out into `<field>_model` (`controlnet_0_model`, `…_model_2` for a second) so it can be forgotten like any other model (#1375), which also means the `controlnet_0` beside it no longer repeats the name. Both are still rendered as ordinary name/value pairs; the lifted name is not added to `models`, which stays the checkpoint. `lora_slots[].node_id` and `.class_type` are `null` there: the reduction's ids name no node in any graph, and there is no replay to send one back to.

  `unchecked_fields > 0` means the check was partial (a field ComfyUI does not enumerate, a `remote` combo it fills lazily, or a custom loader whose list came back empty). An empty list from one of ComfyUI's own loaders (`CORE_FOLDER_LOADERS`: checkpoint, UNET, LoRA, VAE, CLIP, ControlNet, upscaler…) is not a gap: they read their folder on every `object_info`, so it means that folder is empty and the file is reported in `missing_models` and must not read as a clean bill of health. It is **not** the same state as `checked:false` and must not be gated the same way. `unchecked_models` counts the other gap: a model-shaped value (a model file extension) on a loader PixlStash cannot read at all, so it was never compared; a "no missing models" answer is only as good as that count is small.

- **Run** `POST /api/v1/workflows/run` (§11.1). The per-picture replay routes this step used to name — `POST /api/v1/comfyui/run_recipe` and `POST /api/v1/comfyui/run_i2i` — were retired in #1410; the consent and seed rules below are unchanged and are now that route's. It returns `{status, prompts:[{workflow_id, prompt_id}]}`; the backend follows each prompt and lists it in `GET /api/v1/workers/progress` under `runs` (`prompt_id`, `label`, `workflow_id`, `status` `queued` or `running`, `percent`) until it ends, which is what every tab's Tasks row is drawn from (#1862). The body's optional `label` is what that row is called; without one the server names the run (`Clone picture`, or its workflow).

**The client never sends a graph.** The run route re-extracts the prompt chunk from the picture's file on every call. That keeps the picture-scoped authz declaration a complete access control for the endpoint, and it means a stale client cannot replay something the file no longer contains.

**But the graph is still untrusted input, and the contract reflects that** (review finding R3, CWE-829). It is authored by whoever made the image file; replaying it executes it on the owner's ComfyUI, bounded only by their installed node packs. The owner is the trust anchor, so the two sides split the job:

- **Server side.** The run **refuses** when `preflight.checked` is false and the body carries no `allow_unchecked: true`: `200` with `{"status": "refused"}`, `runs: 0` and the reason on the group, not a `400` — the batch shape reports per card, so a client must read `status` rather than the HTTP code. The refusal is enforced on the server, not only in the dialog — a UI-only gate is not a gate. **Consent is the literal JSON `true`** (`StrictBool`): `"true"`, `"yes"`, `"on"` and `1` are each a `422`, because a lenient cast would read `"false"` as consent too. The retired `run_recipe` also took the camelCase `allowUnchecked`; `POST /workflows/run` does **not**, so that spelling is a field the model ignores. An accepted override is logged with the node classes that ran.
- **Client side.** The SPA must render `node_classes` before the run button is usable, must send `allow_unchecked` **only** for a run the user explicitly acknowledged (never as a constant, never when `preflight.checked` is true), and must surface `source_is_imported` as information rather than a gate (it is the Source row in the disclosure; it was a banner until 2026-08-06, which fired on the common watched-folder case). The gate is deliberately narrow: an acknowledgement in front of a common state becomes a reflex and stops protecting the rare one. **The v1.12 Run popup goes one step further and never sends `allow_unchecked` at all** — an uninspectable ComfyUI blocks the run, and the backend refuses independently — so `allow_unchecked` now has no caller in this app and remains for programmatic ones.

**A fixed seed takes the full 64-bit range** (the shipped Flux2 Klein template's own `noise_seed` exceeds 2³²; the retired template paths checked 32 bits). The dialog caps its input at `Number.MAX_SAFE_INTEGER` regardless, because above 2⁵³ a JavaScript number cannot carry the value the user typed.

---

### 11.3 Work waiting for the GPU

PixlStash admits the GPU work it starts against the card's measured free memory (backend §7, *VRAM arbitration*). A ComfyUI run that does not fit is **held in PixlStash**, not queued in ComfyUI, until it does.

**Lifecycle of a held run.** `POST /workflows/run` asks the arbiter for each run's memory. Granted at once (the common case), the run is submitted inline and the answer is exactly as before, ComfyUI's validation refusal included. Otherwise the answer's entry is `{run_id: "run-<hex>", prompt_id: null, status: "waiting"}`, and:

1. `GET /workers/progress` lists it in `runs` with `status: "waiting"` and in `resources.leases` (joined by `run_id`) with its `waiting_reason`: a backend-written `text`, `need_mb`, `free_mb`, `short_by_mb`, its `position` in the GPU's queue, what `blocked_by` it, and the `actions` possible now (`run_anyway`, `cancel`, `quit_comfyui`). A lease short of memory on the card a local ComfyUI holds also carries `comfyui_clear` `{phase, jobs, freed_mb, failed}`: `jobs` while ComfyUI has prompts queued, `clearing` while the reclaim ladder has it unload (`freed_mb` so far), `cleared` if it still waits (`failed` when ComfyUI refused), `done` once granted; null when ComfyUI has nothing to give it.
2. On grant the backend submits it. ComfyUI's validation refusal at that point is the run's failure (`GET /workflows/runs/{run_id}` → `failed` with ComfyUI's words, and a `plugin_progress` failure). Accepted, it gets its `prompt_id` and from then on is an ordinary run: every later event names the prompt id, and `GET /workflows/runs/{id}` answers by either id.
3. `POST /resources/leases/{lease_id}/run-anyway` starts it now regardless of fit; the other waiting work keeps its order. `POST /resources/leases/{lease_id}/cancel` withdraws it and it never reaches ComfyUI (`failed`, `stopped: true`). `POST /comfyui/abort` cancels every held run as well as ComfyUI's own queue.
4. Held runs live in memory only: a restart forgets them.

**Readers must match on either id.** Anything that matches the POST's answer to later state (the Run popup, the grid's run badges, MCP's `run_workflow`) matches `run_id` OR `prompt_id`, and treats `waiting` as not ended.

**The snapshot** (`resources` on `GET /workers/progress`, owner only, `null` for any other token):

```
{enforcing, devices: [{uuid, name, total_mb, used_mb, free_mb, reserved_mb, reserved_by: {tenant: mb}, budget_mb, measurable, pixlstash}],
 ram: {total_mb, available_mb},
 holders: [{device, tenant, label, used_mb, measured_by, lease_id, outside_pixlstash}],
 leases: [{id, tenant, label, kind, state, device, need_mb, ram_mb, reserved_mb, held_mb, peak_mb, since,
           worker_type, run_id, job_id, workflow_id, progress: {step, total, loss} | null, on_cpu,
           warnings: [{code, text}], comfyui_clear, waiting_reason}],
 comfyui: {device, held_mb, idle, jobs} | null,
 preempted: [{worker_type, caused_by, since, text}],
 summary: {state: idle | running | waiting, headline}}
```

`reserved_by` splits `reserved_mb` by tenant (reservations not yet grown into); the GPU bars (Tasks tab, Run anyway dialog) draw each in its tenant's colour, paler, and only the rest as spare.

PixlStash's own tasks appear as `light` leases (one per running GPU task, `worker_type` set; `on_cpu: true` for one that spilled to the CPU) and never wait. `preempted` lists work paused to make room until the lease that caused it is granted.

`resources` sits beside the response's older `process` block, which it does not replace. `process` is this process's usage (`vram_used_gb`, `vram_total_gb`, `vram_percent`, null without a GPU), and the VRAM limit slider in Settings › GPU & compute reads its upper bound from `process.vram_total_gb`.

**Workflow cards** carry `vram: {need_mb, measured_runs, exclusive, exclusive_source, exclusive_at, trend, peaks}` (peaks on the detail read only, each with the `pixels` it was measured at); `PATCH /workflows/{id}` takes `exclusive`, and `forget_vram_peaks: true`, the GPU memory section's Reset. The owner's `auto_exclusive_after_oom` rides `GET`/`PATCH /users/me/config`.

**PixlStash's GPU.** `GET /compute/gpus` (local owner) lists each GPU with `used_by`, the one `selected` (`auto` or a UUID), the one `resolved` (in use now) and `auto_reason` (which says no GPU is used when the loaded torch has no CUDA); `PATCH /compute/gpu {gpu}` stores the choice and answers `restart_required: true`. The desktop restarts through the runtime-switch path; a headless install is restarted by its operator.

## 12. Configuration Sync

- All persistent user settings live on the `User` row (see [backend_architecture.md §6](backend_architecture.md#6-database-models)).
- Frontend fetches them once at boot into `sessionContext` and a local `configSnapshot` ref.
- Updates use `PATCH` against the user-config endpoint with **partial** payloads (only changed fields).
- The SPA applies updates **optimistically** to local refs and reconciles on response. Failed updates revert and surface a toast.
- Hidden tags, sort, columns, theme, watermark settings, smart-score penalised tags, etc. are all part of this object — keep the field names identical on both sides.
- **The Random sort is saved as its seed** (#3822), so the order is the same after a restart. `random_sort_seed` is an integer while the sort is Random and null otherwise; PATCH null to clear it, and a bad value is HTTP 400. `sort` keeps the last other sort, because an older build rejects a stored `RANDOM`. It is on the server because the desktop window gets a new port, and so an empty `localStorage`, on every launch.

---

## 13. Error Handling Contract

| HTTP status | Frontend reaction |
|-------------|------------------|
| `2xx` | Use response data |
| `400`, `422` | Surface the response's `detail` field in a toast; do not log the user out |
| `401` | Auto-logout (see §3); SPA navigates to login. Suppressed for share-token sessions and the auth probe |
| `403` | Toast "permission denied"; component disables the action |
| `404` | Component-local "not found" state |
| `409` | Surface conflict details (used by import-dedup and rename operations) |
| `5xx` | Generic error toast; the user may retry |

Backend rule: errors must use FastAPI's `HTTPException(status_code, detail=...)` with a human-readable `detail`. Never return a `500` for an expected validation failure.

---

## 14. Build & Deployment Coupling

### Build output

[vite.config.js](../frontend/vite.config.js) writes the build to **`../pixlstash/frontend/dist`** — directly into the Python package. This is intentional: `pip install -e .` then ships the built SPA along with the backend.

### Serving order (in `_setup_routes`)

1. `/assets/*` is mounted as `StaticFiles(directory=…/frontend/dist/assets)`.
2. `/` returns `frontend/dist/index.html` (the SPA shell). If the dist directory is missing (e.g. a clean dev checkout), the root returns a small JSON status so the user sees a clear error.
3. All API routers are mounted under `/api/v1/`.
4. Other top-level routes are added explicitly for public sharing.

### Dev workflow

- Backend: `python -m pixlstash.app` (default port `9537`).
- Frontend: `npm run dev` inside [frontend/](../frontend/) (Vite at `:5173`, HMR enabled).
- CORS regex automatically permits `localhost:5173`.
- Cookies cross ports only if both sides agree on credentials (`withCredentials: true` + `allow_credentials=True`).

### Production workflow

- `npm run build` → `pixlstash/frontend/dist/`.
- Run `python -m pixlstash.app`; the SPA is served from the same origin as the API. No proxy needed.

**Pitfall**: forgetting to run `npm run build` before packaging leaves users with the JSON status fallback at `/`.

---

## 15. Host vs Container Paths

When the backend runs in Docker, filesystem paths in the database refer to **container paths**, but the user thinks in **host paths** (e.g. when picking watch folders or reference folders).

- Translation happens entirely backend-side via [utils/path_mapper.py](../pixlstash/utils/path_mapper.py) and [utils/host_path_utils.py](../pixlstash/utils/host_path_utils.py).
- `ImportFolder` / `ReferenceFolder` rows carry both `path` (container) and `host_path` (display).
- API responses include both values for these resources; the SPA must display `host_path` and only send a `host_path` (never a container path) when creating new folders. The backend resolves to a container path.
- The folder picker at `GET /api/v1/filesystem/browse` returns results in container-path space; the SPA presents them with their host equivalents.

The frontend itself should **never** transform paths — always trust the backend's translation.

---

## 16. Versioning

- A single source of truth for the version: the root `pyproject.toml`.
- The backend exposes it via `GET /version` (returns `version`, `install_type`, `docker_variant`).
- The frontend bakes it in at build time via `vite.config.js` (`__APP_VERSION__` reads `pyproject.toml`).
- The SPA can call `/version` at runtime to detect a backend upgrade and prompt the user to reload.

**Rule**: bump the version in `pyproject.toml` *before* building the frontend so the bundle reflects the actual release.

---

## 17. Integration Pitfalls

A focused list — read before changing anything that crosses the boundary.

1. **Don't add new routers without `prefix=API_V1_PREFIX`.** The interceptor expects every API call under `/api/v1`.
2. **Don't bypass `apiClient`.** Hand-rolled `fetch()` calls skip auth, share-token injection, and 401 handling.
3. **Always wrap browser-fetched image URLs in `appendShareToken()`.** Share mode silently breaks without it.
4. **Use snake_case wire `type` strings for events**, not the `EventType` enum name. Mismatched names manifest as a silently dead UI.
5. **Always include `picture_ids` in picture-related events** so the SPA can do targeted refresh — full reloads on every event will not scale.
6. **Optimistic UI must reconcile on failure.** Always revert local state if the PATCH errors out.
7. **Settings field names are a contract.** Renaming a `User` column requires a coordinated frontend change and an Alembic migration.
8. **CORS depends on cookies.** If you ever set `withCredentials: false` on the client or `allow_credentials=False` on the server, the SPA cannot log in.
9. **Image URLs from `<img>` tags use cookie auth.** If you ever switch to header-only tokens for browser sessions, all `<img>` URLs must become blob URLs fetched through `apiClient`.
10. **`frontend/dist/` is part of the Python package.** Add the build step to release automation; never commit a stale `dist/`.
11. **Host vs container paths**: do not let host paths leak into the database, and never display container paths in the UI.
12. **WebSocket reconnect is silent.** If the backend changes the filter schema, old clients will keep sending stale filters until they reload — version the filter message if you change it incompatibly.
13. **Delete-forever is a two-call flow and cannot be short-circuited.** `POST /pictures/scrapheap/delete-preview` returns a single-use `confirm_token` bound to that exact selection; `DELETE /pictures/scrapheap` refuses without it (400 missing, 409 spent/expired/wrong-selection) and destroys nothing on a refusal. A type-to-confirm dialog is a client control and proves nothing to the server — CORS admits any `localhost`/LAN-IP *port* with credentials (§6), so a page on another local port could otherwise drive the one irreversible endpoint. Clear the token after every attempt and re-run the preview to retry; never cache one.
    The delete destroys none outside the ids the preview read, so a picture binned after the preview stays in the Scrapheap.
14. **`X-Client-Id` / `origin_client_id` is for echo-matching only — never authorization.** It is attacker-controllable; any access decision based on it is a vulnerability. Every mutating in-request emit must carry `source`/`origin_client_id` in the event `data` dict, or the originating tab will full-reload on its own change.
15. **`PUT /picture_sets/{id}/members` replaces; `POST` on the same path appends.** Same path, same body, opposite effect. The PUT refuses (400) a replacement that would leave a non-empty set empty unless the body carries `allow_empty: true`, and reports `removed` beside `members`. Removing one picture is `DELETE /picture_sets/{id}/members/{picture_id}`; its `picture_id` is an integer, so a non-numeric segment is a 422, never a 500 (#1580).
16. **`original_file_name` is not unique.** It is the basename the file arrived with, and generators reuse names (`image_00008.png`) freely; many pictures can share one. Never join on it; join on `id`.
17. **`Picture.source_picture_id` is not provenance.** It is a work marker: set on a generated or plugin output so `SourceFaceLikenessTask` can copy character assignments from the source's faces, then cleared once that task has run. A NULL says nothing about whether the picture was derived from another.
18. **A set's parent pair is replaced whole, and a parent is a home, not a filter (#2124).** `PATCH /picture_sets/{id}` with either `parent_set_id` or `parent_character_id` sets both from the body, a missing key being null, so "Move out of" sends both nulls; a PATCH naming neither leaves the parent alone. Nesting past three levels, counting the person or top-level set, is a 400, and a moved set's children count. A child's pictures need not be in its parent and a parent's `picture_count` is its own pictures only. Deleting a parent set or person lifts its children to the top level. A scoped (share) token reads both parent ids as null, because the parent can lie outside the grant; the sidebar then shows the set at the top level, which is why `buildSetTree` roots any set whose parent is not listed.

---

## 18. Integration Diagrams

### 18.1 End-to-end request & event flow

```mermaid
sequenceDiagram
    autonumber
    participant U as User (Browser)
    participant SPA as Vue SPA
    participant AX as apiClient (axios)
    participant WS as WebSocket (/api/v1/ws/updates)
    participant API as FastAPI (/api/v1)
    participant V as Vault / Workers
    participant DB as SQLite

    U->>SPA: open app
    SPA->>AX: GET /check-session
    AX->>API: cookie + Bearer
    API-->>AX: 200 user context
    SPA->>WS: open connection
    SPA->>WS: { type: set_filters, ... }

    U->>SPA: upload images
    SPA->>AX: POST /pictures/import (multipart)
    AX->>API: forward
    API->>V: enqueue import + processing
    API-->>AX: { task_id }
    AX-->>SPA: task_id
    loop until done
        SPA->>AX: GET /pictures/import/status?task_id=…
        AX-->>SPA: { progress }
    end

    par Background pipeline
        V->>DB: write Picture, Quality, Tags, Embeddings
        V-->>API: emit events (snake_case type)
        API-->>WS: push to every owner socket
        WS-->>SPA: { type: pictures_changed, picture_ids: [...] }
        SPA->>SPA: refresh grid / sidebar
    end

    U->>SPA: open a picture
    SPA->>SPA: build <img src=/api/v1/pictures/{id}.{ext}>
    Note over SPA,API: Browser sends cookie automatically;<br/>share token appended via appendShareToken()
    API-->>SPA: image bytes (watermarked if applicable)
```

### 18.2 Origin & build coupling

```mermaid
flowchart LR
    subgraph DevTime["Dev mode"]
        Vite["Vite dev server :5173"] -- HMR --> Browser
        Browser -- "REST + WS<br/>(VITE_BACKEND_URL or :9537)" --> Backend9537["FastAPI :9537"]
    end

    subgraph BuildTime["Build"]
        NPM["npm run build"] --> Dist["frontend/dist/"]
        Dist -. "outDir: ../pixlstash/frontend/dist" .-> Packaged["pixlstash/frontend/dist/"]
    end

    subgraph Production["Prod"]
        UserBrowser[Browser] -- "everything same-origin" --> Single["FastAPI :9537<br/>(serves SPA + API + WS)"]
        Single -- "GET /" --> Packaged
        Single -- "GET /assets/*" --> Packaged
        Single -- "/api/v1/*" --> Single
        Single -- "/api/v1/ws/updates" --> Single
    end
```

### 18.3 Auth & share-token routing

```mermaid
flowchart TB
    Req["Frontend code calls<br/>apiClient.get('/pictures')"]
    Interceptor{"Request interceptor"}
    Abs{"Absolute URL?"}
    SameOrig{"Same origin?"}
    Inject["Inject ?token=…<br/>if share active"]
    Prefix["Prepend /api/v1"]
    Send["Send with cookie + Authz header"]
    Resp{"Status?"}
    OK["Resolve data"]
    Logout["logout() unless<br/>share-token or auth probe"]
    Throw["Reject with error"]

    Req --> Interceptor --> Abs
    Abs -- "yes" --> SameOrig
    SameOrig -- "yes" --> Inject
    SameOrig -- "no (external)" --> Send
    Abs -- "no" --> Inject --> Prefix --> Send
    Inject --> Send
    Send --> Resp
    Resp -- "2xx" --> OK
    Resp -- "401" --> Logout --> Throw
    Resp -- "other" --> Throw

    Browser["<img :src=appendShareToken(url)>"] -. "cookie auto-sent;<br/>?token= preserved" .-> Send
```

---

## 19. Duplicates Queue API

The contract behind the sidebar **Duplicates** destination. Every route is
`owner_only`; a share token gets 403 on all of them. Backend design is
`docs/backend_architecture.md` §22. The full route table, and the rules the
frontend leans on (including `GET /dedup/stacks/{stack_id}/members`, which this
section only names), are in [§2.1](#21-the-dedup-contract); read both, and keep
the two in step.

**Two rules the client must hold to.** The queue is *paged*, never fetched whole
(`GET /dedup/groups` returns `total` so a scrollbar can be sized without a second
request), and a group is addressed by its **`signature`**, never by an id. The
signature is a hash of the group's member content hashes, so it survives a rescan
and a re-import; a numeric id would not.

### `GET /dedup/policy`

No parameters. Renders the tier switches and the threshold slider so 0.90 and the
0.65 floor are never hardcoded twice.

```jsonc
{
  "defaults": { "near_enabled": false, "embedding_enabled": false,
                "threshold": 0.9, "min_group_size": 2, "max_group_size": 24 },
  "bounds": {
    "min_threshold": 0.65, "max_threshold": 0.99999,
    "tiers": ["exact", "near", "embedding"],
    "always_on_tiers": ["exact"],
    "tier_requires": { "exact": null, "near": "exact", "embedding": "near" },
    "scope_types": ["global", "project", "set", "character", "folder"],
    "verdicts": ["stacked", "keep_separate"],
    "max_page_size": 200
  }
}
```

`always_on_tiers` is why the exact switch renders disabled; `tier_requires` is why
enabling *embedding* must first enable *near*. Sending `embedding_enabled=true`
without `near_enabled` is a **400**, and a `threshold` below `min_threshold` is a
**422** — neither is silently corrected.

### `GET /dedup/groups`

Query: `near_enabled`, `embedding_enabled`, `threshold`, `scope_type`,
`scope_id`, `cursor`, `limit` (≤ 200), the deprecated `offset`,
`decided` (default `false`) and the repeatable `verdict`. With `decided=true` the same shape pages the
**resolved** groups instead — each row additionally carrying its live
`verdict` (`stacked` | `keep_separate`) and `decided_at` — so a decision can
be reviewed and cleared via `POST /dedup/verdicts/reopen`. The decided page
deliberately ignores the tier gate and the threshold: a decision made under
yesterday's policy must not be hidden by today's. On the open queue both
fields are `null`.

**The decided page has its own filter: `verdict` (2026-07-30).** The tier gate
is not in force there, so what the Duplicates toolbar's filter menu offers on
that page is the *decision*: `verdict=stacked`, `verdict=keep_separate`, or
neither for both (the param is repeatable, and listing every verdict means the
same as omitting it). `total` and `next_cursor` are computed under the same
filter as the page, so the scrollbar can never be sized for rows that will not
be served. Every decided response also carries `by_verdict` — the per-verdict
count taken **without** the filter, so the menu can say what turning a verdict
back on would add — and `verdicts`, the echo of the filter in force. `by_verdict`
may sum to less than `total`: a resolved group whose live verdict row is missing
still lists (so its "clear decision" way back survives) but belongs to no
verdict. Sending `verdict` **without** `decided` is a **400** — open-queue
groups carry no verdict, so the filter could only silently empty the queue.

**The decided page is ordered by recent activity descending.** A stacked
verdict uses its live `PictureStack.updated_at`, so editing that stack brings
its group back to the top of Decided and the Compare Group sequence. Other
verdicts use `decided_at` (2026-07-30; the open queue keeps its
confidence-descending order). `next_cursor` encodes that same effective
timestamp. Both pages mint **distinct cursor families** that reject each other
with a 400 — never reuse a queue cursor on the decided page or across the flip.

**`decided_at` is display-ready.** It means "when this decision last became
live" (a redo re-stamps it), even though a stacked row may sort by the newer
stack activity described above. Format is
**UTC ISO 8601** with microseconds and an **explicit offset**
(`"2026-07-30T12:28:53.123456Z"`; a route that returns a plain dict writes
`+00:00` instead) — the same convention as every other database timestamp on
this API (`created_at`, …), since every datetime column reads back aware UTC
(#1503). Clients must still accept a string with no
offset and read it as UTC: timestamps kept inside JSON payloads (the operation
log's recorded state) are naive-UTC. It is `null` on the open queue and `null` for the stale
edge of a resolved group whose verdict is missing or reopened (such rows sort
into the list's tail); the server never invents a stamp for them.

```jsonc
{
  "groups": [{
    "signature": "9f2c…",           // the id every verdict route takes
    "tier": "exact",                 // exact | near | embedding
    "confidence": 1.0,               // 1.0 for exact; else the WEAKEST pairwise link
    "member_count": 2,
    "cover_picture_id": 41,          // a preselection, never a silent decision
    "why": [                         // group evidence, BOTH directions
      { "text": "Identical file hash", "against": false },
      { "text": "Different resolution", "against": true }
    ],
    "created_at": "2026-07-29T09:00:00",
    "candidates": [{
      "picture_id": 41, "width": 6016, "height": 4016, "megapixels": 24.16,
      "size_bytes": 14800000, "format": "jpeg", "is_raw": false,
      "score": 4, "tag_count": 2,
      "created_at": "2026-05-12T14:22:00", "imported_at": "2026-05-13T08:00:00",
      "stack_id": null, "reference_folder_id": null,
      "file_path": null,             // non-null ONLY for reference-folder pictures
      "thumbnail_version": "320x240",// append as ?v= — same token the grid uses
      "smart_score": 4.3,            // [1,5]; null = not computed/failed → dash
      "sharpness": 0.31,             // typical 0–0.5; null = not computed/failed
      "cover_score": 108.64,         // DEPRECATED legacy composite — do not use
      "why": [{ "text": "Best smart score (4.3)", "against": false },
              { "text": "Highest resolution", "against": false }]
    }]
  }],
  "total": 128, "offset": 0, "limit": 20,
  "cursor": null,                    // echo of the cursor this page was read from
  "next_cursor": "MXwxfDQy",         // pass back as ?cursor=; null at end-of-found
  "policy": { … }, "scope": { "scope_type": "global", "scope_id": null, "key": "global" },
  "scan": { "status": "running", "scanned_pictures": 79412, "total_pictures": 112000,
            "scanned_buckets": 210, "total_buckets": 940, "groups_found": 128,
            "error": null }
}
```

**Page with `cursor`, not `offset`.** Send the previous page's `next_cursor`
back verbatim and stop when it is `null`. The queue is a live list: deciding a
verdict removes the group the user just decided, and a tier-2 scan commits new
groups after every bucket, so an `offset` re-read skips exactly as many groups as
changed underneath it — reproducibly, with a single verdict between two pages.
The cursor is **opaque**: never construct, parse or edit one. A cursor the server
did not mint is a **400** (not a silent restart from page 1), `offset` is
deprecated but still works, and sending **both** is a **400**.

`scan` is the banner. `status` is `idle` when the scope has never been scanned —
that is not an error, the queue still shows what an earlier global scan found.
`file_path` is populated **only** for reference-folder pictures, where the user
manages the files; for a managed-library picture the path is an implementation
detail and the API returns `null`.

Render the `why` pills as reasons, not conclusions: `against: false` is the olive
check, `against: true` the red x. A group carrying red pills is the one that needs
Compare.

**`thumbnail_version` must be appended as `?v=`** to every thumbnail URL the queue
builds — `/api/v1/pictures/thumbnails/{picture_id}.webp?v={thumbnail_version}` —
exactly as the batch-thumbnail endpoint does (both come from the same server-side
helper, so they cannot drift). Without it a thumbnail regenerated mid-triage keeps
painting the stale cached bitmap, because the queue's URL never changes. The value
is `"0"` until the picture has been processed.

**Scope validation.** `scope_id` must be an integer for `project` / `set` /
`character`; anything else is a **400** at the boundary on every route that takes a
scope, including `POST /dedup/scan` (which writes nothing on a rejected scope). For
`folder`, `%` and `_` are escaped rather than treated as wildcards, so a folder
scope always means the folder it names.

### `POST /dedup/counts`

Read-only despite the verb (a scope list does not fit a URL). Body:
`{ "policy": {…}, "scopes": [{ "scope_type": "set", "scope_id": "9" }] }`.

```jsonc
{
  "unresolved_groups": 128,                              // the sidebar badge
  "by_tier": { "exact": 96, "near": 30, "embedding": 2 },// INCLUDING disabled tiers
  "scopes": [{ "scope_type": "set", "scope_id": "9", "key": "set:9",
               "unresolved_groups": 4,
               "by_tier": { "exact": 3, "near": 1, "embedding": 0 } }],
  "policy": { … }, "scan": { … }
}
```

`by_tier` deliberately reports tiers that are switched off, so a tier switch can
be labelled with what enabling it would add. Each scope row carries its own
`by_tier` under the same rules: a scoped queue's tier menu and Auto-stack button
count what that scope holds, and always ask for their own scope. The top-level
figures stay vault-wide; they feed the sidebar badge. A non-global scope without
a `scope_id` is a **400**, and the `scopes` list is capped at **200** entries
(each costs one grouped `COUNT` query, which yields the total and the tier split
together) — over that is a **422**.

### `POST /dedup/scan`

Body: `{ "policy": {…}, "scope": { "scope_type": "project", "scope_id": "3" } }`.
Returns the scan progress row **immediately** — the queue is opened while the
scan runs. Hashes are cached (computed on import), so a scoped scan only reads and
compares them. Tier 1 lands in milliseconds; tier 2 groups appear as each
candidate bucket finishes, so poll `GET /dedup/groups` and watch
`scan.scanned_buckets` rather than waiting for `status: "complete"`.

### Verdict routes

All three take `{ "signature": "9f2c…", "batch_id": "…" }`; `POST
/dedup/verdicts/stack` additionally takes `cover_picture_id` and
`excluded_picture_ids`. An unknown signature, a cover outside the **resulting
stack**, or excluding down to fewer than two members is a **400**.

**`cover_picture_id` may be a folded stack's leader** (design B2), not only a
group member: a group frequently names one picture of an existing stack, the
queue renders that stack as a single unit whose face is its leader, and picking
the unit must not promote the matched member over the leader the user already
chose. The accepted set is the group's members **plus the full membership of
every stack the verdict folds in**: anything else, including the leader of a
stack this group does not touch, is still a 400.

**A locked-set member is a partial success, not a refusal (2026-07-30).** A frozen
picture can join neither the stack (its set's membership cannot change) nor the
metadata union (its labels cannot change), so a group straddling a locked-set
boundary has no legal *whole-group* stack. `POST /dedup/verdicts/stack` stacks the
members it may and reports the rest in `skipped`, rather than costing the user the
decision about the whole group:

```jsonc
"skipped": [ { "picture_id": 38025, "reason": "set_locked",
               "sets": [ { "id": 91, "name": "Evaluation Set" } ] } ]
```

Skipped ids also appear in `excluded_picture_ids` (the verdict records them as
exclusions so a rescan does not re-ask); `skipped` is what says the exclusion was
the server's rather than the user's. The cover moves onto a member that survived,
and `cover_picture_id` reports where it landed. **Only when fewer than two members
survive is it a 423**, and that detail names the pictures as well as the sets, so
a client can mark the exact thumbnails:
`{ code: "set_locked", action, sets: [{id, name}], picture_ids: [...] }`.

This path is the *stale-client* case. `GET /dedup/groups` already marks every
frozen candidate `stackable: false`, so in the normal flow the user never presses
Stack on one. The manual `POST /stacks` routes are unchanged and still refuse
whole-request with 423: they act on exactly the pictures the user named, so there
is no "rest of the group" to fall back to.

**`batch_id` is namespaced.** Omit it and the server mints its own `srv-…`;
supply one only to make several calls reverse as one undo, and then it must match
`cli-<4–76 chars of A-Z a-z 0-9 _ ->` (≤ 80). Any other shape — including a
`srv-…` id — is a **400**, so a client cannot mint what reads as a server batch
or graft its rows into an existing one.

| Route | Effect |
|---|---|
| `POST /dedup/verdicts/stack` | Stacks the included members behind the cover and applies the metadata union. |
| `POST /dedup/verdicts/keep-separate` | Records that the group is not duplicates. Changes **no** picture row. |
| `POST /dedup/verdicts/reopen` | Returns a decided group to the queue. Clearing a `stacked` verdict whose stack still stands **dissolves that stack** (restoring the recorded pre-verdict stack state, folded stacks included) and records one undoable `dedup.reopen` operation — the response's `batch_id` is its undo handle and `unstacked_picture_ids` names what moved. A picture-neutral clear (keep-separate, or a stack already dissolved by hand) records nothing and returns `batch_id: null`, so clients must gate any receipt/narration on `batch_id`, exactly as for keep-separate. The metadata union is never reverted here. |
| `POST /dedup/mixed-stacks/{stack_id}/split` | Splits the marked member(s) off a mixed stack. Send `picture_ids`, the ids the user marked on the row (they start from `stranded_picture_ids` and are the user's to adjust); omit it and the server uses the stranded set it computes at `threshold`, the same opening marking. Every id must be a **live member of the stack in the path** — a picture in another stack or in none is a `400`, and so is a soft-deleted member, whose `detail` names the Scrapheap rather than claiming the id is not a member. (Widened 2026-08-02, deliberately reversing the subset-of-stranded bound that security finding F7 added the day before; see `docs/design/mixed-stacks-and-stack-units.md` B7.) Records one undoable `dedup.split_stack` operation; `batch_id` is always present. |
| `POST /dedup/mixed-stacks/{stack_id}/unstack` | Dissolves a mixed stack entirely. Records one undoable `dedup.unstack` operation; `batch_id` is always present. |

**A locked picture set refuses the whole stack on every route that detaches a
member**: `POST /dedup/mixed-stacks/{id}/split`, `POST
/dedup/mixed-stacks/{id}/unstack` and `DELETE /stacks/{id}/members`, with the
same `423` and the same `{"code": "pictures_locked", "action", "sets",
"picture_ids"}` detail the picture-level guards use. Stacks are set-membership
atomic, and a locked set freezes a stack's siblings *through* the stack, so
detaching one severs a freeze the lock exists to hold: unguarded, unstack
followed by delete turned a hard `423` into a soft delete. It is the whole stack,
never the frozen member alone, which is the same rule
`docs/design/keep-cover-only.md` states. Mixed-stack rows carry `stackable` /
`blocked_by_sets` so the client can disable the action with a reason instead of
issuing it and reading an error.

### Mixed stacks (design D5/B5)

`GET /dedup/mixed-stacks?threshold=&offset=&limit=&include_kept=` lists live
stacks whose members do not form one connected cluster at *that* threshold,
**pass the queue's own slider value; the list is threshold-relative and the same
stack is mixed at 0.90 and cohesive at 0.65.** Rows are ranked
least-held-together first (stranded members desc, component count desc, weakest
edge asc) and carry `component_count`, `component_sizes`, `components`,
`largest_component_size`, `stranded_picture_ids`, `weakest_edge` (`null` when no
pair is close enough to be an edge at all), `unhashed_picture_ids` (members whose
`perceptual_hash` has not arrived: report as *not yet comparable*, never as a
mistake), `suggested_action` (`split` / `unstack`), `membership_fingerprint`,
`kept`, `leader_picture_id`, `leader_thumbnail_version`, and `stackable` /
`blocked_by_sets` (the same pair `GET /dedup/stacks/{stack_id}/members` reports,
rolled up over the whole stack: `false` means a locked picture set freezes a
member, so split and unstack will both answer `423`).

Each row also carries `member_edges`, one entry per member parallel to
`member_ids`, holding **two numbers that are not interchangeable**:
`strongest_edge` / `closest_picture_id` is thresholded, so it is `null` for a
stranded member by construction and is what the stranded verdict is made on;
`nearest_edge` / `nearest_picture_id` is unconditional, how close that member
really gets to its closest sibling whatever the threshold says. **Bind the
number a user sees to `nearest_edge`**, which is `null` only when there is
nothing comparable to measure against (the member is in `unhashed_picture_ids`,
or no other member is hashed), so a dash means *not comparable*, never *unlike
everything*. The envelope adds
`total`, `kept_total`, `live_stack_count` and `next_offset` (plain offset paging;
this list is tens of rows, not thousands).

`POST` / `DELETE /dedup/mixed-stacks/{stack_id}/keep` set and clear the durable
**Keep** dismissal. It is keyed on stack id **plus** `membership_fingerprint`, so
adding a member later re-raises the stack; `POST` is idempotent
(`created: false` when it was already kept) and `DELETE` clears every
fingerprint (`removed: N`). Keep changes no picture, so it is **not** an undoable
operation and returns no `batch_id`: `DELETE` is the way back, not `Ctrl+Z`.

Both actions return `{stack_id, split_picture_ids, remaining_picture_ids,
stack_dissolved, batch_id}`. **`stack_dissolved` is reported, not inferred**: a
split that would leave a stack of one frees the last member too and drops the
stack row, so a client must read the flag rather than assume the remainder still
exists. All five routes are OWNER_ONLY.

**Undoing a verdict also returns its group to the queue.** `POST
/operations/undo` and `POST /operations/batches/{batch_id}/undo` restore the
pictures (for a stack) *and* reopen the verdict — both kinds, since the
2026-07-30 owner override made keep-separate op-logged (`dedup.keep_separate`)
— so after an undo the group is back in `GET /dedup/groups` and back in the
sidebar count with no extra call; do not follow an undo with a `reopen`. Redo
re-decides it. A client gesture id shared across several verdicts (a bulk
multi-select, or a mixed stack + keep-separate gesture) reverses as one batch
undo, each verdict through its own listed operation. `reopen` remains the
explicit, non-undo way back from either verdict kind.

`stack` and `keep-separate` return the same shape (for keep-separate,
`stack_id` / `cover_picture_id` are null and `metadata_union` is empty).
`batch_id` is **always** populated on both — the client's `cli-…` gesture id
when one was sent, a server-minted `srv-…` otherwise — and is the
`POST /operations/batches/{batch_id}/undo` handle:

```jsonc
{ "signature": "9f2c…", "verdict": "stacked", "stack_id": 77,
  "cover_picture_id": 41, "picture_ids": [41, 42], "excluded_picture_ids": [],
  "batch_id": "a1b2…", "skipped": [],
  "metadata_union": { "tags_added": 3, "scores_lifted": 1,
                      "characters_pending": 0, "membership_changed": true,
                      "best_score": 5 } }
```

`metadata_union` is what the action receipt should say. Stacking **unions** tags,
project membership and set membership onto every member and lifts every member to
the highest score; nothing is overwritten and nothing is deleted.
`characters_pending` counts the members given the group's one person: on their
largest unnamed face, or pending until their faces are read.

> **The union is also a visibility change.** Adding an out-of-scope duplicate to a
> *shared* set means every live share token for that set now reaches it. That is
> the shipped stack-atomic membership model (ordinary `POST /stacks` does the
> same), but auto-stack applies it in bulk — worth saying out loud in the consent
> copy. See backend §22.9 accepted risk A1.

### `POST /dedup/auto-stack`

Body: `{ "scope": {…}, "dry_run": true, "batch_id": null, "limit": null, "skip_signatures": [] }`.
**Defaults to `dry_run: true`**, which returns the counts the consent dialog shows
and writes nothing. Send `dry_run: false` to apply. The dialog applies in pages of
`limit` groups under one `cli-` `batch_id` (one undo), passing earlier pages'
failed signatures in `skip_signatures` so a refused group is not picked again.
A page can report fewer than `limit` groups while more remain (a skipped group,
below, reports nothing), so the dialog stops at the first page that reports no
group it has not seen.

Dry run:

```jsonc
{ "batch_id": null, "dry_run": true, "groups": 1204, "pictures": 2611,
  "scope": { … }, "results": [],
  "dry_run_summary": {
    "groups": 1204,
    "groups_by_tier": { "exact": 1204, "near": 0, "embedding": 0 },
    "pictures": 2611,
    "covers_gaining_tags": 310,
    "covers_gaining_score": 88,
    "covers_gaining_metadata": 361   // the dialog's "covers gaining metadata" row
  } }
```

`dry_run_summary` is derived from the **same** snapshot as the top-level counts in
a single read, so the dialog's figures can never disagree with each other. The
union is not executed to produce them and nothing is written; a cover "gains" a
facet when some other member of its group carries something it does not. The
figures follow the run's order: a group the run will skip is not counted, and a
group applied under an earlier group's cover is measured against that cover
(both below).

**`pictures` is the distinct stack-expanded set the run would move** (design
B4), not the groups' member counts: a group that folds an existing stack in
reparents that stack's whole membership, and two groups can name members of the
same stack. It can therefore exceed the sum of the groups' `member_count`s.
The `covers_gaining_*` rows stay on the groups' own members, because the tag and
score union runs over exactly those.

Applied (including a partially applied run):

```jsonc
{ "batch_id": "a1b2…", "dry_run": false, "groups": 1203, "pictures": 2609,
  "scope": { … },
  "results":  [ { …verdict…, "outcome": "applied" } ],
  "failures": [ { "signature": "…", "outcome": "blocked", "status_code": 423,
                  "error": { "code": "set_locked", … } } ],
  "blocked": 1, "failed": 0 }
```

Only the **exact** tier is eligible; near and embedding groups always go through
the queue no matter how confident they look. Every group in the run shares one
`batch_id`, so N stacks reverse with a single `POST
/operations/batches/{batch_id}/undo`.

**Every group the run tries is accounted for under exactly one `outcome`** —
`applied`, `blocked` (a guard refused it, in practice a locked picture set at
423) or `failed` (it could not be resolved at all). One bad group never aborts
the run, and **the `batch_id` is returned even on a partially applied run**, so
work that did happen always comes back with its undo handle. Show `blocked`
groups to the user: they are still in the queue awaiting an individual decision.

A request plans its groups once and applies them in order. When stacking one
group folds every stack a later group spans into one, the later group has left
the queue, so the run skips it and reports it in neither `results` nor
`failures`. When an earlier group under the same `batch_id`, on this page or an
earlier one, stacked only part of a later group, so a member is still outside
that stack, the later group is applied with that stack's current leader as its
cover, and the cover the earlier group kept stays in front.

### Not in this API

There is **no deletion route** anywhere in v1.9. A stack is a grouping row plus a
cover pointer; dropping it restores the flat grid exactly. Any UI copy implying
files are removed would be wrong.

---

## 20. Folder-Structure API: read, commit, layout and moves

The contract for mapping a folder tree onto the library and keeping the two
in step: reading a tree (§20.1), committing the accepted mapping (§20.2), the
layout and the moves that follow it (§20.3), and reconciling moves made
outside PixlStash (§20.4). Backend design for all of it is
`docs/backend_architecture.md` §24.

### 20.1 Read

The two-minute pass behind the mapping screen (`MapTree`). It reads a folder tree
on disk and proposes **what each level is** — Project, Set, Person, Tag, or just a
folder. Backend design is `docs/backend_architecture.md` §24.1; the release plan is
`docs/plans/v1.11.0-existing-library.md` §4 Phase 2.

**Three rules the client must hold to.**

1. **It reads. It never writes.** No `Picture`, `Project`, `PictureSet`,
   `Character` or `Tag` row is created, and no file is opened for writing, moved
   or renamed. The result is a proposal the owner edits on the mapping screen and
   Phase 3 commits — or does not.
2. **A proposal without evidence does not exist.** Every `kind` a row carries
   comes with the `evidence` that produced it. A signal that cannot state its
   reason returns nothing rather than a guess, so `kind: null` with
   `evidence: []` is the normal answer for an ordinary folder name and must
   render as *"This one is…"*, never as a low-confidence pick.
3. **Narrowed is not decided.** Where the signals only rule things *out*, the row
   comes back with `kind: null` and two or more `candidates`. The UI offers those
   ("one of these: Project, Set") and the owner picks. Collapsing `candidates`
   to `candidates[0]` would invent a decision the backend deliberately refused to
   make.

#### The eight signals

All deterministic, all local, **no LLM** — a folder name is a string and `Mira`
could be a person, a project or a client.

| `signal` | Reads | Proposes | Scope |
|---|---|---|---|
| `cardinality` | how many distinct names a level has, over how many parents | `tag`, or *not* `tag` | one whole level |
| `sidecars` | a caption `.txt`/`.caption` beside every picture (case-insensitive) | `set` | one folder |
| `faces` | one identity across the folder's pictures, **sampled at 20** | `person` | one folder |
| `name_match` | the folder name against entities the vault already has | that entity's kind | one folder |
| `leaf` | pictures and no folders below; a date *with other words* strengthens it | `set` | one folder |
| `container` | the level below mostly reads as Sets, People or date buckets, and this folder holds few pictures itself | `project`; a bare year (`2009`) narrows to `project`/`set` | one folder, read off the level below |
| `capture_day` | EXIF capture dates from the same 20-picture sample | `set` | one folder |
| `batch_numbering` | most direct pictures named `<prefix><digits>` with one prefix (`IMG_0412`) | `set`, only where nothing else spoke | one folder |

Two `signal` values carry **evidence without a proposal**: `date_bucket` on a
folder whose whole name is a date (*"filed by date"* — Lightroom, phones and
Google Photos exports all file by capture day whether or not the pictures belong
together, so the row proposes nothing and the tooltip explains the blank) and
on a level mostly made of such folders (*"3 of 3 folders filed by date"*). So
`kind: null`, `candidates: []` may now arrive with non-empty `evidence`; render
the text, offer no pick.

`faces` is the only expensive one and the only sampled one:
**`sampled_per_folder` pictures per folder, never the whole folder**, which is
what makes this two minutes rather than an hour. The number is in the response
rather than hardcoded in the client, and the evidence string says what it was
(`"one face, 19 of 20"`). The full pass runs later as ordinary background work
and can only *add* people — it never revises a row the owner has accepted.

One more `signal` value, `level_vote`, can appear on a **level** proposal: it
means the level took its rows' answer as its own, and its `text` says the count
(`"31 of 149 folders read as Set"`).

#### `POST /api/v1/folder-structure/read`

Body `{"path": "/absolute/path/to/library"}`. Returns `{"task_id": "…"}` and
starts the read in the background. An optional `"match_existing": false`
turns the `name_match` signal off, for a read taken before the library it is
for exists (the Add-library dialog): otherwise the *active* library's People
and Sets would be proposed and their ids handed out as `match`.

`local_owner_only`: it takes a caller-supplied host path (§16.3 host-capability
tier). The blocklist (`validate_reference_folder_path`) runs on the
**realpath**, not on the string the caller sent — deliberately stricter than
`GET /filesystem/browse`, which checks the raw path only: browse lists one
level, this walks a subtree and decodes files out of it, so a symlink to a
restricted directory must not get through. `filesystem_roots` containment is the
same as browse's, and applies only when the owner has configured roots.

| Status | When |
|---|---|
| **400** | not absolute, resolves into a restricted system directory, or unusable as a path |
| **403** | outside the configured `filesystem_roots`, or Docker mode |
| **404** | the resolved path is not a directory |
| **409** | a read is already running — there is one at a time, and the screen only ever shows one |

**Starting a read discards the previous one.** There is a single slot, so once a
new `POST` succeeds the earlier `task_id` returns 404 from both the status and
the cancel route. A client holding a completed result should keep it rather than
expect to re-fetch it.

**No inference engine is not an error.** With no GPU task runner the read still
runs and the other signals still answer; only `faces` stays silent, so no
folder comes back as a Person. The result says which happened
(`face_signal_ran`) — without that field the same tree answers differently
depending on whether models had loaded, and neither the client nor the owner
could tell that from a library with nobody in it.

#### `GET /api/v1/folder-structure/read/status?task_id=…`

Polled per §11's task-id branch. `result` is `null` until the read has **settled**
(`completed`, `cancelled` or `failed`); a `failed` read carries `error` and a
`null` result.

```jsonc
{
  "task_id": "0f1c…",
  "status": "running",        // queued | running | completed | failed | cancelled
  "stage": "faces",           // walking | faces | done
  "processed": 149,           // folders whose face sample has been read
  "total": 352,               // folders that will get one; 0 until `walking` ends
  "progress": 42.3,           // percent, 0.0 while total is 0
  "error": null,              // set only when status is "failed"
  "result": null
}
```

`stage` is what the progress bar names — "the bar names what it is buying". There
are only two working stages: `walking` (the tree is being collected, and the
sidecar signal is counted from the same listing) and `faces`. The counters only
mean folders during `faces`; during `walking` `total` is `0` and `processed`
counts folders found so far, which is why the client must render `walking` as an
indeterminate bar rather than 0%.

#### The result

```jsonc
{
  "root": {"path": "/home/me/Generations", "name": "Generations",
           "picture_count": 28412},
  "sampled_per_folder": 20,
  "folder_count": 352,
  "picture_count": 28412,
  "truncated": false,           // true = the walk hit max_folders and stopped
  "max_folders": 20000,
  "unreadable_folders": 0,      // folders skipped because they could not be read
  "skipped_folders": {          // folders deliberately not walked
    "hidden": 0,                //   dot-folders: a vault's own caches
    "restricted": 0             //   below the root and on the system blocklist
  },
  "face_signal_ran": true,      // false = no inference engine; nobody is a Person
  "captions": [                 // caption-file conventions found beside the pictures
    {"suffix": ".txt", "kind": "tags", "files": 27_800, "folders": 340,
     "sample": "1girl, solo, red hair, looking at viewer"},
    {"suffix": "_caption.txt", "kind": "description", "files": 612, "folders": 4,
     "sample": "A woman with red hair stands by a window."}
  ],
  "levels": [ /* one per depth, ascending, level 1 = the root itself */ ]
}
```

**`captions`** is every text file that pairs with a picture by name, grouped by
the suffix after the picture's stem (`a.txt`, `a_tags.txt`, `a.jpg.caption`
beside `a.jpg` are the suffixes `.txt`, `_tags.txt`, `.jpg.caption`), most
files first. `kind` is the read's guess from a few sampled files (comma lists
read as `tags`, prose as `description`); `sample` is an excerpt so the owner
can check it without opening a file. Binary files, JSON and markup are never
offered, and only text extensions (`.txt`, `.caption`) are considered. The
owner confirms or corrects each row on the commit (§20.2, `captions`). Empty
when there are none.

Two fields the screen must not ignore, because both mean *this map is not the
whole library*:

- **`truncated: true`** — the tree was bigger than the walk's bound and the
  levels describe a prefix of it.
- **`unreadable_folders > 0`** — that many folders could not be opened
  (permissions, a broken mount) and are **absent from `levels` entirely**. A
  read that omits a subtree and presents itself as complete is worse than one
  that refuses.
- **`skipped_folders`** — folders deliberately not walked, as opposed to ones
  that failed. `hidden` counts dot-folders (a vault's own caches and sidecar
  directories); `restricted` counts directories on the system blocklist found
  *below* the root, because the walk re-checks the blocklist per directory
  rather than only on the path the caller named. Both are ordinary and neither
  needs to interrupt the screen, but they are counted rather than dropped in
  silence, for the same reason `unreadable_folders` is.

A **level**:

```jsonc
{
  "depth": 3,                   // 1 = the root folder itself
  "folder_count": 149,
  "direct_picture_count": 26734,  // pictures directly in these folders, NOT
                                  // recursive — summing recursive counts would
                                  // count a picture once per ancestor
  "proposal": {
    "kind": null,               // project|set|person|tag|folder|null
    // Names used once each rule Tag OUT and rule nothing in, so this level
    // comes back narrowed, never empty. `candidates: []` here would mean
    // something else entirely — see the shape table below.
    "candidates": ["project", "set", "person"],
    "match": null,
    "evidence": [{"signal": "cardinality",
                  "text": "149 names under 14 parents, used once each, so not labels"}]
  },
  "folders": [ /* every folder at this depth — see below */ ]
}
```

A level's `proposal` is the read *of the level as a whole*, which is what the
level header shows and what the digit keys 1–4/0 assign. It is the only place
`cardinality` can speak, because cardinality is a property of a level and not of
a folder. Level 1 is always the single root folder and never carries a
cardinality reading.

A **folder row**:

```jsonc
{
  "id": "3/57",                 // stable for the life of this read; the handle
                                // every per-row override addresses
  "parent_id": "2/4",           // null at level 1
  "depth": 3,
  "name": "mira",
  "relative_path": "2024 Shoots/mira",   // POSIX separators, relative to root
  "picture_count": 2914,        // recursive, this folder and everything under it
  "direct_picture_count": 118,  // files directly in it — what `faces` sampled from
  "child_count": 3,
  "proposal": {
    "kind": "person",
    "candidates": [],
    "match": {"entity_type": "character", "id": 41, "name": "Mira"},
    "evidence": [
      {"signal": "faces", "text": "one face, 19 of 20",
       "sampled": 20, "matched": 19},
      {"signal": "name_match", "text": "matches the person Mira"}
    ]
  }
}
```

**`relative_path`, never an absolute one.** The rows are for a screen, and the
absolute path is already in `root.path`; joining is the client's job. This keeps
a screenshot of the mapping screen from carrying the owner's home directory.

**`id` is `"<depth>/<walk-index>"` and belongs to one read.** The index is the
folder's position in the whole walk, **not within its level** — so a level's ids
are sparse and out of order, and `id`s must be treated as opaque strings rather
than sorted or indexed on. It is not a database id (nothing here is in the
database yet) and it is not stable across two reads of the same folder. Persist
an override against `relative_path`, never against `id`.

`match` is present only for `name_match`, and it is a **lookup, not an
inference**: `entity_type` is one of `project`, `set`, `character`, `tag`, and
`id` is that row's real primary key. When `match` is non-null the row's `kind` is
that entity's kind, and accepting the row should attach to the existing entity
rather than create a second one with the same name. **`tag` is the exception and
carries `id: null`** — a tag in this vault is a string on a picture, not a row of
its own (`Tag.tag`), so there is no id to hand back and the name *is* the handle.

Two ways `name_match` declines to hand back a `match`, and both are deliberate:

- **Two entities of the same kind share the name** (`PictureSet.name` is not
  unique, and a real vault has duplicates on day one). The `kind` is still known
  and is returned; `match` is `null` and the evidence says
  `"matches 2 existing sets"`. Returning whichever row the query happened to
  order first, under a field this section calls a real primary key, would send
  Phase 3's attach at an arbitrary set.
- **Two *kinds* of entity share the name** (a project *and* a person both called
  `Mira`). That is a narrowing, not a match: `kind: null`, `match: null`,
  `candidates: ["project", "person"]`, with the evidence saying so.

#### Evidence

`evidence` is an ordered list, strongest signal first, and every entry carries a
`signal` (the table above) and a display-ready `text`. Entries may carry extra
per-signal numbers — `sampled`/`matched` for `faces`, `pictures`/`with_sidecar`
for `sidecars`, `names`/`parents` for `cardinality` — and the client is free to
ignore them and render `text`. **`text` is the contract; the numbers are a
convenience.** New signals add new `signal` values, so treat an unrecognised one
as "render the text, offer no special affordance" rather than an error.

The three ways a proposal comes back, and all three are legitimate:

| Shape | Means | Screen |
|---|---|---|
| `kind` set, `evidence` non-empty | a signal answered | the row is filled, with its reason under it |
| `kind: null`, `candidates` 2+ | signals ruled things out, nothing in | "one of these: …" |
| `kind: null`, `candidates: []` | nothing proposed; `evidence` may still explain why (`date_bucket`) | "This one is… ▾" |

`kind: "folder"` — **"just a folder"** — is in the enum because the *owner* can
choose it on the mapping screen and Phase 3 will send it back. **No signal ever
proposes it**, because no signal can prove that a string means nothing. A row the
backend had nothing to say about comes back as `kind: null`, not as `"folder"`.

**The other four `kind` values are the layout's facets**, `Facet` in
`pixlstash/utils/library_layout.py` (v1.11 Phase 4a) — `project`, `person`,
`set`, `tag` — and the read sources them from that enum rather than spelling
them again, so the two cannot drift. `folder` is the one addition and is
deliberately not a facet: it is the *absence* of one. A client can treat a
`kind` other than `folder` as a facet name the layout will accept.

#### `DELETE /api/v1/folder-structure/read?task_id=…`

Asks a running read to stop. Returns `{"status": "cancelled"}`, or **404** if the
task-id is unknown (including an id evicted by a later read). A read that has
already settled is **not** cancelled and reports what it actually is —
`{"status": "completed"}` — rather than claiming a cancel the client cannot check.

Cancel stays live for the whole two minutes, per the release plan's risk table,
and a cancelled read keeps its partial `result` so the screen can still show what
was found. It takes effect **at the next folder boundary**, so a cancel issued
while a folder's face batch is in flight lands when that batch returns rather
than instantly.

#### Not in this API

- **No commit.** Nothing here writes. The accept path is §20.2.
- **No per-row re-read.** A single read answers the whole tree; there is no
  "re-run faces on this one folder" route.
- **No language reading of folder names.** Explicitly out (release plan §5): no
  LLM ships with PixlStash, and `name_match` is a string comparison against rows
  the vault already has, not a semantic one.

### 20.2 Commit

The accept path behind the `Preview` screen: takes the mapping the owner
confirmed over a §20.1 read and writes it. Backend design is
`docs/backend_architecture.md` §24.2; the release plan is
`docs/plans/v1.11.0-existing-library.md` §4 Phase 3.

**One rule the client must hold to, same as §20.1's first: it moves, renames and
copies zero files, in either commit mode.** `mode: "reference"` (the default)
registers the scanned root as an ordinary reference folder — the same
mechanism `POST /reference-folders` already ships, indexed in place. `mode:
"local_import"` (v1.11.x, the "Add a library" fix) instead imports the pictures
as ordinary MANAGED ones — no reference folder at all. Either way every
picture found is linked to the accepted projects, people, sets and tags by
writing database rows. Nothing on disk changes except the new thumbnail each
newly-indexed picture gets, exactly as any other import produces.

#### `POST /api/v1/folder-structure/commit`

```jsonc
{
  // Exactly ONE of these two identifies the read being committed.
  "task_id": "…",              // the settled read's task_id (§20.1)
  "read_result": { /* … */ },  // or the read's own result, from §20.1's status
  "label": "Generations",       // optional; defaults to the folder's own name
  "mode": "reference",          // "reference" (default) | "local_import"
  "captions": [                 // local_import only: one row per §20.1 caption pattern
    {"suffix": ".txt", "kind": "tags"},
    {"suffix": "_caption.txt", "kind": "description"},
    {"suffix": "_notes.txt", "kind": "ignore"}
  ],
  "assignments": [
    // One entry per folder the owner accepted as something. A folder left
    // "just a folder" or undecided is simply absent — there is nothing here
    // for it to do, and every picture under it is still indexed and
    // searchable (§20.1's "arrives ungrouped" case).
    {"relative_path": "2024 Shoots", "kind": "project"},
    {"relative_path": "2024 Shoots/mira", "kind": "person", "match_id": 41},
    {"relative_path": "Datasets/mira-lora-v3", "kind": "set"},
    {"relative_path": "final", "kind": "tag"}
  ]
}
```

**`read_result` exists because a read lives in one server process's memory and
processes end.** The desktop's first run reads the library folder while the GPU
runtime downloads and then restarts the backend onto that runtime, so by the
time the owner answers the mapping questions the task that produced the answer
is gone and `task_id` can only be `404 Task not found` — with the answer sitting
in the dialog. Sending the result back is the same information by another route.
Two consequences worth knowing: a supplied result reserves nothing, so it
carries none of the one-commit protection a task-identified read gets (the
caller holding the result owns that), and a body that names both or neither is a
`400`.

`relative_path` is the same handle §20.1's folder rows carry — POSIX-separated,
relative to the read's root, `""` for the root itself. `kind` is one of
`project`, `person`, `set`, `tag` (never `folder`: a row with nothing to do is
omitted, not sent as `folder`). `match_id` names an existing entity to attach
to, exactly as `name_match`'s `match.id` proposed or as the owner picked from
`candidates`; omitted, a new one is created named after the folder.

**A folder's nearest accepted ancestor of each exclusive kind wins** — a
picture is filed under the *closest* Project, Person or Set above it, not
every one along the path, mirroring `library_layout`'s first-match-wins
segments. Tags are the exception: every accepted Tag ancestor applies, because
a picture can carry more than one label.

Returns `{"task_id": "…"}` and starts the commit in the background.

`local_owner_only` (§16.3): the read already validated the host path once, and
this route is the write that follows from it.

| Status | When |
|---|---|
| **400** | an `assignments` row is malformed or names an unknown `kind` |
| **404** | `task_id` does not name a read this session holds |
| **409** | the named read has not settled yet, a commit is already running (against any read), the named read has **already been committed**, or the read's root path is already a reference folder that has completed a scan (backend §24.2 — the reuse-vs-refuse rule) |

#### `mode: "local_import"`

For the read's root when it IS the active library's own `image_root`, or a
folder inside it — the "Add a library" flow's "pictures" verdict, where the
folder a fresh vault was just created in already held loose files before the
owner ever pointed PixlStash at it. `label` is ignored in this mode: there is
no reference folder to name.

**Every picture the walk finds becomes an ordinary MANAGED picture** (relative
`file_path`, exactly as anything else imported into this library), not a
reference-folder one. Routing this case through `mode: "reference"` instead
would collide with the rule `POST /reference-folders` already enforces the
other direction — a reference folder may never equal or contain `image_root`
(a 409 naming the data folder and which way round the overlap is) — so the two stay two
modes, never one. Import is **idempotent by `file_path`**: a file already
indexed under this path (an overlapping earlier `local_import`, or an ordinary
import that reached it independently) is reused by id, never re-imported as a
second row — same spirit as `mode: "reference"`'s own "don't redo what already
happened" rule for a resumed commit (backend §24.2).

**`captions` says what each caption file beside the pictures is.** A picture
built by the import reads the files at the confirmed suffixes: a `tags` file
becomes its tags (and it is not queued for the tagger), a `description` file
its description, and an `ignore` pattern is never opened however tag-like its
content. **Absent and empty are different answers.** A request with no
`captions` key is a client that never asked (an older one), and the import
probes the known conventions as it always did (`_tags.txt`, `.caption`, a
content-sniffed `.txt`). `[]` is the owner having been asked with nothing to
confirm, and reads no caption file at all. The answer is recorded on the
durable commit record, so a commit resumed after a crash honours it. A row's
`suffix` must be a bare filename fragment and `kind` one of `tags`,
`description`, `ignore`, else `400`. `mode: "reference"` refuses the field
outright (`400`), `null` and `[]` included: a reference folder's sidecar
suffixes are its own `PATCH /reference-folders/{folder_id}` fields.

**The root must be inside `image_root` or the commit fails.** There is no
separate error status for this — the check runs inside the background commit,
same as every other commit-time refusal, and surfaces as `status: "failed"`
with `error` set once the client polls `GET .../commit/status` (see below),
not as a synchronous 4xx on the `POST`. A client offering `local_import` in its
UI should therefore only ever construct the request against the active
library's own folder — this is a server-side backstop, not something the
mapping screen is expected to let the owner trigger by hand against an
arbitrary path.

#### `GET /api/v1/folder-structure/commit/status?task_id=…`

Polled per §11's task-id branch, same shape as §20.1's read status:

```jsonc
{
  "task_id": "…",
  "status": "running",        // queued | running | completed | failed
  "stage": "indexing",        // registering | indexing | assigning | done
  "processed": 149,
  "total": 352,
  "progress": 42.3,
  "error": null,
  "result": null
}
```

**A commit is never `cancelled`.** In `mode: "reference"`, once the reference
folder is registered its scan runs to completion regardless of what the screen
does next — the in-place indexing this route starts is not something a
"Cancel and organise later" on a *later* screen can safely stop mid-write, and
it is also the whole reason the mapping screen stays reachable from the
sidebar afterwards: the scan and the mapping are two different steps, and
abandoning the second does not undo the first.

`DELETE /api/v1/folder-structure/commit?task_id=…&stop=abort|defer` stops one at
its next check, and the status then ends at `abandoned` or `deferred` with no
`result`. On a library's first import, `defer` ("Organise later") keeps the
pictures indexed so far and finishes the library before `deferred` is reported,
and `abort` gives the folder back. A deferred commit applied no mapping, so its
read can be committed again; an aborted one cannot (409).

`stage` progresses `registering` (creating the reference folder row) →
`indexing` → `assigning` (creating the accepted entities and linking pictures
— no filesystem work happens here at all) → `done`. In `mode: "reference"`,
`indexing` means waiting for the reference folder's first scan pass;
`processed`/`total` are pictures indexed so far, out of the read's own
`picture_count`. In `mode: "local_import"` there is no reference folder to
register, so `stage` goes straight from `registering` (the commit's initial
state, before its background thread has reported anything) to `indexing`,
where `processed`/`total` instead count files as `local_import_pictures`
resolves them — both the ones already indexed (an idempotent hit, counted
immediately) and the newly-imported ones (counted as each batch commits).

The result, once `status` is `completed`:

```jsonc
{
  "reference_folder_id": 7,     // null for mode: "local_import" — no ref folder
  "pictures_indexed": 28412,
  "projects_created": 12, "projects_matched": 1,
  "people_created": 114, "people_matched": 4,
  "sets_created": 31, "sets_matched": 0,
  "tags_created": 4,
  "skipped_locked_set_ids": []  // matched sets that are locked: nothing filed into them
}
```

#### Not in this API

- **No re-mapping an already-committed folder.** Accepting a mapping is
  one-shot and **enforced**, not merely a convention the client is trusted to
  follow: the read is marked committed the instant a commit for it starts
  (backend §24.2), and a second `POST` against the same `task_id` — whether the first
  commit is still running or long since `completed` — is refused with a
  **409**, never re-run. A commit that was deferred gives its read back; an aborted one does not. Changing what a folder means afterwards is ordinary
  entity editing (rename a project, move a picture between sets), not a
  second commit.
- **No placement of *future* pictures.** This writes the accepted mapping onto
  the pictures the read found; where a new picture goes on import is the
  layout, v1.11 Phase 4.

### 20.3 Layout & Move

How a library's folders are laid out, the one action the client offers over it,
and the one gesture that moves everything. Backend design is
`docs/backend_architecture.md` §24.4; the release plan is
`docs/plans/v1.11.0-existing-library.md` §4 Phase 4.

**Three rules the client must hold to.**

1. **A picture moves only when its folder stops being true.** Not whenever
   something about it changes. Adding a second project or a second person moves
   nothing, and the UI must not suggest otherwise — the copy that sits next to
   the layout builder is a table of what does and does not move, not a warning.
2. **Choosing a layout reorganises nothing.** Every path already in the library
   is what its assignments were read from, so every path is already true. A
   confirmation dialog saying "this will move your files" would be false, and
   `PATCH /server-config/layout` will not have moved one when it returns.
   *Offering* the Phase 4c migration afterwards is the correct shape, and it is
   a separate, previewed, explicitly-consented action — never a side effect of
   the PATCH.
3. **Drift is offered, never taken.** A picture whose folder is still true but is
   not what the layout would pick today is *not wrong*. `suggested_folder` is an
   offer the owner accepts; nothing in the product acts on it by itself. The
   Phase 4c migration is the one thing that does sweep a folder of the owner's
   own into the layout, and only because it is the owner acting, on the whole
   library at once, after a preview and with one undo: **the rule and the drift
   offer treat a folder of the owner's own as a permanent override; "Move them
   now" flattens it.**

#### The layout string

One field, `layout`, in the form `project/person,set`:

- `/` separates **segments** — one folder level each, in order.
- `,` separates a segment's **alternatives**; the first the picture has a value
  for wins.
- A segment nothing fills is **skipped**, not left as an empty folder, which is
  what keeps the tree two deep instead of five.
- Facets: `project`, `person`, `set`, `tag`. `person` is the user-facing word;
  `character` is the database's.

`null` or `""` means **no layout**, which is the default and the only state in
which nothing is ever placed or moved. `layout_unfiled` is the folder a picture
with nothing to file it by goes to — one safe path component, `Unassigned`
when null. It is deliberately not the library root: the root is where an unmigrated
flat library lives and those files must never move.

**Both PATCHes are patches, not puts.** A field you do not send keeps its stored
value, so sending `layout_unfiled` alone renames the unfiled folder and does not
turn the layout off. Send `layout: null` explicitly to turn it off. An unfiled
name that is not a single safe path component is `400`, and so is an
unparseable layout — checked independently, so a bad unfiled name is refused
even when there is no layout to parse beside it.

#### Routes

| Method | Path | Tier | Returns |
|---|---|---|---|
| `GET` | `/api/v1/server-config/layout` | `local_owner_only` | `{layout, layout_unfiled, default_layout}` for the library's own picture root |
| `PATCH` | `/api/v1/server-config/layout` | `local_owner_only` | the same, after recording. `400` with the reason if the layout cannot be read |
| `GET` | `/api/v1/server-config/captions` | `local_owner_only` | `{sync_tags, sync_descriptions, tagger_adds_to_captions, tags_suffix, description_suffix, default_tags_suffix, default_description_suffix}`: caption-file sync for the library's own picture root, the same four fields a reference folder carries. A kind that is off is not read on import (upload, zip, watch folders, local import, root scan). `tagger_adds_to_captions` runs the tagger on a picture that got tags from a file |
| `PATCH` | `/api/v1/server-config/captions` | `local_owner_only` | the same, after recording. A toggle sent as `null` is no change; an empty suffix clears it. `400` for a suffix that is not a bare filename fragment, or one suffix for both kinds. Turning a kind on asks for a root rescan, which reads existing caption files in and writes one beside every picture that has content but no file |
| `PATCH` | `/api/v1/reference-folders/{folder_id}` | `local_owner_only` | the folder, now carrying `layout` / `layout_unfiled`. The same two fields on the folder the owner indexed in place, and they are read back by `GET /reference-folders` too |
| `GET` | `/api/v1/pictures/{id}/layout` | `picture_scoped` | `{layout, current_folder, suggested_folder}` |
| `POST` | `/api/v1/pictures/layout/move-to-match` | `picture_scoped` | `{moved_count, moved_picture_ids, skipped, operation_id}` |
| `GET` | `/api/v1/server-config/layout/migration` | `local_owner_only` | what moving the whole library onto its layout would do. Moves nothing |
| `POST` | `/api/v1/server-config/layout/migration` | `local_owner_only` | one pass of that move: `{batch_id, moved_count, moved_picture_ids, examined, next_after_id, done, skipped, operation_id}` |

`GET /pictures/{id}/layout` answers `{"layout": null, "current_folder": null,
"suggested_folder": null}` — **not** a 404 — for a picture in a root with no
layout. A 404 there means the picture does not exist.

`suggested_folder` is `null` whenever there is nothing to offer, and the client
must treat all four cases the same way (no button): the root has no layout, the
picture is not in a laid-out root, its folder is one of the owner's own, or it
is already where the layout would put it.

#### `move-to-match`

Body `{"picture_ids": [int, ...]}`, at most 200 — the same cap as `POST /pictures/rotate`, because every id is a file operation on the owner's disk and the whole request is one transaction and one undo. A larger selection is `422`; send it in batches. Every picture that is already
where the layout would put it, or is in a folder of the owner's own, comes back
in `skipped` as `{"picture_id": int, "reason": str}` and is **left exactly where
it is**. Reasons the client may see: `already_matches`, `no_layout`,
`destination_taken`, `source_file_missing`, `source_is_symlink`,
`path_outside_root`, `destination_outside_root`.

The whole request is recorded as **one** `pictures.layout.move` operation, so
one Ctrl+Z puts every file back — `operation_id` names it. A folder the move
leaves empty is kept, never deleted.

#### The migration (Phase 4c)

The one operation in this release that deliberately moves everything, offered
whenever a layout is **set or changed** and never automatic, never on import.

> **It is not rule 1 and the UI must not describe it as one.** Under that rule a
> flat path parses against nothing, can never be false, and never moves — which
> is why an existing library needs no migration and why rule 2 is true. This is
> the owner asking for something else: *make it all match, now.*

`GET .../migration` **moves nothing** and is the consent screen:

```
{ "layout": "project/person,set",
  "picture_count": 4109, "folder_count": 312,
  "samples": [ {"picture_id": 12, "from": "0412.png", "to": "2024 Shoots/Mira/0412.png"} ],
  "collision_count": 3, "collisions": [ ... ],
  "cross_volume_count": 0,
  "skipped_counts": {"source_is_symlink": 1} }
```

**`skipped_counts` is a different shape from the `POST`'s `skipped`, on
purpose**, and the name says so: the preview answers `{reason: count}` because a
per-picture list over a whole library would be a listing of it, and the `POST`
answers `[{picture_id, reason}]` because a pass is 200 pictures and the client
may want to name them.

Every path is **relative to the library root**, never absolute. Three numbers
carry the whole consent and the client must show all three:

- `picture_count` / `folder_count` — *"4,109 pictures will move into 312
  folders"*, with `samples` under it. A picture the layout cannot place is in
  none of these and does not move: sweeping it into the unfiled folder would be
  movement for no gain, since it already contradicts nothing.
- `collision_count` — pictures rendering onto a path something already occupies.
  They are suffixed `-2`, `-3`… **The file already sitting there is never
  renamed and never overwritten**; what is suffixed is the file being moved,
  and its sidecars with it (a sidecar pairs with its picture by stem).
  Show the count and the `collisions` samples rather than hiding it, and never
  present it as a failure.
- `cross_volume_count` — pictures sitting across a mount point from where the
  layout would put them. **Those cannot be moved at all**: the destination is
  claimed with `os.link` and then `os.replace` (on Windows, `os.rename`), and
  each refuses to cross a device, so they are refused in the plan rather than attempted. They are also
  in `skipped_counts` as `destination_other_volume`, they are not in
  `picture_count`, and they stay exactly where they are. Non-zero is worth
  saying out loud before the run — it is the one case where "make it all match"
  cannot, and the owner may want to move the mount rather than the pictures.

`POST .../migration` runs **one pass**. Body `{"after_id": 0, "batch_id": null}`;
call it again with the `next_after_id` and the `batch_id` it returned until
`done` is `true`. That loop is the progress bar.

- **Omit `batch_id` on the first pass and echo it on every one after.** Every
  pass records its own `pictures.layout.move` operation, all under that one id,
  and a batch is a single undo unit — so **one undo puts every file back at the
  path it had**. A `batch_id` outside the `srv-layout-migration-` namespace is
  `400`; the check is on the value's shape, so what it guarantees is that a
  migration's passes cannot be grouped into some other gesture's undo unit, not
  that the id came from this server.
- **A pass that fails is finishable, not restartable.** The tree is left
  half-moved and wholly consistent; call again with the same cursor and id. A
  picture already where the layout wants it plans no move, so re-running is
  safe and re-moves nothing.
- **Every picture a pass planned is accounted for**, in `moved_picture_ids` or
  in `skipped`. A file that could not be moved after all — a name that appeared
  at the destination since the plan, a file locked on Windows — comes back as
  `move_failed` rather than vanishing from both lists while the pass reports a
  clean finish. Re-run to retry it.
- `skipped` uses §20.3's own vocabulary plus `destination_other_volume` and
  `move_failed`, both above.
- Only the library's **own** picture root is migrated. A reference folder's
  layout has no migration route; it would need its own consent naming that
  folder.

#### Events

A move — whether the owner asked for it, the rule decided it, or the migration
made it — broadcasts
`CHANGED_PICTURES` with `change_kind: "updated"` and
`fields: ["file_path", "pixels"]`. **`pixels` is not decoration.** The thumbnail
URL is derived from the file path and does not come back from
`GET /pictures/{id}/metadata`, so a client that re-reads metadata alone goes on
painting a thumbnail that is no longer at that address — the same marker an
in-place rotate raises, for the same reason.

There is no event for "a picture became due a layout check", and there should
not be: the check is debounced by design, almost always decides nothing, and a
client that drew a spinner for it would be drawing one for every membership edit
in the product.

### 20.4 Move Reconciliation

The mirror of §20.3: that surface moves a file when an assignment change makes
its folder untrue; this one reads a file the owner already moved outside
PixlStash and says whether an assignment should change to match. Backend
design is `docs/backend_architecture.md` §24.5; the release plan is
`docs/plans/v1.11.0-existing-library.md` §4 Phase 5.

#### Routes

All three `owner_only`, vault-wide like `/operations` — none of it is
boundable to a single resource-scoped grant.

| Method | Path | Body | Returns |
|---|---|---|---|
| `GET` | `/api/v1/moves/pending` | — | `{unambiguous, ambiguous, off_layout}` |
| `POST` | `/api/v1/moves/apply` | `{"review_ids": [int, ...]}` | `{applied_picture_ids, skipped_review_ids, skipped_moves}` |
| `POST` | `/api/v1/moves/dismiss` | `{"review_ids": [int, ...]}` | `{dismissed_review_ids}` |

Each item in a bucket:

```jsonc
{
  "review_id": 42,
  "picture_id": 1001,
  "old_path": "/library/refs/2024 Shoots/mira.png",
  "new_path": "/library/refs/Client · Nordvik/mira.png",
  "removals": [{"facet": "project", "name": "2024 Shoots"}],
  "additions": [{"facet": "project", "name": "Client · Nordvik"}],
  // ambiguous bucket only — the picture's own current names for each facet a
  // removal is ambiguous about, i.e. why leaving one folder does not say
  // which the owner meant:
  "current": {"project": ["2024 Shoots", "Client · Nordvik"]}
}
```

`facet` is one of `"project"` \| `"set"` \| `"person"` — the same three
`Facet` values §20.3's layout builder uses, minus `"tag"` (deliberately
unreconciled; `docs/backend_architecture.md` §24.5).

**Four contract points the client must hold to.**

1. **There is no cache to invalidate, on either side.** Every `GET` is
   reclassified live against current assignments and the current layout —
   the same "Look again" shape as `GET /insights` (§21). A row that no longer
   implies anything is quietly dropped rather than returned; the client
   should not expect a `review_id` it saw once to still be there.
2. **`apply` recomputes fresh too, never trusting an earlier `GET`.** Passing
   every currently-unambiguous `review_id` is how the client requests "apply
   the whole bucket" — it is not submitting a decision the server already
   made, it is asking the server to decide again, right now, and act. A
   picture whose memberships changed in the gap is applied against what is
   true at that moment, which may differ from what the `GET` said.
3. **A single `review_id` sent to `apply` is how an ambiguous row is
   resolved** — the ambiguity gate only blocks the *bulk* "apply every
   unambiguous row" action, never a caller naming one row explicitly.
   `dismiss` on the same id ("Keep both") changes nothing and only clears the
   queue. The resolve button's own label is derived client-side from `current`
   and `removals`, not sent by the server — see
   `docs/frontend_architecture.md` §13.5 for why it must name the destination
   rather than a generic verb.
4. **Every row sent is cleared, and the response says what it could not
   do.** Every `review_id` the caller sent is cleared once acted on, whether
   or not anything changed. `skipped_moves` holds one
   `{"review_id": int, "reasons": [str, ...]}` entry per row with a change
   that could not be made. Each reason is one sentence meant for the owner,
   such as `Person "Mira" was not added: no face was found in the picture.`
   A change is refused when the name it needs matches no entity or more than
   one, the picture has no face left for the person it adds or is already
   waiting for another person, the folder names a tag, or the picture is in
   the Scrapheap. A row with a refused name or tag, or one that changes a
   locked set (backend §24.5), changes nothing at all and says so.
   `skipped_review_ids` lists the same ids, for clients that read only the
   ids. **The two lists can overlap:** a row whose other changes were made
   also has its picture in `applied_picture_ids`. The
   client must not read an empty `applied_picture_ids` as "nothing was asked
   for", nor a non-empty one as "everything worked", without also reading
   `skipped_moves`.

**`off_layout` carries no decision.** Every item in it already has its path
followed (the scan already updated `Picture.file_path`); the bucket exists so
the client can say so, not so the client can act on it. Both endpoints accept
any `review_id` and clear the row either way, so applying or dismissing an
`off_layout` one is never an error — but it is not guaranteed to be a pure
no-op, because `apply` reclassifies fresh (contract point 2, above): if a
matching entity was created in the gap between the `GET` and the click, the
row may no longer be `off_layout` by the time `apply` acts on it, and it is
applied against what is true then. The client's own `off_layout` bucket
carries no button for this reason — the row is not offered as something to
apply, only as something to dismiss along with the rest of the queue, and it
never persists past `RETENTION_S` regardless (backend §24.5).

#### Events

`external_moves_pending` (§8) is the only event on this surface, and it
carries no picture ids or counts — see the table entry above. There is no
"reconciled" event: applying and dismissing are both client-initiated `POST`s
the caller already has the result of, and `CHANGED_PICTURES` (with
`change_kind: "updated"`) is emitted separately for the pictures an `apply`
actually changed, the same envelope every other membership write uses.

---

## 21. About your library

### `GET /insights`

Read-only findings over the library. One request, computed live — there is no
cache, no rebuild route and nothing to poll, so the screen's "Look again"
button is this same GET. `owner_only`.

```jsonc
{
  "total_pictures": 12000,
  "folder_pictures": 12000,   // how many sit in a folder read in place; the
  "folders": 200,             // rest are vault-managed and have no folder name
  "findings": [ /* … */ ]
}
```

Each finding:

```jsonc
{
  "id": "unsorted_pile",      // stable key for the CHECK, not for the row
  "state": "todo",            // "todo" | "clear"
  "title": "900 pictures are in _unsorted and nowhere else",
  "evidence": "…the counts the finding was read off…",
  "action": {                 // null when there is nothing to open
    "label": "Sort them",
    "note": "rapid triage",   // what the button opens, shown under it
    "kind": "unassigned_in_folder",
    "path": "/home/me/library/_unsorted",
    "folder_label": "_unsorted"
  }
}
```

**Two contract points the frontend depends on.**

1. **A check that found nothing still returns a row**, with `state: "clear"`,
   its evidence, and `action: null`. The client must render it rather than
   filter it out: a screen where every row is a complaint reads as a nag, and a
   check that vanishes when it passes cannot be trusted when it fires. The
   client picks the glyph from `id`, so a reworded finding keeps its icon.
2. **`action` is passed through untouched.** The client must not re-derive the
   path or the kind — the folder the evidence counted is the folder the tool
   opens on, and rewriting is where the two get to disagree.

`kind` is a closed vocabulary, and each value maps to something that already
exists in the client:

| `kind` | Opens |
|---|---|
| `unassigned_in_folder` | `/character/UNASSIGNED?path=<path>` |
| `unassigned_with_face` | `/character/UNASSIGNED?face=with_face` |
| `duplicates_in_folder` | `/duplicates?scope=folder&scope_id=<path>` (the queue's existing folder scope) |
| `duplicates` | `/duplicates`, unscoped |
| `settings` | the settings dialog on the `tab` pane — a dialog, not a route, so App.vue handles this one |

**None of these is the obvious destination, and the reason is always the same
one: a finding counts what its own button can show.** A number the owner cannot
reach reads as the feature being broken, so where the two disagreed the *check*
was changed to match the destination, not the other way round.

* `unassigned_with_face` carries the face facet because unassigned alone is
  mostly pictures with no face in them. Unassigned means no face here is named;
  `with_face` means there is one. The pair is the counted set exactly — and
  both sides exclude `face.face_index = -1`, the sentinel row the extractor
  writes for a picture it found **no** face in. Reading that row as an unnamed
  face made the finding fire on most of a scanned library and open an empty
  grid.
* `duplicates_in_folder` for a two-folder overlap scopes to the pair's **common
  ancestor**, never to one of the two folders. Tier 1 is
  `GROUP BY pixel_sha, size_bytes HAVING count(*) > 1` with the scope predicate
  applied *inside* the aggregate, so a scope holding one copy of each shared
  file sees count 1 and the queue comes back empty. The queue's folder scope is
  a sub-tree prefix match, so the ancestor holds both copies. The server sends
  the unscoped `duplicates` instead when that ancestor would not narrow
  anything — a filesystem root, a relative path, or a sub-tree holding more
  than `SCOPE_MAX_WIDENING` times the two folders' own pictures. Two unrelated
  trees under one home directory are *siblings*, structurally identical to two
  folders inside a library, so only the size test separates them.

**Counts are in ROWS, not pictures.** Every grid request the app makes carries
`fields=grid`, which the listing route maps to `stack_leaders_only`: a stack of
eight is one row. A finding counting pictures states a number its own button
cannot produce.

### `?path=` and `?face=` — the two facets a finding opens on

A reference folder has a route of its own (`/ref-folder/:id`). The folder an insight points at has
no id of any kind, so it travels as **`?path=<absolute folder>`** on any grid
route (`useViewStore.parseFolderPath`), resolving to the same `{pathPrefix}`
payload the sidebar emits and therefore to the listing API's existing
`file_path_prefix` query param. On a folder route the sidebar owns the payload,
so the route never applies it directly — but it does ride along there, because
it is also how the sidebar's own subfolder selection stays in the URL: a
subfolder click carries an `rfId` and so takes the ref-folder branch, which
pushes `/ref-folder/:id?path=<folder under it>`, and the sidebar restores the
subfolder from the query once the folder listing is in. **There the path is
relative to the folder the id names**, since the id already says where that
folder is and spelling it out only put the owner's folder tree in the address
bar (#1206 item 9); a folder root pushes no query. An absolute `?path=` is
still read, which is what a link shared before that carries and the only shape
available on `/`. **Either shape must name somewhere INSIDE the folder**: a
`?path=` that climbs out — an absolute one under another folder, or either
shape carrying a `.` or `..` segment — selects the folder root instead, the
same refusal an out-of-tree absolute path has always got.

**A `?path=` ending in `/**` takes the folder and every folder below it**
(`PredicateFilter.file_path_prefix_predicates`, `SUBTREE_SUFFIX`), on every
route that reads `file_path_prefix`. Without it a folder filter shows only the
folder's own files. The Media sidebar's Folders tree sends it for a plain
folder (#3830): the path is relative to the library root, as library pictures
are stored, and the row's count covers the whole sub-tree. Both separators
match between levels, for rows older code wrote with `\`.

**`?face=with_face|without_face`** is the face facet, additive like
`?stack_state=` — an absent or unrecognised value leaves
`useFilterStore.faceBboxFilter` alone.

Reading both on every grid route rather than only on `/` is what makes
`/character/UNASSIGNED?path=…` and `/character/UNASSIGNED?face=with_face`
expressible at all.

**Two backend changes were needed for this, both small and both in
`Picture.find_unassigned`:**

1. It now accepts `file_path_prefix` and passes it to the shared
   `PredicateFilter`. It did not before, so
   `character_id=UNASSIGNED&file_path_prefix=…` silently answered with every
   unassigned picture in the library.
2. Its `stack_leaders_only` branch now treats a folder scope the way it already
   treated a project scope. The fast path represents a stack by its **global**
   `stack_position == 0` member; under a folder filter that member can be
   outside the scope, and the whole stack fell out of a grid whose own pictures
   were right there. The narrowed collapse reuses
   `PredicateFilter(file_path_prefix=…).file_path_prefix_predicates()` — the
   clauses are compiled once and handed to `Picture.stack_leader_filter`, which
   ranks the in-scope members and takes the best one, because two spellings of
   "in this folder" is how the leader and the members get to disagree.

### Not in this API

There is **no write anywhere on this surface**, no work queued and no file
touched. Any UI copy implying otherwise would be wrong.

---

## 22. Text in Pictures

Text read out of a picture is its own data: never `description`, never tags.

| Route | Purpose | Response |
|---|---|---|
| `GET /pictures/search` | every search also matches the text | each row gains `text_match: bool`, true when every query word appears in the picture's text |
| `GET /pictures/{id}/text?query=` | the Text tab and the word boxes | `{ state: "none" \| "pending" \| "read", lines: [[{ text, box: [x, y, w, h], matched }]] }` |
| `POST /pictures/{id}/text/read` | *Read again*; the stored text is kept until the new read succeeds | `{ state: "pending", lines: [] }` |

- `box` is in fractions of the picture **as displayed** (EXIF orientation applied), so the overlay draws it without knowing the pixel size.
- `matched` is computed server-side with the rule search uses (`database.ocr_word_matches`: no edits under five letters, one under nine, two beyond, never on the first letter), so the Text tab and the result pill never disagree about "C0FFEE" matching "coffee". Words are marked only when the whole query matched the picture (every word), the same test that sets `text_match`. Omit `query` when no search is active.
- `pending` means the picture is not in the scrapheap, its `text_score` qualifies and it has not been read yet; `none` covers both "not worth reading" and "read, nothing found".
- A finished read emits `pictures_changed` with `fields: ["ocr_text"]`. The field affects no sort or filter, so the grid ignores it; the open lightbox refetches.
- Ranking: a text match adds `OCR_TEXT_MATCH_WEIGHT` (0.35) to the combined score and nothing otherwise, so a page of words gains nothing on a search its words do not answer. Matching: a row is returned only when it answers the query, that is when its CLIP cosine, SBERT cosine or tag match reaches that signal's floor in `database.SEARCH_MATCH_FLOORS`, or its text matches; a text match alone keeps a picture. No floor on the combined score can do this, because a tagged and captioned picture scores more for nonsense than an untagged picture does for a true visual match. The route's `threshold` (default 0) is a further floor on the combined score; the SPA sends none. `text_match` is computed only for the rows a search returns. `tests/test_ocr_text.py` holds the queries that must not match known text-heavy pictures.
- Tag match: the query is split on whitespace, as the tags are, and on commas, semicolons and slashes (also their Arabic, ideographic and full-width forms), and the punctuation around each word is trimmed; each word is then compared with each whole tag. So a tag with a hyphen, an apostrophe or an emoji ("x-ray", "it's") is found by typing it as it is written, "cat," still finds "cat", and "woman,beach" or "woman/beach" is two words.
- The result pill's *All · In text* switch filters on `text_match` client-side; nothing is refetched and nothing is remembered.
- Description and prompt words: a description (`database.description_text_match`) or a prompt (`database.prompt_text_match`, on `comfyui_positive_prompt`) that holds every significant query word as a whole word counts as a text match does in the ranking and matching above. It adds the same `OCR_TEXT_MATCH_WEIGHT`, once however many of the texts match, and alone keeps a picture. Each text must hold all the words itself. The text embedding alone misses a word that does not carry the meaning, and reads only the first 256 tokens: the names, the description, then the prompt. A pending-caption sentinel never matches, and neither does a query of only stopwords or words of two letters or fewer. A prompt is matched without its LoRA tags and `embedding:` references, which are file names; the negative prompt is not stored, so it never matches. Whole words means exact words after case folding, with `_` read as a space: "lion" does not find a description that says "lions", and "cafe" does not find "café" (no stemming, no accent folding), but "hair" finds "long_hair". A token with `strip_metadata` may not read the prompt, so its searches do not match prompt words (`match_prompts`). `text_match` and the *In text* switch stay about the picture's read text only.

---

*When a change needs documenting, edit the section that covers its subsystem, adding a numbered subsection there, and to the Table of Contents, if it needs one. Never add a new `##` section named for a feature, a release or a phase.*


## 23. The Studio

Every route is under `/api/v1/studio/` and `OWNER_ONLY` (#2819). The client
never composes a prompt: it asks the scene for one.

| Step | Call | Notes |
|---|---|---|
| List | `GET /studio/overview?project_id=` | id, `none`, or absent for any project; a person carries `headshot_ids` (≤4), `body_ids` (≤2) and `picture_count` for their card (`studio.sheet_tile`: thumbnail first, a drawn sheet's panels next, then framing from the face box); every item carries `project_ids`, every project it is in (a scene's one or none); an outfit's, location's or prop's `picture_ids` are its stills in angle order, then its videos, and `video_ids` names those videos, which the camera band leaves out |
| Make, change | `POST /studio/scenes`, `PATCH /studio/scenes/{id}` | `cast` and `props` are replaced whole; a prop's `held_by` must be in the cast (422) |
| Shot | `POST /studio/scenes/{id}/shot` | `{kind, from_picture_id?, max_references, picture_tag?, composition?, grounded?}` → `{prompt, negative, references, loras, composition}` |
| Run | `POST /workflows/run` | `inputs` filled in order from `references`, one per non-fixed picture input the pre-flight names |
| Follow | `POST /studio/scenes/{id}/runs` | the run keys the run answered with |
| Read | `GET /studio/scenes/{id}` | files ended runs as `takes`; `ended` says `completed`, `failed` or `lost` |
| 3D figures | `GET /studio/figures`, `POST /studio/figures/install` (loopback owner), `POST /studio/scenes/{id}/figure-shoot` → `{job_id}`, `GET /studio/figure-shoots/{job_id}` | when the picked still workflow is the built-in *Qwen-Image 2.1 3D Figures Scene*: the server runs the whole chain (`pixlstash/studio_figures/`) and files the one finished picture as a take; the client polls the job's `state`, `step`, `notes` and reloads the scene when it ends. 409 until installed or while a shoot runs; 422 names what the scene lacks |
| Items | `PUT`/`DELETE /studio/items/{set_id}` | a set as an outfit, location or prop; the sheet dialog calls `PUT` for each set it makes |
| Favourites | `PUT /studio/favourites` | `{kind, item_id, favourite}` |
| New location | `POST /character-sheets/prompt` (`kind: location`, `single: true`), run *MiniMax H3 Image T2I* (`hold`, four), then More angles from the chosen one; *Use* creates the set | the client orders the runs and makes the set; the server writes the wide prompt from the place, which the owner sees read-only and changes through the place before a draw or a redraw of the four |
| Embellish | `GET /workflows/{id}/export` of *Krea 2 Scene*, else *Qwen-Image 2.1 Sheet*, for its text encoder loader, then `POST /item-sheets/prompt/embellish` `{loader, prompt}` → `{prompt}` | offered only when the loader's `type` names a chat-LLM encoder; the server runs it through ComfyUI's Generate Text (`services/prompt_llm.py`), 409 when it cannot. The request carries an `ask_id`; while it waits the button reads *Abort*, which sends `POST /item-sheets/prompt/embellish/{ask_id}/stop` to take the prompt off ComfyUI's queue or interrupt it, and the request then answers 409 |
| More angles | `POST /item-sheets/shots/prompt` (1-4 shots; `last_picture` for two pictures, run on *…First and Last* with `ends_on_picture` on the frames call), run *MiniMax H3 Location Shots* with its duration (the `value` of the node titled *duration*, from `GET /workflows/{id}/form-inputs`) set to the prompt's `seconds`, `POST /item-sheets/shots`, run *MiniMax H3 Restore a Frame* per frame (`hold`), `POST /item-sheets/shots/check` | the client orders the runs; the server writes the prompt, finds the frames and checks the views |
| More angles, Qwen-Image 2.1 | `POST /item-sheets/turns` (`sides`: `left`, `right` or both; no timeout, the first call reads the camera), then run *Qwen-Image 2.1 Location Turn* (`hold`) on each turned picture it imported | the server turns the picture; the client runs the outpaints, keeps the views and sends the turned pictures to the Scrapheap |
