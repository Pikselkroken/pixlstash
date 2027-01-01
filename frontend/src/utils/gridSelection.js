/**
 * Whether a multi-source watcher fired only for the sources at `indices`.
 * False when nothing changed or when any other source changed too.
 *
 * @param {Array} next the watcher's new values
 * @param {Array|undefined} prev its old values
 * @param {Array<number>} indices the sources that may change
 * @returns {boolean}
 */
export function changedOnlyAt(next, prev, indices) {
  if (!prev) return false;
  let changed = false;
  for (let i = 0; i < next.length; i++) {
    if (next[i] === prev[i]) continue;
    if (!indices.includes(i)) return false;
    changed = true;
  }
  return changed;
}
