// The `placement="right"` flyout (Add to project/person/set ▸ in the grid
// context menu and the selection menu) opens upwards when its row is too near
// the bottom of the window, as every `.ctx-submenu` does (`v-submenu-fit`).
// It is fixed and placed beside its row, so a host menu that scrolls on a short
// window does not clip it.

import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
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

const WINDOW_HEIGHT = 800;

/** Opens the flyout on a 32px row whose top is `rowTop`. */
async function openAt(rowTop) {
  const wrapper = mount(AddToEntityControl, {
    props: { type: "project", subjectIds: ["10"], placement: "right" },
    global: { stubs: { "v-icon": true, Tooltip: true, teleport: true } },
    attachTo: document.body,
  });
  wrapper.element.getBoundingClientRect = () => ({
    top: rowTop,
    bottom: rowTop + 32,
    left: 0,
    right: 200,
    width: 200,
    height: 32,
  });
  await wrapper.find(".ate-btn").trigger("click");
  await flushPromises();
  return wrapper.find(".ate-menu").element.style;
}

describe("the flyout near the bottom of the window", () => {
  const original = window.innerHeight;
  beforeAll(() => {
    window.innerHeight = WINDOW_HEIGHT;
  });
  afterAll(() => {
    window.innerHeight = original;
  });
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("hangs down from its row when there is room below", async () => {
    const style = await openAt(100);
    expect(style.top).toBe("100px");
    expect(style.bottom).toBe("auto");
    expect(style.left).toBe("200px");
    expect(style.maxHeight).toBe("688px");
  });

  it("opens upwards, its bottom level with the row's, when there is not", async () => {
    const style = await openAt(720);
    // Row 720-752 in an 800px window: its bottom is 48px above the window's.
    expect(style.top).toBe("auto");
    expect(style.bottom).toBe("48px");
    expect(style.left).toBe("200px");
    expect(style.maxHeight).toBe("740px");
  });
});

// As a flyout the control is a row of its host's menu; on its own it is a
// button in a toolbar, where a menu item would have no menu to belong to.
describe("the trigger's role", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it.each([
    ["right", "menuitem"],
    [undefined, undefined],
  ])("placement %s: role %s", (placement, role) => {
    const wrapper = mount(AddToEntityControl, {
      props: { type: "project", subjectIds: ["10"], placement },
      global: { stubs: { "v-icon": true, Tooltip: true, teleport: true } },
    });
    expect(wrapper.find(".ate-btn").attributes("role")).toBe(role);
  });
});

// Sideways: the flyout opens right when the whole 320px menu fits, otherwise on
// the roomier side, and is capped to the room there when neither side fits.
describe("the flyout's side in a narrow window", () => {
  const original = window.innerWidth;
  afterAll(() => {
    window.innerWidth = original;
  });
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  /** Opens the flyout on a row spanning `left`..`right` in a window `innerWidth` wide. */
  async function openSideways(left, right, innerWidth) {
    window.innerWidth = innerWidth;
    const wrapper = mount(AddToEntityControl, {
      props: { type: "set", subjectIds: ["10"], placement: "right" },
      global: { stubs: { "v-icon": true, Tooltip: true, teleport: true } },
      attachTo: document.body,
    });
    wrapper.element.getBoundingClientRect = () => ({
      top: 100,
      bottom: 132,
      left,
      right,
      width: right - left,
      height: 32,
    });
    await wrapper.find(".ate-btn").trigger("click");
    await flushPromises();
    const { style } = wrapper.find(".ate-menu").element;
    return {
      flipped: wrapper.classes("ate--flip"),
      maxWidth: style.maxWidth,
      left: style.left,
      right: style.right,
    };
  }

  it("opens right, uncapped, when the whole menu fits there", async () => {
    expect(await openSideways(100, 300, 1200)).toEqual({
      flipped: false,
      maxWidth: "",
      left: "300px",
      right: "auto",
    });
  });

  it("opens left, uncapped, when only the left side fits it", async () => {
    // Its right edge on the row's left one, 300px in from the window's.
    expect(await openSideways(700, 900, 1000)).toEqual({
      flipped: true,
      maxWidth: "",
      left: "auto",
      right: "300px",
    });
  });

  it("takes the roomier side and caps the width when neither fits", async () => {
    // 600px window, row 220..420: 212px on the left, 172px on the right.
    expect(await openSideways(220, 420, 600)).toEqual({
      flipped: true,
      maxWidth: "212px",
      left: "auto",
      right: "380px",
    });
    // The same row nearer the left: 132px left, 252px right.
    expect(await openSideways(140, 340, 600)).toEqual({
      flipped: false,
      maxWidth: "252px",
      left: "340px",
      right: "auto",
    });
  });
});
