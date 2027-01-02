/**
 * What the `errors` of a filter run's answer say, for the grid and the Studio.
 *
 * A filter that fails on a picture hands back a copy of it, so the picture
 * comes back as its own output and is also listed as a duplicate. Only the
 * place in the run tells it from a picture that was filtered.
 *
 * @param {Array<Object>|undefined} errors - the answer's `errors`.
 * @returns {{places: Set<number>, why: string}} the places in the run that have
 *   an error (one can have several), and the first error's cause.
 */
export function pluginRunErrors(errors) {
  const first = errors?.[0];
  return {
    places: new Set((errors ?? []).map((error) => error?.index)),
    why: String(first?.details?.error || first?.message || "").trim(),
  };
}
