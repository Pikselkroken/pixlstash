import { describe, expect, it } from "vitest";
import {
  assignmentMessage,
  faceAssignmentOutcome,
  idsThatJoined,
} from "./faceAssignment.js";

describe("faceAssignment", () => {
  it("counts a picture waiting for face detection as joined", () => {
    const outcome = faceAssignmentOutcome({
      assigned_picture_ids: [1],
      pending_picture_ids: [2],
      no_face_picture_ids: [3],
      left_out_picture_ids: [3],
    });
    expect(outcome).toMatchObject({ joined: 2, noFace: 1, total: 3 });
    expect(idsThatJoined(["1", "2", "3"], outcome)).toEqual(["1", "2"]);
    expect(assignmentMessage(outcome, "Wren")).toBe(
      "Assigned 2 of 3 to Wren; 1 has no face; 1 picture waits for face detection",
    );
  });

  it("says when pictures wait for face detection", () => {
    const outcome = faceAssignmentOutcome({ pending_picture_ids: [2, 4] });
    expect(assignmentMessage(outcome, "Wren")).toBe(
      "Assigned to Wren; 2 pictures wait for face detection",
    );
    expect(
      assignmentMessage(
        faceAssignmentOutcome({ assigned_picture_ids: [1] }),
        "Wren",
      ),
    ).toBe("Assigned to Wren");
  });

  // A stack leaves Unassigned once any member joins (stack-atomic), so a
  // collapsed stack whose cover has no face still loses its tile.
  it("keeps a faceless cover whose stack partner joined", () => {
    const outcome = faceAssignmentOutcome({
      assigned_picture_ids: [11],
      no_face_picture_ids: [10],
      left_out_picture_ids: [],
    });
    expect(idsThatJoined(["10"], outcome)).toEqual(["10"]);
    expect(assignmentMessage(outcome, "Wren")).toBe(
      "Assigned 1 of 2 to Wren; 1 has no face",
    );
  });

  it("says no face was found when nothing joined", () => {
    const outcome = faceAssignmentOutcome({ no_face_picture_ids: [3] });
    expect(assignmentMessage(outcome, "Wren")).toBe(
      "No face found in this picture",
    );
  });

  // The route leaves out a picture that is no longer in the library.
  it("says the pictures are gone when the answer lists none", () => {
    expect(assignmentMessage(faceAssignmentOutcome({}), "Wren")).toBe(
      "These pictures are no longer in the library",
    );
  });
});
