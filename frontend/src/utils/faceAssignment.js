/**
 * What assigning pictures to a person did, read from the answer of
 * `POST /characters/{id}/faces`.
 *
 * The route answers per picture, after it widens the request to whole stacks.
 * A picture joined the person (one of its faces now belongs to them), waits
 * for face detection and joins once it runs, or was scanned and has no face,
 * so nothing was assigned. A waiting picture counts as joined: it is not a
 * failure. Only the pictures with no face are left out, so the app never says
 * a picture was assigned when nothing was. A stack counts as assigned once any
 * member joins, so a faceless picture whose stack partner joined still leaves
 * the Unassigned view: the answer lists the rest as `left_out_picture_ids`.
 */

/**
 * The counts in one answer.
 *
 * @param {Object} response - the route's answer.
 * @returns {{joined: number, pending: number, noFace: number, total: number, leftOutIds: Set<string>}}
 *   `joined` includes the `pending` pictures still waiting for face detection.
 *   `leftOutIds` are the pictures with no face whose stack had no member join.
 */
export function faceAssignmentOutcome(response) {
  const assigned = response?.assigned_picture_ids ?? [];
  const pending = response?.pending_picture_ids ?? [];
  const noFace = response?.no_face_picture_ids ?? [];
  const joined = assigned.length + pending.length;
  return {
    joined,
    pending: pending.length,
    noFace: noFace.length,
    total: joined + noFace.length,
    leftOutIds: new Set((response?.left_out_picture_ids ?? []).map(String)),
  };
}

/**
 * `ids` without the pictures the assignment left out: no face, and no member
 * of their stack joined either.
 */
export function idsThatJoined(ids, outcome) {
  return ids.filter((id) => !outcome.leftOutIds.has(String(id)));
}

/**
 * What to say about the pictures that did not join: "" when they all did,
 * "No face found in this picture" when nothing joined, otherwise
 * "2 have no face". The route leaves out a picture that is no longer in the
 * library, so an answer that lists none means they are all gone.
 */
export function noFaceNote({ joined, noFace, total }) {
  if (!total) return "These pictures are no longer in the library";
  if (!noFace) return "";
  if (!joined) {
    return total === 1
      ? "No face found in this picture"
      : `No face found in these ${total} pictures`;
  }
  return `${noFace} ${noFace === 1 ? "has" : "have"} no face`;
}

/**
 * What to say about the pictures still waiting for face detection: "" when
 * there were none, otherwise "2 pictures wait for face detection". Without
 * it a waiting picture looks like a failed assignment: it shows under the
 * person only once its faces are found. It says "wait", not "will join":
 * the picture is left out if detection finds no face, or none unnamed.
 */
export function waitingNote({ pending }) {
  if (!pending) return "";
  return pending === 1
    ? "1 picture waits for face detection"
    : `${pending} pictures wait for face detection`;
}

/**
 * The short status for an assignment to `name`: "Assigned to Wren",
 * "Assigned 2 of 3 to Wren; 1 has no face", or why nothing joined. The
 * waiting note follows when there is one.
 */
export function assignmentMessage(outcome, name) {
  if (!outcome.joined) return noFaceNote(outcome);
  const head = outcome.noFace
    ? `Assigned ${outcome.joined} of ${outcome.total} to ${name}`
    : `Assigned to ${name}`;
  return [head, noFaceNote(outcome), waitingNote(outcome)]
    .filter(Boolean)
    .join("; ");
}
