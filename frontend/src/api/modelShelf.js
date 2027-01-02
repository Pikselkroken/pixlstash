// Model shelf resource - /adapters and /checkpoints.
//
// Two route blocks, one table (see `pixlstash/routes/model_shelf.py`). They
// converge on the same query filtered by `file_kind`; the blocks stay apart
// because their addressing differs. Three consequences the caller must honour:
//
//   * `attachments` come back ON THE LIST as well as on the detail, so the
//     shelf never fetches them a row at a time.
//   * `file_kind='unknown'` is first-class. It is in neither list by default
//     and surfaces here under `listAdapters({ fileKind: "unknown" })`.
//     `/checkpoints` never returns one, and asking it for one is a 400.
//   * A null `base_model` is explicit, not absent: `UNASSIGNED` selects the
//     rows that record none, exactly as the project filter spells it.

import { apiClient } from "../utils/apiClient";
import { unwrap } from "../utils/unwrap";

/** The sentinel the API uses for "records no base model". */
export const BASE_MODEL_UNASSIGNED = "UNASSIGNED";

/**
 * List adapters (or the unclassified files) on the shelf.
 *
 * @param {Object} [options]
 * @param {string} [options.fileKind="adapter"] - `adapter`, `unknown`, `vae`,
 *   `text_encoder`, `controlnet`, `upscaler` or `engine`. Checkpoints have their own route; anything
 *   else is a 400.
 * @param {string} [options.baseModel] - exact match, or `UNASSIGNED` for the
 *   rows that record none. Omit for all.
 * @param {string} [options.kind] - adapter algorithm, e.g. `lora` or `lokr`.
 * @param {string} [options.q] - substring of name, filename or trigger words.
 * @param {number} [options.characterId] - only adapters attached to this
 *   character. Not enforced here: the server rejects both filters at once with
 *   a 400, and duplicating that rule in the client would be a second place for
 *   it to drift from.
 * @param {number} [options.setId] - only adapters attached to this picture set.
 * @returns {Promise<Array<Object>>} the `adapters` array of the response body.
 */
export async function listAdapters({
  fileKind,
  baseModel,
  kind,
  q,
  characterId,
  setId,
} = {}) {
  const params = {};
  if (fileKind) params.file_kind = fileKind;
  if (baseModel) params.base_model = baseModel;
  if (kind) params.kind = kind;
  if (q) params.q = q;
  // Ids are compared to null, not truth-tested: the filters are meaningful for
  // any real id and a `0` would silently fall through a truthy check.
  if (characterId !== undefined && characterId !== null) {
    params.character_id = characterId;
  }
  if (setId !== undefined && setId !== null) params.set_id = setId;
  const body = await unwrap(apiClient.get("/adapters", { params }));
  return Array.isArray(body?.adapters) ? body.adapters : [];
}

/**
 * List checkpoints on the shelf.
 *
 * `sha256` is null until `MissingCheckpointHashFinder` has read the file, so
 * `id` is the identifier to hold on to for these rows.
 *
 * @param {Object} [options]
 * @param {string} [options.baseModel] - exact match, or `UNASSIGNED`.
 * @param {string} [options.q] - substring of the display name or filename.
 * @returns {Promise<Array<Object>>} the `checkpoints` array of the body.
 */
export async function listCheckpoints({ baseModel, q } = {}) {
  const params = {};
  if (baseModel) params.base_model = baseModel;
  if (q) params.q = q;
  const body = await unwrap(apiClient.get("/checkpoints", { params }));
  return Array.isArray(body?.checkpoints) ? body.checkpoints : [];
}

/**
 * Completion targets for the free-text `base_model` field.
 *
 * Both halves in one flat sorted list: the labels the server ships (so the
 * field completes on a fresh install, where nothing has been recorded yet) and
 * every distinct string this machine already records that folds to none of
 * them. The whole list, not a per-keystroke query - it is a few dozen strings
 * and the field filters it as the user types.
 *
 * @returns {Promise<Array<string>>} the `base_models` array of the body.
 */
export async function listBaseModelCompletions() {
  const body = await unwrap(apiClient.get("/models/base-models"));
  return Array.isArray(body?.base_models) ? body.base_models : [];
}

/**
 * Write curated columns onto one or more models.
 *
 * Four of the shelf's verbs land here - Rename, Set base model, Set kind, Set
 * trigger words - because they all write one column and differ in nothing else. **Only the
 * keys present in `changes` are sent**, so setting a base model across a
 * selection cannot blank the names in it, and an explicit `null` is a *clear*
 * rather than "leave it alone".
 *
 * @param {Array<number>} ids - hub `model.id` values. Ids rather than hashes:
 *   an unhashed 24 GB checkpoint has no hash to be addressed by.
 * @param {Object} changes - any of `display_name` (one id, or members of one
 *   stack, which names the whole stack), `base_model`, `kind`, `file_kind`,
 *   `capabilities`, `trigger_words`. `capabilities` is the
 *   COMPLETE feature set for every id sent, so `[]` clears it; the server
 *   replaces rather than merges, or there would be no way to take one off.
 *   `trigger_words` is the complete list too, and its `[]` is an answer ("needs
 *   none") where `null` is "not set".
 * @returns {Promise<{updated: Array<number>, fields: Array<string>}>}
 */
export async function editModels(ids, changes) {
  return unwrap(apiClient.patch("/models", { ids, ...changes }));
}

/**
 * Set which characters and sets use one adapter.
 *
 * **This REPLACES the adapter's whole attachment set**, so a caller adding one
 * entity has to send the ones already there with it. That is why Assign is N
 * calls rather than one: the route is per-adapter by design, because the hash
 * is what an imported file arrives with and an id is not.
 *
 * @param {string} sha256 - the adapter's interop hash. A checkpoint 400s here,
 *   and a row the hash worker has not reached yet has none to address.
 * @param {Array<{entity_type: string, entity_id: number}>} attachments - the
 *   complete set. Empty detaches from everything. Send ONLY these two keys: the
 *   request model forbids extras, while the response model allows them, so
 *   echoing a row's `attachments` back verbatim would start failing the day the
 *   server adds a field to the response.
 * @returns {Promise<{sha256: string, attachments: Array<Object>}>}
 */
export async function setAdapterAttachments(sha256, attachments) {
  return unwrap(
    apiClient.put(
      `/adapters/${encodeURIComponent(sha256)}/attachments`,
      attachments.map((att) => ({
        entity_type: att.entity_type,
        entity_id: att.entity_id,
      })),
    ),
  );
}

// The server spends up to 90 s on one lookup (`CIVITAI_BUDGET_SECONDS`) and
// finishes the question it is on, so the client's usual 60 s would report a slow
// lookup as failed while the server is still filling models in.
const LOOKUP_TIMEOUT_MS = 120_000;

/**
 * Fill empty base models from Civitai, by each file's SHA-256 (#1517).
 *
 * The shelf's one outbound verb, so its caller confirms first. The server asks
 * only about adapters and checkpoints with no base model and no ruling from
 * the owner, and answers with a receipt rather than failing on the rest.
 *
 * @param {Array<number>} ids - hub `model.id` values, at most 100.
 * @returns {Promise<{filled: Array<{id: number, base_model: string}>,
 *   not_found: Array<number>, skipped: Array<{id: number, reason: string}>,
 *   not_asked: Array<number>}>}
 */
export async function lookupBaseModelsOnline(ids) {
  return unwrap(
    apiClient.post(
      "/models/base-model-lookup",
      { ids },
      { timeout: LOOKUP_TIMEOUT_MS },
    ),
  );
}

/**
 * Forget models whose files are gone.
 *
 * The one shelf call that destroys curation, so its caller confirms first. The
 * server gates on each row's state rather than on the caller: anything with a
 * `present` or `unreachable` copy comes back under `refused` with a reason
 * instead of failing the call, which is what the receipt reports.
 *
 * @param {Array<number>} ids - hub `model.id` values.
 * @returns {Promise<{forgotten: Array<number>, refused: Array<Object>}>}
 */
export async function forgetModels(ids) {
  return unwrap(apiClient.post("/models/forget", { ids }));
}

/**
 * What deleting these models would leave behind: the VAEs and text encoders
 * nothing else would use (`orphaned`), the ones a kept model still uses
 * (`shared`), the ones a same-named file makes impossible to tell (`unknown`),
 * the deleted support files a kept model still runs with (`in_use`), and the
 * ids no recipe names at all (`no_evidence`). Read from the recipes the hub
 * has seen; changes nothing.
 *
 * @param {Array<number>} ids - hub `model.id` values about to be deleted.
 * @returns {Promise<{orphaned: Array<Object>, shared: Array<Object>,
 *   unknown: Array<Object>, in_use: Array<Object>, no_evidence: Array<number>}>}
 */
export async function fetchModelCompanions(ids) {
  return unwrap(apiClient.post("/models/companions", { ids }));
}

/**
 * Which shelf models a kept picture or a stored ComfyUI run proves ran together.
 *
 * One entry per **combination**: the exact set of files one or more recipes
 * bound together, with the pictures they made and the ComfyUI runs that used
 * exactly those files (`history_runs`, counted apart, #1565). A model appears in every
 * combination it has run in, so membership overlaps and is stored nowhere - the
 * grouping is derived per request from the recipes the hub has read.
 *
 * **Co-occurrence is evidence; its absence is not.** The ids no picture in this
 * library and no stored ComfyUI run used beside a base model come back under
 * `no_set` rather than being dropped, and a
 * member the evidence could only reach through a basename two shelf rows share
 * is flagged `ambiguous` and still listed. Folding combinations into stacks is
 * the CLIENT's (see `utils/workflowSets.js`): the server groups nothing, so the
 * toolbar can price every fold setting without another request.
 *
 * Each combination also carries, off the same kept pictures as its
 * `picture_count`: `workflows` (`[{id, name, picture_count}]`, the workflows its
 * pictures were made with, most pictures first; a picture in no workflow counts
 * toward none, so the sum is at most `picture_count`), `last_used_at` (ISO-8601
 * of its newest kept picture, or `null`) and `latest` (up to ten
 * `{picture_id, at}`, newest first).
 *
 * `hand_made` is the owner's own sets (#1520), newest first. A set lives on its
 * checkpoint (#1972): its `members` are what the pictures on it ran with plus
 * what the owner added, minus the `declined` models they removed (served again
 * as `removed`), and a combination headed by its checkpoint carries its id in
 * `covered_by`.
 *
 * @returns {Promise<{combinations: Array<Object>, no_set: Array<number>,
 *   hand_made: Array<Object>, hidden_sets: Array<string>,
 *   hidden_models: Array<number>}>}
 */
export async function fetchWorkflowSets() {
  const body = await unwrap(apiClient.get("/models/workflow-sets"));
  return {
    combinations: Array.isArray(body?.combinations) ? body.combinations : [],
    no_set: Array.isArray(body?.no_set) ? body.no_set : [],
    hand_made: Array.isArray(body?.hand_made) ? body.hand_made : [],
    set_checks: Array.isArray(body?.set_checks) ? body.set_checks : [],
    hidden_sets: Array.isArray(body?.hidden_sets) ? body.hidden_sets : [],
    hidden_models: Array.isArray(body?.hidden_models) ? body.hidden_models : [],
    templates_new_ready: Number(body?.templates_new_ready) || 0,
  };
}

/**
 * ComfyUI's workflow templates against the shelf (#1999, #2001): one row per
 * head file, `{key, variants}`, the default variant first. Each variant says
 * which of its files are on the shelf, whether a set covers it, and `new`.
 *
 * @returns {Promise<{version: string|null, comfyuiVersion: string|null, rows: Array}>}
 */
export async function fetchWorkflowTemplates() {
  const body = await unwrap(apiClient.get("/models/workflow-templates"));
  return {
    version: body?.version ?? null,
    comfyuiVersion: body?.comfyui_version ?? null,
    rows: Array.isArray(body?.rows) ? body.rows : [],
  };
}

/**
 * Hide or show workflow sets in the ACTIVE library (#1869).
 *
 * Per library, on the server: a set hidden here is still drawn in another. The
 * key is the set's own - `model:<head id>` (or `missing:<filename>`), or
 * `hand:<id>` for a hand-made set.
 * Answers with every set the library now hides, so the caller can draw from one
 * answer rather than re-reading the whole set payload.
 *
 * @param {Array<string>} keys - the sets' own keys.
 * @param {boolean} hidden - true hides, false shows again.
 * @returns {Promise<Array<string>>} the library's hidden set keys, after.
 */
export async function setWorkflowSetsHidden(keys, hidden) {
  const body = await unwrap(
    apiClient.put("/models/workflow-sets/hidden", { keys, hidden }),
  );
  return Array.isArray(body?.hidden_sets) ? body.hidden_sets : [];
}

/**
 * Hide or show models in the ACTIVE library.
 *
 * Per library, on the server, as a set's hide is: a model hidden here is still
 * on the shelf of another library. Nothing but the listing changes - no file,
 * no row, and a workflow that already uses the model still runs with it.
 * Answers with every model the library now hides.
 *
 * @param {Array<number>} ids - hub `model.id`s.
 * @param {boolean} hidden - true hides, false shows again.
 * @returns {Promise<Array<number>>} the library's hidden model ids, after.
 */
export async function setModelsHidden(ids, hidden) {
  const body = await unwrap(apiClient.put("/models/hidden", { ids, hidden }));
  return Array.isArray(body?.hidden_models) ? body.hidden_models : [];
}

// ── The owner's verdicts on a set and its members ───────────────────────────
//
// A mark only: nothing else changes. `comboKey` is the set's sorted member ids,
// comma-joined (`utils/setVerdicts.js`). Each answers `{combo_key, [model_id],
// verdict, previous}`.

const verdictPath = (comboKey) =>
  `/models/workflow-sets/verdicts/${encodeURIComponent(comboKey)}`;

/** Record the owner's answer to "does this set produce sensible output". */
export async function putSetVerdict(comboKey, verdict) {
  return unwrap(apiClient.put(verdictPath(comboKey), { verdict }));
}

/** Record the owner's answer about one member: `problem` | `not_problem`. */
export async function putMemberVerdict(comboKey, modelId, verdict) {
  return unwrap(
    apiClient.put(`${verdictPath(comboKey)}/members/${modelId}`, { verdict }),
  );
}

// ── Hand-made workflow sets (#1520) ─────────────────────────────────────────
//
// A per-hub menu of models that work together, stored by hash so a member that
// leaves the shelf stays in the set and reconnects when the file returns. None
// of these calls touches a file or a shelf row.

/**
 * Make a set. Every argument is optional: the grid's tile makes an empty one.
 *
 * @param {{name?: string|null, members?: Array<Object>}} [body] - a member is
 *   `{model_id, slot?}`, or `{sha256, slot, label?}` to put back one that was
 *   removed or deleted (the undo), whether or not its file is on the shelf now.
 * @returns {Promise<Object>} the set, as `hand_made` entries are shaped.
 */
export async function createWorkflowSet(body = {}) {
  return unwrap(apiClient.post("/models/workflow-sets", body));
}

/** Rename a set. `null` clears the name; the set is then shown by its checkpoint. */
export async function renameWorkflowSet(id, name) {
  return unwrap(apiClient.patch(`/models/workflow-sets/${id}`, { name }));
}

/**
 * Delete a set. Files and shelf rows are untouched.
 *
 * @returns {Promise<{deleted: Object}>} the set as it was, which is the undo.
 */
export async function deleteWorkflowSet(id) {
  return unwrap(apiClient.delete(`/models/workflow-sets/${id}`));
}

/**
 * Add members to a set. One already in it is skipped, not an error, and one
 * the owner had removed comes back.
 *
 * @returns {Promise<{set: Object, added: Array<string>,
 *   undeclined: Array<string>}>} `added` is the hashes actually written, which
 *   an undo takes back out; `undeclined` the ones taken off the removed list,
 *   which an undo puts back on it.
 */
export async function addWorkflowSetMembers(id, members) {
  return unwrap(
    apiClient.post(`/models/workflow-sets/${id}/members`, { members }),
  );
}

/**
 * Take members off a set, by hash. The files stay on the shelf.
 *
 * @returns {Promise<{set: Object, removed: Array<Object>}>} `removed` carries
 *   `{sha256, slot, label}`, which is what an undo puts back.
 */
export async function removeWorkflowSetMembers(id, sha256) {
  return unwrap(
    apiClient.post(`/models/workflow-sets/${id}/members/remove`, { sha256 }),
  );
}

/**
 * Replace the models removed from a set (#1972): a model on the list stays out
 * however often the pictures on the set's checkpoint use it. Remove adds to
 * it, Restore takes one off, Reset to automatic empties it.
 *
 * @returns {Promise<{set: Object, previous: Array<string>}>} `previous` is the
 *   list before, which is what an undo puts back.
 */
export async function setWorkflowSetDeclines(id, sha256) {
  return unwrap(
    apiClient.put(`/models/workflow-sets/${id}/declines`, { sha256 }),
  );
}

/**
 * Merge sets on the same checkpoint into one (#1972). Refused (409) unless
 * every set's checkpoints are the same files. The others are deleted.
 *
 * @param {number} id - the set that stays, keeping its name.
 * @param {Array<number>} setIds - the sets merged into it.
 * @returns {Promise<{set: Object, added: Array<string>,
 *   previous_declined: Array<string>, was_hidden: boolean,
 *   merged: Array<Object>}>} everything an undo needs: what went into `id`,
 *   its removed list and hide before, and each merged set as it was.
 */
export async function mergeWorkflowSets(id, setIds) {
  return unwrap(
    apiClient.post(`/models/workflow-sets/${id}/merge`, { set_ids: setIds }),
  );
}

/**
 * Record that the owner has seen these models in a set's tray, so a model the
 * pictures brought in stops being marked new.
 */
export async function markWorkflowSetSeen(id, sha256) {
  return unwrap(apiClient.put(`/models/workflow-sets/${id}/seen`, { sha256 }));
}

/**
 * Delete models from disk, and their shelf rows with them.
 *
 * The one shelf call that destroys the owner's bytes, so its caller confirms
 * first. Every registered copy of each model goes, or none of it does: the
 * server refuses a model whose copy sits somewhere it will not unlink from (its
 * own engine folders, the InsightFace packs, the shared HuggingFace cache) or
 * on a drive that is not plugged in, and reports the refusal rather than
 * failing the call.
 *
 * @param {Array<number>} ids - hub `model.id` values. A stack passes its
 *   members: a run is deleted whole or not at all.
 * @param {Object} [options]
 * @param {boolean} [options.permanent=false] - false moves the files to the
 *   machine's trash, which is the undo. True unlinks them, and nothing gets
 *   them back; the shelf sends it only for Shift+Delete.
 * @returns {Promise<{deleted: Array<number>, files_removed: number,
 *   permanent: boolean, refused: Array<{id: number, reason: string}>,
 *   undo_token: ?string}>} `undo_token` is null for a permanent delete.
 */
export async function deleteModels(ids, { permanent = false } = {}) {
  return unwrap(apiClient.post("/model-files/delete", { ids, permanent }));
}

/**
 * Undo a trash delete: the files come back out of the trash and the models
 * back onto the shelf under the ids they had, so deleting them again redoes it.
 *
 * @param {string} token - the delete's `undo_token`; spent by this call.
 * @returns {Promise<{restored: Array<number>,
 *   refused: Array<{id: number, reason: string}>}>}
 */
export async function undoDeleteModels(token) {
  return unwrap(apiClient.post("/model-files/delete/undo", { token }));
}

/**
 * Ask the server host to show a model's folder in its desktop file manager.
 *
 * The one shelf call that acts on the machine rather than on the library, so
 * it is loopback-only at the gate: a shelf opened over the LAN cannot drive
 * the server's desktop, and neither can a headless one - that comes back 500
 * rather than pretending a window opened somewhere.
 *
 * @param {number} id - hub `model.id`. A collapsed stack passes its cover, so
 *   the cover's folder is the one that opens.
 * @returns {Promise<{status: string}>}
 */
export async function openModelLocation(id) {
  return unwrap(apiClient.post(`/models/${id}/open-location`));
}
