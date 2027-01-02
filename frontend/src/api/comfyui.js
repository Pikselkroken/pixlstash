// ComfyUI resource - /comfyui/*.
//
// PixlStash's own backend proxies ComfyUI; these are PixlStash routes, not
// calls to a ComfyUI server. Paths are relative: the shared apiClient adds the
// /api/v1 prefix and the backend origin, injects the share token on same-origin
// absolute URLs, and leaves foreign hosts alone.

import { apiClient, appendShareToken, API_BASE_URL } from "../utils/apiClient";
import { unwrap } from "../utils/unwrap";

/**
 * Build a ComfyUI route, optionally under an explicit backend base.
 * @param {string} path - the route below `/comfyui`, e.g. `"/workflows"`.
 * @returns {string}
 */
function comfyUrl(path) {
  return `/comfyui${path}`;
}

/**
 * List the saved ComfyUI workflows.
 * @returns {Promise<Object>} the response body, whose `workflows` is the list.
 */
export async function listWorkflows() {
  return unwrap(apiClient.get(comfyUrl("/workflows")));
}

/**
 * Put a stored workflow, user or built-in, on its Workflows card.
 *
 * A built-in has no card until something asks, so this is how the Run popup
 * gets a key to open on. Idempotent; owner-only.
 *
 * @param {string} name - the workflow's `name` as listed.
 * @returns {Promise<{name: string, workflow_id: string}>}
 */
export async function cardForWorkflow(name) {
  return unwrap(
    apiClient.post(comfyUrl(`/workflows/${encodeURIComponent(name)}/card`)),
  );
}

/**
 * Import a workflow file as it is, UI or API format.
 *
 * An import is a NEW manual workflow, and the answer names it: open it by
 * `workflow_id`. A file whose runnable graph is already a workflow's saved
 * graph (layout aside) is refused with 409; `existingWorkflow(err)` reads
 * which workflow it is.
 *
 * @param {Object} body
 * @param {string} body.name
 * @param {Object} body.workflow - the parsed file, unchanged.
 * @returns {Promise<{status: string, name: string, matched: boolean, workflow_id: string}>}
 */
export async function importWorkflow({ name, workflow }) {
  return unwrap(
    apiClient.post(comfyUrl("/workflows/import"), { name, workflow }),
  );
}

/**
 * The workflow an import was refused as a copy of, or null for any other
 * failure.
 *
 * @param {*} err - what `importWorkflow` rejected with.
 * @returns {{workflow_id: string, name: string|null, hidden: boolean}|null}
 */
export function existingWorkflow(err) {
  const detail = err?.response?.data?.detail;
  if (err?.response?.status !== 409 || detail?.code !== "workflow_exists") {
    return null;
  }
  return {
    workflow_id: detail.workflow_id,
    name: detail.name ?? null,
    hidden: Boolean(detail.hidden),
  };
}

/**
 * Read the ComfyUI workflow embedded in a generated picture.
 *
 * Rejects with a 404 when the picture carries no workflow, which is the normal
 * case for imported photos rather than an error.
 *
 * @param {number|string} pictureId
 * @returns {Promise<Object>} the response body: the graph plus its summary,
 *   prompt, models and LoRAs.
 */
export async function getPictureWorkflow(pictureId) {
  return unwrap(apiClient.get(comfyUrl(`/pictures/${pictureId}/workflow`)));
}

/**
 * Read whether a picture carries a replayable ComfyUI recipe.
 *
 * The response is
 * `{available, reason, summary, positive_prompt, seed, models, loras,
 * node_count, node_classes, source_is_imported, source_label, seed_inputs,
 * preflight}`. A picture with no recipe is a normal answer, not an error: the
 * call resolves with `available: false` and `reason: "no_prompt_chunk"` for
 * imported photos, so callers should read `available` rather than rely on a
 * rejection.
 *
 * `lora_insertion` is `{plan, reason}` where `lora_slots` is empty: where a
 * LoRA loader would be added (#1376), or why none can be.
 *
 * `preflight` reports whether the recipe's models and LoRAs are present on the
 * ComfyUI server. `preflight.checked === false` means ComfyUI could not be
 * reached at all - it does NOT mean the recipe passed its checks.
 *
 * A picture carrying only ComfyUI's **editor** graph and not the API one the
 * server ran answers here too: the editor graph is rebuilt into an API prompt
 * against `/object_info` and the answer is the same shape, with
 * `converted_from_editor_graph: true`. A rebuild that could not be exact is
 * not approximated - it answers `available: false` with `reason:
 * "editor_graph"`, its prompt and models still filled in, and
 * `conversion_problems` holding one sentence per thing that could not be read.
 * That is the one answer `preflight: false` still costs a ComfyUI read for,
 * because without the node list there is nothing to report at all.
 *
 * `node_classes` is the distinct list of ComfyUI node classes the graph would
 * execute. It is read from the file, so it is populated even when the
 * pre-flight could not run, which is exactly when the user has nothing else to
 * judge the graph by. `source_is_imported` / `source_label` say whether the
 * file came from outside this PixlStash instance, and by which route.
 *
 * @param {number|string} pictureId
 * @param {Object} [options]
 * @param {boolean} [options.preflight=true]
 * @param {AbortSignal} [options.signal] - cancels the read when aborted.
 * @returns {Promise<Object>} the response body described above.
 */
export async function getPictureRecipe(
  pictureId,
  { preflight = true, signal } = {},
) {
  const url = comfyUrl(`/pictures/${pictureId}/recipe`);
  // `preflight: false` skips the backend's ComfyUI `/object_info` read, so the
  // answer costs one file read and no network. The lightbox's Recipe tab asks
  // that way because it re-reads on every filmstrip step; the Remix dialog
  // keeps the pre-flight, because it is about to run the thing and needs to
  // know whether it can. The default call passes no config at all, so it stays
  // exactly the request it has always been.
  const config = {};
  if (!preflight) config.params = { preflight: false };
  if (signal) config.signal = signal;
  return unwrap(
    Object.keys(config).length ? apiClient.get(url, config) : apiClient.get(url),
  );
}

/**
 * Ask the backend to abort the in-flight ComfyUI run.
 * @returns {Promise<Object>} the response body.
 */
export async function abortRun() {
  return unwrap(apiClient.post(comfyUrl("/abort")));
}

/**
 * Whether the configured ComfyUI can open a PixlStash workflow link: it needs
 * the ComfyUI-PixlStash node's `open_workflow.js`. Owner-only.
 * @returns {Promise<{can_open_workflows: ?boolean, saves_back: ?boolean,
 *   opens_runs: ?boolean}>}
 *   `saves_back`: a workflow opened there saves back to PixlStash (the
 *   node's `save_workflow.js` is loaded); false for older nodes, which open a
 *   copy. `opens_runs`: it opens a run from the Run popup (`open_run.js`);
 *   false for older nodes. All `null` when ComfyUI cannot be asked.
 */
export async function getPixlstashNode() {
  return unwrap(apiClient.get(comfyUrl("/pixlstash-node")));
}

/**
 * Ask the backend whether a ComfyUI answers at `url`. Owner-only.
 *
 * Always resolves for a well-formed URL on this computer, reachable or not;
 * rejects (400, with the server's reason as `detail`) for a malformed one or
 * one on another computer. Save the reply's `url`, which is normalised.
 *
 * @param {string} url - e.g. `"http://127.0.0.1:8188/"`.
 * @returns {Promise<{reachable: boolean, url: string, version: ?string,
 *   detail: ?string, listens_on_network: ?boolean, gpu: ?string,
 *   vram_mb: ?number, can_open_workflows: ?boolean}>} `listens_on_network`:
 *   whether ComfyUI answers on the network (started to listen beyond this
 *   computer), null unknown.
 *   `gpu` and `vram_mb`: the card ComfyUI runs on (`"CPU"` or `"Apple
 *   silicon"` with no size), null unknown. `can_open_workflows`: whether the
 *   ComfyUI-PixlStash nodes are there, null when ComfyUI did not answer. A
 *   listed connection keeps the answer.
 */
export async function probeComfyui(url) {
  return unwrap(apiClient.post(comfyUrl("/probe"), { url }));
}

/**
 * Every ComfyUI the owner can run on (#2167), each with what its newest probe
 * said, and `current`, the id of the one at `comfyui_url`. Switching is a
 * `comfyui_url` PATCH of the config.
 *
 * `nodes` is whether the newest probe found the ComfyUI-PixlStash nodes, and
 * `link` the connection's own link key: `{linked, linked_at, bound_address,
 * refused_from, exposure, token_id, all_libraries, …}` (#2194). `exposure` is
 * `"listening"` or null. `unsupported` is the server's reason text for a
 * connection on another computer (kept from an older version, no longer
 * supported), null otherwise and for Comfy Cloud.
 *
 * @returns {Promise<{connections: Array<{id: string, name: string, url: string,
 *   status: ?("connected"|"offline"), gpu: ?string, vram_mb: ?number,
 *   nodes: ?boolean, cloud: boolean, link: Object, unsupported: ?string}>,
 *   current: ?string}>}
 */
export async function listComfyuiConnections() {
  return unwrap(apiClient.get(comfyUrl("/connections")));
}

/**
 * Add a ComfyUI without switching to it; 400, with the server's reason as
 * `detail`, for an address that is not http(s) with a host or not on this
 * computer. Answers as `listComfyuiConnections`.
 *
 * @param {{url: string, name?: string}} connection
 */
export async function addComfyuiConnection({ url, name }) {
  return unwrap(apiClient.post(comfyUrl("/connections"), { url, name }));
}

/**
 * Connect Comfy Cloud, or replace its API key: the server checks the key, keeps
 * it, and runs go there from then on. It never answers with the key. Local
 * owner only. Rejects 400 when Comfy Cloud refuses the key, 502 when it does
 * not answer. Answers as `listComfyuiConnections`.
 *
 * @param {string} apiKey
 */
export async function connectComfyCloud(apiKey) {
  return unwrap(
    apiClient.post(comfyUrl("/connections/cloud"), { api_key: apiKey }),
  );
}

/**
 * The credits left on the connected Comfy Cloud account.
 *
 * @returns {Promise<{connected: boolean, credits: ?number}>} `credits` is null
 *   when Comfy Cloud did not say.
 */
export async function getComfyCloudCredits() {
  return unwrap(apiClient.get(comfyUrl("/connections/cloud/credits")));
}

/**
 * Send one LoRA on the model shelf to the connected Comfy Cloud account.
 * Answers at once; progress is `uploads` on GET /workers/progress.
 *
 * @param {string} sha256 - a pre-flight's `upload_sha256`.
 * @returns {Promise<Object>} the upload: `id`, `file`, `status`, `sent`, `total`.
 */
export async function uploadCloudLora(sha256) {
  return unwrap(apiClient.post(comfyUrl("/connections/cloud/loras"), { sha256 }));
}

/**
 * Stop a running upload; nothing is added to the account.
 *
 * @param {string} id
 * @returns {Promise<Object>} `{cancelled}`, false when it was no longer running.
 */
export async function cancelCloudLoraUpload(id) {
  return unwrap(
    apiClient.post(
      comfyUrl(`/connections/cloud/loras/${encodeURIComponent(id)}/cancel`),
    ),
  );
}

/**
 * Rename a connection or move it to another address (#2194). Local owner only.
 * Moving a linked connection revokes its key first, since the key is bound to
 * the old address; link it again at the new one. 400 for an address not on
 * this computer; 409 when another connection has the address. Answers as `listComfyuiConnections`.
 *
 * @param {string} id
 * @param {{name?: string, url?: string}} change
 */
export async function updateComfyuiConnection(id, change) {
  return unwrap(
    apiClient.patch(comfyUrl(`/connections/${encodeURIComponent(id)}`), change),
  );
}

/**
 * Remove a connection, revoking its key first; the current one hands Run on
 * to the first one left. Rejects 500, keeping the row, when the key cannot be
 * revoked. Local owner only. Answers as `listComfyuiConnections`.
 *
 * @param {string} id
 */
export async function removeComfyuiConnection(id) {
  return unwrap(
    apiClient.delete(comfyUrl(`/connections/${encodeURIComponent(id)}`)),
  );
}

/**
 * Link one connection, current or not, with its own key: mint a token that
 * reaches only what the PixlStash nodes call and works only from that
 * ComfyUI's address, and write it, with PixlStash's URL, into that ComfyUI's
 * settings. Every other connection keeps its own key. Local owner only.
 *
 * Always resolves 200 whether or not it linked. `steps` is exactly four, in
 * order `reach`, `nodes`, `link`, `check`, each `{id, state, detail, reason}`
 * with `state` one of `done`, `failed`, `needs_you`, `not_run`. A connection
 * not on this computer fails at `reach` with reason `other_computer`.
 * `can_install_pack` is true when this PixlStash carries the nodes and that
 * ComfyUI is on this computer, so {@link installComfyuiPack} can run.
 *
 * @param {string} id
 * @returns {Promise<{linked: boolean, link: Object, steps: Array<Object>,
 *   can_install_pack: boolean, exposure: ?("listening")}>}
 */
export async function linkComfyuiConnection(id) {
  return unwrap(
    apiClient.post(comfyUrl(`/connections/${encodeURIComponent(id)}/link`)),
  );
}

/**
 * Revoke one connection's key and clear that ComfyUI's copy, best effort.
 * @param {string} id
 * @returns {Promise<{linked: false}>}
 */
export async function unlinkComfyuiConnection(id) {
  return unwrap(
    apiClient.delete(comfyUrl(`/connections/${encodeURIComponent(id)}/link`)),
  );
}

/**
 * Install the ComfyUI-PixlStash nodes this PixlStash carries into a ComfyUI
 * on this computer: the connection `connectionId` names, else the current
 * one. Owner-only, local caller only.
 *
 * Older copies go to the system trash (`replaced`). `restart` is `"requested"`
 * when ComfyUI-Manager was asked to restart ComfyUI, `"manual"` when the
 * person has to (`detail` says why). Rejects 409 when it cannot install.
 *
 * @returns {Promise<{installed_to: string, version: string,
 *   replaced: Array<string>, restart: ("requested"|"manual"),
 *   detail: ?string}>}
 */
export async function installComfyuiPack({ connectionId } = {}) {
  return unwrap(
    apiClient.post(
      comfyUrl("/pack/install"),
      null,
      connectionId ? { params: { connection_id: connectionId } } : undefined,
    ),
  );
}

// The server's worst case: its 180 s wait on Manager (which can overrun by one
// 10 s status read), plus up to ten other calls of 10 s each, the probes and
// the reboot attempts among them: about 290 s.
const INSTALL_TIMEOUT_MS = 330000;

/**
 * Have the saved ComfyUI's ComfyUI-Manager install a node pack PixlStash knows
 * (a `packs` entry on a `missing_nodes` reason), at the version PixlStash pins.
 * Owner-only, local caller only (403 from another computer).
 *
 * `restart` is `"requested"` when ComfyUI is restarting, `"manual"` when the
 * person has to restart it (`detail` says why). Rejects 409 when Manager is
 * missing, refuses or already lists the pack, 404 for a pack not on the list.
 *
 * Past the client's default timeout: the server waits up to three minutes for
 * Manager to finish, so the request may well outlast the usual 60 s.
 *
 * @param {string} packId - the pack's `id`.
 * @returns {Promise<{pack: string, version: string, manager: ("v3"|"v4"),
 *   restart: ("requested"|"manual"), detail: ?string}>}
 */
export async function installNodePack(packId) {
  return unwrap(
    apiClient.post(
      comfyUrl(`/node-packs/${encodeURIComponent(packId)}/install`),
      null,
      { timeout: INSTALL_TIMEOUT_MS },
    ),
  );
}

/**
 * Whether the saved ComfyUI offers every node of a known pack. `loaded` is
 * false while ComfyUI does not answer, as while it restarts.
 *
 * @param {string} packId - the pack's `id`.
 * @returns {Promise<{loaded: boolean}>}
 */
export async function getNodePack(packId) {
  return unwrap(
    apiClient.get(comfyUrl(`/node-packs/${encodeURIComponent(packId)}`)),
  );
}

// ── Templates from the owner's ComfyUI (#2000) ──────────────────────────────

/**
 * Every workflow template the owner's ComfyUI serves, read through PixlStash.
 *
 * Always resolves for a ComfyUI that does not answer: `reachable` is false and
 * `detail` says why, which the Templates tab draws as its empty state.
 *
 * @param {{refresh?: boolean}} [options] - read ComfyUI again now, past the
 *   server's ten-minute keep.
 * @returns {Promise<{comfyui_url: string, reachable: boolean, detail: ?string,
 *   templates: Array<Object>}>}
 */
export async function listTemplates({ refresh = false } = {}) {
  const query = refresh ? "?refresh=true" : "";
  return unwrap(apiClient.get(comfyUrl(`/templates${query}`)));
}

/**
 * Store templates as new workflows. A template PixlStash cannot convert comes
 * back `draft: true` (finished by opening it in ComfyUI and saving it there).
 *
 * @param {Array<{module: string, name: string}>} refs
 * @returns {Promise<{added: Array<Object>, failed: Array<Object>}>}
 */
export async function addTemplates(refs) {
  return unwrap(
    apiClient.post(comfyUrl("/templates/add"), {
      templates: refs.map(({ module, name }) => ({ module, name })),
    }),
  );
}

/**
 * The URL an `<img>` loads a template's picture from. An `<img src>` bypasses
 * Axios, so the API base and the share token are spelled out here.
 *
 * @param {{module: string, name: string}} template
 * @returns {string}
 */
export function templateThumbnailUrl({ module, name }) {
  const query = new URLSearchParams({ module, name });
  return appendShareToken(
    `${API_BASE_URL}/comfyui/templates/thumbnail?${query}`,
  );
}
