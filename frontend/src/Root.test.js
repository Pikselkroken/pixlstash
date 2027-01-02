// The start screen's reason for showing the login form: a refused credential
// and a server that did not answer are different problems for the reader.

import { afterEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createMemoryHistory, createRouter } from "vue-router";

vi.mock("./utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    activateShareToken: vi.fn(),
    checkLoginStatus: vi.fn().mockResolvedValue({ needs_registration: false }),
    checkSession: vi.fn(),
    isAuthenticated: ref(false),
    login: vi.fn(),
    sessionContext: ref(null),
  };
});

vi.mock("./api/session", () => ({ getSessionContext: vi.fn() }));

import {
  checkSession,
  isAuthenticated,
  sessionContext,
} from "./utils/apiClient";
import { getSessionContext } from "./api/session";
import Root from "./Root.vue";

async function mountRoot() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/", component: { template: "<div />" } }],
  });
  await router.push("/");
  const wrapper = mount(Root, {
    global: { plugins: [router], stubs: { "v-icon": true } },
  });
  await flushPromises();
  return wrapper;
}

describe("Root start screen", () => {
  afterEach(() => {
    window.history.replaceState(null, "", "/");
    isAuthenticated.value = false;
    sessionContext.value = null;
  });

  it("says the server could not be reached when the session check fails", async () => {
    checkSession.mockResolvedValueOnce({ status: "unreachable" });
    const wrapper = await mountRoot();

    expect(wrapper.text()).toContain("The server could not be reached.");
  });

  it("does not call a share link expired when the server did not answer", async () => {
    window.history.replaceState(null, "", "/?token=share-secret");
    getSessionContext.mockRejectedValueOnce(
      Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" }),
    );
    const wrapper = await mountRoot();

    expect(wrapper.text()).toContain("The server could not be reached.");
  });

  // 503 is a server that is switching the library, 429 a proxy in front of it.
  it.each([
    [401, "The share link is invalid or has expired."],
    [403, "The share link is invalid or has expired."],
    [429, "The server could not be reached."],
    [503, "The server could not be reached."],
  ])(
    "calls a share link invalid only when it is refused: %i",
    async (status, said) => {
      window.history.replaceState(null, "", "/?token=share-secret");
      getSessionContext.mockRejectedValueOnce(
        Object.assign(new Error(`Request failed with status code ${status}`), {
          response: { status, data: { detail: "The server's own reason." } },
        }),
      );
      const wrapper = await mountRoot();

      expect(wrapper.text()).toContain(said);
    },
  );

  it("says why when a share link ends while its tab is open", async () => {
    window.history.replaceState(null, "", "/?token=test-share-token");
    getSessionContext.mockResolvedValueOnce({ scope: "READ" });
    const wrapper = await mountRoot();
    expect(isAuthenticated.value).toBe(true);

    isAuthenticated.value = false;
    await flushPromises();
    expect(wrapper.text()).toContain("The share link is invalid or has expired.");

    // Signing in drops the link, so a later sign-out has no reason to give.
    sessionContext.value = null;
    isAuthenticated.value = true;
    await flushPromises();
    isAuthenticated.value = false;
    await flushPromises();
    expect(wrapper.find(".login-screen").exists()).toBe(true);
    expect(wrapper.find(".token-error-banner").exists()).toBe(false);
  });
});
