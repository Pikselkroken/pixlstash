// The `placement="right"` flyout opens on hover without taking focus. Typing,
// or a click on its row, then goes to the search box (#4068).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    apiClient: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
    isReadOnly: ref(false),
    onSessionReset: () => () => {},
    sessionContext: ref(null),
  };
});
vi.mock("../../api/projects", () => ({
  listProjects: vi.fn(async () => []),
  getProjectMembership: vi.fn(async () => ({})),
}));

import AddToEntityControl from "./AddToEntityControl.vue";

describe("a flyout opened by hover", () => {
  let wrapper;
  let shortcut;

  beforeEach(async () => {
    setActivePinia(createPinia());
    shortcut = vi.fn();
    window.addEventListener("keydown", shortcut);
    wrapper = mount(AddToEntityControl, {
      props: { type: "project", subjectIds: ["10"], placement: "right" },
      global: { stubs: { "v-icon": true, Tooltip: true, teleport: true } },
      attachTo: document.body,
    });
    await wrapper.trigger("mouseenter");
    await flushPromises();
  });

  afterEach(() => {
    window.removeEventListener("keydown", shortcut);
    wrapper.unmount();
    document.body.innerHTML = "";
  });

  const search = () => wrapper.find(".ate-search input").element;
  const isOpen = () => wrapper.find(".ate-menu").classes("open");
  const press = (key, init = {}, target = document.body) =>
    target.dispatchEvent(
      new KeyboardEvent("keydown", { key, bubbles: true, ...init }),
    );

  it("leaves focus alone until something is typed", () => {
    expect(isOpen()).toBe(true);
    expect(document.activeElement).toBe(document.body);
  });

  it("sends the first letter to its search box, not to the shortcuts", async () => {
    press("s");
    expect(document.activeElement).toBe(search());
    expect(shortcut).not.toHaveBeenCalled();

    // The pointer may drift off the menu while the user types.
    await wrapper.trigger("mouseleave");
    expect(isOpen()).toBe(true);
  });

  it.each([
    ["Space", " ", {}],
    ["an arrow", "ArrowDown", {}],
    ["a Ctrl shortcut", "a", { ctrlKey: true }],
  ])("leaves %s to the menu and the app", (_name, key, init) => {
    press(key, init);
    expect(document.activeElement).toBe(document.body);
    expect(shortcut).toHaveBeenCalledOnce();
  });

  it("leaves a letter typed in another text field there", () => {
    const field = document.createElement("input");
    document.body.append(field);
    field.focus();
    press("s", {}, field);
    expect(document.activeElement).toBe(field);
  });

  it("stops taking letters once the pointer has left", async () => {
    await wrapper.trigger("mouseleave");
    press("s");
    expect(document.activeElement).toBe(document.body);
    expect(shortcut).toHaveBeenCalledOnce();
  });

  it("puts the caret in the search box on a click, and closes on the next", async () => {
    await wrapper.find(".ate-btn").trigger("click");
    await flushPromises();
    expect(isOpen()).toBe(true);
    expect(document.activeElement).toBe(search());

    await wrapper.find(".ate-btn").trigger("click");
    expect(isOpen()).toBe(false);
  });
});
