import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { useVersionCheck } from "./useVersionCheck.js";

// jsdom has no Worker. What the request carries in a real browser is checked in
// e2e/specs/telemetry-consent.spec.js.
const workers = [];
class FakeWorker {
  constructor() {
    this.postMessage = vi.fn();
    this.terminate = vi.fn();
    workers.push(this);
  }
}

function mountCheck() {
  let api;
  mount({
    setup() {
      api = useVersionCheck("docker", true);
      return () => null;
    },
  });
  return api;
}

describe("the answer of the update check", () => {
  beforeEach(() => {
    workers.length = 0;
    localStorage.clear();
    vi.stubGlobal("Worker", FakeWorker);
    vi.spyOn(console, "warn").mockImplementation(() => {});
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("offers the newer version and ends the worker", async () => {
    const api = mountCheck();
    const [worker] = workers;
    expect(worker.postMessage.mock.calls[0][0]).toMatch(
      /^https:\/\/pixlstash\.dev\/latest-version\/.+\/docker\.json$/,
    );

    worker.onmessage({ data: { body: { version: "999.0.0" } } });
    await vi.waitFor(() => expect(api.latestVersion.value).toBe("999.0.0"));
    expect(worker.terminate).toHaveBeenCalled();
  });

  it.each([
    ["the request fails", (w) => w.onmessage({ data: { error: "offline" } })],
    ["the worker cannot start", (w) => w.onerror({ message: "blocked" })],
  ])("offers nothing when %s", async (_case, fail) => {
    const api = mountCheck();
    fail(workers[0]);
    await vi.waitFor(() => expect(console.warn).toHaveBeenCalled());
    expect(api.latestVersion.value).toBeNull();
    expect(workers[0].terminate).toHaveBeenCalled();
  });
});
