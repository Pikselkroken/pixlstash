// Which workflows each operation's menu lists - /workflow-operations.
//
// One hub row per operation: the owner's own workflows it lists, in order,
// PixlStash's own ones they switched off, and the one it starts on. Both
// calls answer with every operation's menu.

import { apiClient } from "../utils/apiClient";
import { unwrap } from "../utils/unwrap";

/**
 * @returns {Promise<{operations: Object<string, {listed: string[],
 *   off: string[], default_id: ?string}>}>}
 */
export const listOperationChoices = () =>
  unwrap(apiClient.get("/workflow-operations"));

/**
 * Replace one operation's menu.
 *
 * @param {string} operation - `character_sheet`, `object_sheet`, `inpaint`,
 *   `outpaint` or `face_detailer`.
 * @param {{listed: string[], off: string[], default_id: ?string}} choice
 */
export const setOperationChoice = (operation, choice) =>
  unwrap(apiClient.put(`/workflow-operations/${operation}`, choice));
