// A Guide page opens without signing in; everything else still asks.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { ref } from "vue";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
const client = vi.hoisted(() => ({
  apiClient: { get: vi.fn(), post: vi.fn(), interceptors: {} },
  checkSession: vi.fn(),
  activateShareToken: vi.fn(),
  onSessionReset: vi.fn(() => () => {}),
}));
vi.mock("../../utils/apiClient", async () => ({
  ...client,
  isAuthenticated: ref(false),
  isReadOnly: ref(false),
  sessionContext: ref(null),
  BACKEND_URL: "",
}));
vi.mock("../../api/session", () => ({
  // As the server refuses a share link it no longer takes.
  getSessionContext: vi.fn(async () => {
    throw Object.assign(new Error("expired"), { response: { status: 401 } });
  }),
}));
vi.mock("../views/LoginScreen.vue", () => ({
  default: { template: '<div data-testid="login" />' },
}));

import Root from "../../Root.vue";
import { isAuthenticated } from "../../utils/apiClient";

const scrolled = [];

async function open(address, status = "invalid") {
  window.history.replaceState({}, "", address);
  client.checkSession.mockResolvedValue({ status });
  isAuthenticated.value = false;
  const app = { template: '<div data-testid="app" />' };
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/", name: "all-pictures", component: app },
      { path: "/guide", name: "guide", component: app },
      { path: "/guide/:concept", name: "guide-concept", component: app },
    ],
  });
  await router.push(address);
  const wrapper = mount(Root, {
    attachTo: document.body,
    global: { plugins: [router], stubs: { Tooltip: true } },
  });
  await vi.dynamicImportSettled();
  await flushPromises();
  return { wrapper, router };
}

const has = (wrapper, id) => wrapper.find(`[data-testid="${id}"]`).exists();

beforeEach(() => {
  setActivePinia(createPinia());
  document.body.innerHTML = "";
  scrolled.length = 0;
  Element.prototype.scrollIntoView = function () {
    scrolled.push(this.id);
  };
});

describe("the Guide without signing in", () => {
  it("shows the concept, opened on the task the link asked for, and asks the server nothing", async () => {
    const { wrapper } = await open(
      "/guide/build-workflows?view=docs&task=face-detailer",
    );
    expect(has(wrapper, "login")).toBe(false);
    expect(has(wrapper, "app")).toBe(false);
    expect(wrapper.find("h1").text()).toBe("Build your own workflows");
    expect(scrolled).toEqual(["guide-docs-face-detailer"]);
    expect(client.apiClient.get).not.toHaveBeenCalled();
    expect(client.apiClient.post).not.toHaveBeenCalled();
  });

  it.each(["/", "/guide"])("still asks for sign-in at %s", async (address) => {
    const { wrapper } = await open(address);
    expect(has(wrapper, "login")).toBe(true);
    expect(has(wrapper, "public-guide")).toBe(false);
  });

  it("asks for sign-in for a concept there is none of", async () => {
    const { wrapper, router } = await open("/guide/nothing");
    expect(router.currentRoute.value.path).toBe("/");
    expect(has(wrapper, "login")).toBe(true);
  });

  it("leaves the app to somebody signed in", async () => {
    const { wrapper } = await open("/guide/build-workflows", "ok");
    expect(has(wrapper, "app")).toBe(true);
    expect(has(wrapper, "public-guide")).toBe(false);
  });

  it("opens when the server does not answer the session check", async () => {
    const { wrapper } = await open("/guide/build-workflows", "unreachable");
    expect(has(wrapper, "public-guide")).toBe(true);
    expect(has(wrapper, "login")).toBe(false);
  });

  it("says a share link has expired rather than hide that behind the page", async () => {
    const { wrapper } = await open("/guide/build-workflows?token=example-token");
    expect(has(wrapper, "login")).toBe(true);
  });
});
