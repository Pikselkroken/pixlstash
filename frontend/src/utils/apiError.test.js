import { describe, it, expect } from "vitest";
import {
  detailOr,
  errorDetail,
  errorMessage,
  noServerAnswer,
} from "./apiError";

const err = (detail, status) => ({ response: { data: { detail }, status } });

// axios's shape for a request that never reached the server.
const offline = () =>
  Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" });

const UNREACHABLE = "The PixlStash server could not be reached.";

describe("errorDetail", () => {
  it("returns the server's sentence, trimmed", () => {
    expect(errorDetail(err("  A stack needs two pictures.  "))).toBe(
      "A stack needs two pictures.",
    );
  });

  it("names the sets on a structured locked-set refusal", () => {
    const detail = { code: "locked_set", sets: [{ name: "Keepers" }] };
    expect(errorDetail(err(detail, 423))).toContain("Keepers");
  });

  // The bug this module exists for: `detail || fallback` takes the OBJECT when
  // the refusal is structured, and the user reads "[object Object]".
  it("never returns a non-string", () => {
    for (const detail of [{ code: "something_else" }, [{ msg: "x" }], 42, null])
      expect(typeof errorDetail(err(detail))).toBe("string");
  });

  it("gives a structured refusal's own message", () => {
    const detail = { code: "undo_not_latest", message: " Undo back to it. " };
    expect(errorDetail(err(detail, 409))).toBe("Undo back to it.");
  });

  it("is empty when there is no response at all", () => {
    expect(errorDetail(new Error("Network Error"))).toBe("");
    expect(errorDetail(undefined)).toBe("");
  });

  // "" here left every "Couldn't X. ${errorDetail(e)}" notice with no reason
  // at all.
  it("says the server could not be reached when the request never got there", () => {
    expect(errorDetail(offline())).toBe(UNREACHABLE);
  });
});

describe("errorMessage", () => {
  it("prefers the server, then the transport, then the caller's copy", () => {
    expect(errorMessage(err("Refused."), "fallback")).toBe("Refused.");
    expect(errorMessage(new Error("Network Error"), "fallback")).toBe(
      "Network Error",
    );
    expect(errorMessage({}, "Could not save.")).toBe("Could not save.");
  });

  // The reason alone lost what failed: "The PixlStash server could not be
  // reached." said nothing about which action did not happen.
  it("names the action first when the server never answered", () => {
    expect(errorMessage(offline(), "Could not save.")).toBe(
      `Could not save. ${UNREACHABLE}`,
    );
    expect(errorMessage(offline(), "Failed to add")).toBe(
      `Failed to add. ${UNREACHABLE}`,
    );
    expect(errorMessage(offline())).toBe(UNREACHABLE);
  });

  it("leaves an answer from the server as it was", () => {
    expect(errorMessage(err("Refused.", 409), "Could not save.")).toBe(
      "Refused.",
    );
    const bare = Object.assign(
      new Error("Request failed with status code 500"),
      {
        response: { status: 500, data: {} },
      },
    );
    expect(errorMessage(bare, "Could not save.")).toBe(
      "Request failed with status code 500",
    );
  });
});

describe("detailOr", () => {
  it("names the action first when the server never answered", () => {
    expect(detailOr(offline(), "Could not browse this folder.")).toBe(
      `Could not browse this folder. ${UNREACHABLE}`,
    );
  });

  it("gives the server's reason alone when it answered", () => {
    expect(detailOr(err("That folder is outside the library.", 400), "x")).toBe(
      "That folder is outside the library.",
    );
    const detail = { code: "undo_not_latest", message: "Undo back to it." };
    expect(detailOr(err(detail, 409), "x")).toBe("Undo back to it.");
  });

  // An answer with no usable reason, or an error that is not a request
  // failure at all, reads the caller's sentence and nothing else.
  it("falls back to the caller's sentence when there is no reason", () => {
    expect(detailOr(err({ code: "other" }, 500), "Could not save.")).toBe(
      "Could not save.",
    );
    expect(detailOr(new Error("Network Error"), "Could not save.")).toBe(
      "Could not save.",
    );
  });
});

describe("noServerAnswer", () => {
  it("reads PixlStash's own 503 as an answer and a proxy's as none", () => {
    const refusal = "PixlStash has no verified open library. Restart the server.";
    expect(noServerAnswer(err(refusal, 503))).toBe(false);
    const proxy = { response: { status: 503, data: "<html>503</html>" } };
    expect(noServerAnswer(proxy)).toBe(true);
  });
});
