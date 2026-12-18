/**
 * What assigning pictures to a person did, read from the answer of
 * `POST /characters/{id}/faces`.
 *
 * The route answers per picture, after it widens the request to whole stacks.
 * A picture joined the person (one of its faces now belongs to them), waits
 * for face detection and joins once it runs, or was scanned and has no face,
 * so nothing was assigned. A waiting picture counts as joined: it is not a
 * failure. Only the pictures with no face are left out, so the app never says
 * a picture was assigned when nothing was.
 */

/**
 * The counts in one answer.
 *
 * @param {Object} response - the route's answer.
 * @returns {{joined: number, noFace: number, total: number, noFaceIds: Set<string>}}
 *   `joined` includes the pictures still waiting for face detection.
 */
export function faceAssignmentOutcome(response) {
  const assigned = response?.assigned_picture_ids ?? [];
  const pending = response?.pending_picture_ids ?? [];
  const noFace = response?.no_face_picture_ids ?? [];
  const joined = assigned.length + pending.length;
  return {
    joined,
    noFace: noFace.length,
    total: joined + noFace.length,
    noFaceIds: new Set(noFace.map(String)),
  };
}

/** `ids` without the pictures the answer found no face in. */
export function idsWithAFace(ids, outcome) {
  return ids.filter((id) => !outcome.noFaceIds.has(String(id)));
}

/**
 * What to say about the pictures with no face: "" when there were none,
 * "No face found in this picture" when nothing joined, otherwise
 * "2 have no face".
 */
export function noFaceNote({ joined, noFace, total }) {
  if (!noFace) return "";
  if (!joined) {
    return total === 1
      ? "No face found in this picture"
      : `No face found in these ${total} pictures`;
  }
  return `${noFace} ${noFace === 1 ? "has" : "have"} no face`;
}

/**
 * The short status for an assignment to `name`: "Assigned to Wren",
 * "Assigned 2 of 3 to Wren; 1 has no face", or the no-face sentence when
 * nothing joined.
 */
export function assignmentMessage(outcome, name) {
  if (!outcome.noFace) return `Assigned to ${name}`;
  if (!outcome.joined) return noFaceNote(outcome);
  return `Assigned ${outcome.joined} of ${outcome.total} to ${name}; ${noFaceNote(outcome)}`;
}
