import { describe, it, expect } from "vitest";
import { errorDetail, errorMessage, noServerAnswer } from "./apiError";

const err = (detail, status) => ({ response: { data: { detail }, status } });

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

  // axios's shape for a request that never reached the server. "" here left
  // every "Couldn't X. ${errorDetail(e)}" notice with no reason at all.
  it("says the server could not be reached when the request never got there", () => {
    const offline = Object.assign(new Error("Network Error"), {
      code: "ERR_NETWORK",
    });
    expect(errorDetail(offline)).toBe(
      "The PixlStash server could not be reached.",
    );
    expect(errorMessage(offline, "Could not save.")).toBe(
      "The PixlStash server could not be reached.",
    );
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
});

describe("noServerAnswer", () => {
  it("reads PixlStash's own 503 as an answer and a proxy's as none", () => {
    const refusal = "PixlStash has no verified open library. Restart the server.";
    expect(noServerAnswer(err(refusal, 503))).toBe(false);
    const proxy = { response: { status: 503, data: "<html>503</html>" } };
    expect(noServerAnswer(proxy)).toBe(true);
  });
});
