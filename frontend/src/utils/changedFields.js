/**
 * The fields of `now` that differ from `opened`: what an editor sends, so a
 * save leaves alone what another window changed since the editor opened.
 *
 * @param {Object} opened - the form's values as it opened.
 * @param {Object} now - the form's values at the save.
 * @returns {Object} the changed fields, with their new values.
 */
export function changedFields(opened, now) {
  return Object.fromEntries(
    Object.entries(now).filter(
      ([key, value]) => JSON.stringify(value) !== JSON.stringify(opened[key]),
    ),
  );
}

/**
 * A list the server takes whole: the stored one with this form's additions put
 * in and its removals taken out, so what another window added stays.
 *
 * @param {Array} opened - the list as the form opened.
 * @param {Array} now - the list at the save.
 * @param {Array} stored - the list the server holds at the save.
 * @returns {Array} the list to send.
 */
export function editedList(opened, now, stored) {
  const kept = stored.filter((id) => now.includes(id) || !opened.includes(id));
  return [...new Set([...kept, ...now.filter((id) => !opened.includes(id))])];
}
