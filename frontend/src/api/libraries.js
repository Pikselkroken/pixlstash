// Libraries resource - the registry: list, inspect, add, rename, detach, switch.
//
// A library is a folder holding vault.db and its images. The server keeps one
// open at a time; switching closes it and opens another, which is why the
// switch call ends in a full page reload rather than a store update.
//
// Adding a library takes a host path, so those calls are on the locality tier
// and are refused for a remote session - which is why `can_manage` from the
// listing gates the whole management surface rather than each button guessing.
//
// Per the §src/api rules the URL strings live only here.

import { apiClient } from "../utils/apiClient";
import { unwrap } from "../utils/unwrap";

// Public, deployment-independent fallback for remote owners. Unlike cli_hint
// it contains no host path, interpreter path, or container name.
export const LIBRARIES_DOCUMENTATION_URL =
  "https://github.com/Pikselkroken/pixlstash#multiple-libraries";

/** The registry of libraries this installation knows about. */
const LIBRARIES_URL = "/libraries";

/** The active-library resource; POST switches which library is open. */
const ACTIVE_LIBRARY_URL = "/libraries/active";

/** Asks what a folder is, so one picker can answer without a mode to choose. */
const INSPECT_LIBRARY_URL = "/libraries/inspect";

/**
 * List the registered libraries.
 *
 * `path`, `cli_hint` and `importing_path` are present only when the caller is on the server's
 * machine, its LAN, or Tailscale. A remote session gets the names and which one
 * is active, and `can_manage: false`, so the UI can disable switching rather
 * than letting the call fail. Every library entry includes
 * `active_share_links`, owner metadata used to warn before its resource-scoped
 * links become inactive.
 *
 * A library still on its first import is left out of `libraries`; the
 * `importing_*` fields name it instead (the sidebar finds its saved import by
 * `importing_path`).
 *
 * @returns {Promise<Object>} `{ libraries, can_manage, in_docker, cli_hint,
 *   importing_uuid, importing_name, importing_path }`.
 */
export async function listLibraries() {
  return unwrap(apiClient.get(LIBRARIES_URL));
}

/**
 * Switch the active library.
 *
 * On success every connected client is told to reload, because picture ids do
 * not mean the same thing in another library. If the target cannot be opened
 * the server answers 409 and stays on the library it was already using, so the
 * caller can surface the error without having lost anything.
 *
 * The route answers only when the target is open. It first waits for running
 * work to stop, and an older library is backed up and upgraded on the way, so
 * the request has no client timeout.
 *
 * @param {string} uuid - The library's stable id (never its row number: a stale
 *   client holding a row number could otherwise switch to a different library).
 * @returns {Promise<Object>} `{ status, library, active_share_links }`.
 */
export async function setActiveLibrary(uuid) {
  return unwrap(apiClient.post(ACTIVE_LIBRARY_URL, { uuid }, { timeout: 0 }));
}

/**
 * The release `downgradeActiveLibrary` takes the library down to, or "" when
 * this version has none. Read from `GET /version`, which is outside `/api/v1`.
 *
 * @returns {Promise<string>}
 */
export async function fetchDowngradeTarget() {
  const response = await fetch("/version");
  if (!response.ok) return "";
  const data = await response.json();
  return typeof data?.downgrade_to === "string" ? data.downgrade_to : "";
}

/**
 * Take the open library down to 2.0.4 (every build after it).
 *
 * The server closes the library and keeps it closed until it stops: opening it
 * again here would upgrade it again. A 409 means nothing changed.
 *
 * The route answers only when the backup and the downgrade are done, which can
 * take minutes, so the request has no client timeout.
 *
 * @returns {Promise<Object>} `{ version, library, backup }`.
 */
export async function downgradeActiveLibrary() {
  return unwrap(
    apiClient.post(`${ACTIVE_LIBRARY_URL}/downgrade`, undefined, { timeout: 0 }),
  );
}

/**
 * Ask what a folder is before offering to add it.
 *
 * Answers one of five verdicts - `attached`, `overlaps`, `vault`, `pictures`,
 * `empty` - each with a `headline` and a `detail` written by the server, so the
 * picker renders the registry's own words for a refusal rather than re-deriving
 * the rule. `can_add` is the only thing the UI branches on.
 *
 * @param {string} path - absolute folder path on the server's machine.
 * @returns {Promise<Object>} the verdict body.
 */
export async function inspectLibraryPath(path) {
  return unwrap(apiClient.get(INSPECT_LIBRARY_URL, { params: { path } }));
}

/**
 * Add a library at `path`.
 *
 * Attaches when the folder already holds a vault and starts a fresh library
 * when it does not; no file is moved, renamed or copied either way. The folder
 * must already exist - the picker's `New folder` makes one. The server
 * re-inspects the path, so a folder that became covered since the picker asked
 * is still refused (409).
 *
 * @param {string} path
 * @param {string} [name] - defaults to the folder's own name.
 * @returns {Promise<Object>} the created library, in the listing's shape.
 */
export async function addLibrary(path, name) {
  const body = { path };
  if (name) body.name = name;
  return unwrap(apiClient.post(LIBRARIES_URL, body));
}

/**
 * Rename a library. Changes the label only; nothing on disk is renamed.
 *
 * @param {string} uuid
 * @param {string} name
 * @returns {Promise<Object>} the updated library.
 */
export async function renameLibrary(uuid, name) {
  return unwrap(apiClient.patch(`${LIBRARIES_URL}/${uuid}`, { name }));
}

/**
 * Stop using a library. Removes no file.
 *
 * The row is kept rather than deleted, so the share links pointing at it
 * survive - inert - until the same folder is added again. The active library is
 * refused (409); switch away first.
 *
 * @param {string} uuid
 * @returns {Promise<Object>} `{ status, library, inert_share_links }`.
 */
export async function detachLibrary(uuid) {
  return unwrap(apiClient.delete(`${LIBRARIES_URL}/${uuid}`));
}

/**
 * Give a folder back: undo a first import the owner did not keep.
 *
 * Deletes the temporary database and the folders PixlStash made, drops the
 * registration, and touches no picture file - the folder is left exactly as it
 * was found, with no `vault.db` to make it read as a library next time. The
 * session lands on a library of PixlStash's own.
 *
 * Only a library still on its first import can be discarded; a real one is
 * refused (409) because discarding it would delete something the owner kept.
 *
 * The route answers only when the session has moved and the folders are gone,
 * which can take minutes, so the request has no client timeout.
 *
 * @param {string} uuid
 * @returns {Promise<Object>} the library the session landed on.
 */
export async function discardLibrary(uuid) {
  return unwrap(
    apiClient.post(`${LIBRARIES_URL}/${uuid}/discard`, undefined, { timeout: 0 }),
  );
}

/**
 * The folders of the library root that pictures are filed in, for the Media
 * sidebar's Folders tree (#2458). Owner only.
 *
 * @param {{changed?: boolean}} [options] - `changed` to also read when a
 *   picture in each folder last changed.
 * @returns {Promise<{folders: Array<{path: string, name: string, kind: string,
 *   entity_id: number|null, project_id: number|null, count: number,
 *   changed_at: number|null}>}>}
 */
export async function listLibraryFolders({ changed = false } = {}) {
  return unwrap(
    apiClient.get("/library/folders", changed ? { params: { changed } } : undefined),
  );
}

/**
 * When a picture of each person and set last changed, for the Media sidebar's
 * Recently changed order. Owner only.
 *
 * @returns {Promise<{characters: Object<string, number>,
 *   sets: Object<string, number>}>} Unix seconds by id.
 */
export async function listLibraryChanges() {
  return unwrap(apiClient.get("/library/changes"));
}

/**
 * The pictures filed in one Folders-tree folder and below it (#3831): the
 * pictures its count counts. Owner only.
 *
 * @param {string} path - a `path` from `listLibraryFolders`.
 * @returns {Promise<{picture_ids: number[]}>}
 */
export async function listLibraryFolderPictures(path) {
  return unwrap(apiClient.get("/library/folders/pictures", { params: { path } }));
}

/**
 * Show a folder of the Folders tree in the file manager of the machine
 * PixlStash runs on. Loopback-only: 403 from another machine, 404 when the
 * path is not one `listLibraryFolders` lists (or is gone from disk), 500 on a
 * host with no desktop.
 *
 * @param {string} path - a `path` from `listLibraryFolders`.
 * @returns {Promise<{status: string, folder: string}>}
 */
export async function openLibraryFolder(path) {
  return unwrap(apiClient.post("/library/folders/open", { path }));
}

/**
 * How many playable video copies the open library holds, and their size
 * (#2807). Owner only.
 *
 * @returns {Promise<{count: number, bytes: number}>}
 */
export async function fetchVideoCopiesSummary() {
  return unwrap(apiClient.get("/library/video-copies"));
}

/**
 * Delete every finished video copy in the open library. Each is made again
 * when its clip is next opened. Owner only.
 *
 * @returns {Promise<{deleted: number, bytes: number}>}
 */
export async function deleteVideoCopies() {
  return unwrap(apiClient.delete("/library/video-copies"));
}
