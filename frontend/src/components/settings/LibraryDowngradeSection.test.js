// Settings › Libraries' Downgrade control: shown only when the server names a
// release, it asks first, and once the server has closed the library it leaves
// a message nobody can dismiss.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  VTooltip: {
    name: "VTooltip",
    props: ["text"],
    setup:
      (_p, { slots }) =>
      () =>
        slots.activator?.({ props: {} }),
  },
  VDialog: {
    name: "v-dialog",
    props: ["modelValue"],
    template: '<div v-if="modelValue" class="dialog-stub"><slot /></div>',
  },
}));

const downgradeActiveLibrary = vi.fn();
const fetchDowngradeTarget = vi.fn();
vi.mock("../../api/libraries", () => ({
  downgradeActiveLibrary: (...args) => downgradeActiveLibrary(...args),
  fetchDowngradeTarget: (...args) => fetchDowngradeTarget(...args),
}));

const confirmMock = vi.fn();
vi.mock("../../composables/useConfirm", () => ({
  useConfirm: () => ({ confirm: confirmMock }),
}));

const noticeError = vi.fn();
vi.mock("../../stores/useNoticeStore", () => ({
  useNoticeStore: () => ({ error: noticeError }),
}));

import LibraryDowngradeSection from "./LibraryDowngradeSection.vue";

async function mountSection(target = "2.0.4") {
  fetchDowngradeTarget.mockResolvedValue(target);
  const wrapper = mount(LibraryDowngradeSection);
  await flushPromises();
  return wrapper;
}

describe("LibraryDowngradeSection", () => {
  beforeEach(() => {
    downgradeActiveLibrary.mockReset();
    fetchDowngradeTarget.mockReset();
    confirmMock.mockReset();
    noticeError.mockReset();
  });

  it("names the release it goes back to", async () => {
    const wrapper = await mountSection();
    expect(wrapper.get('[data-testid="settings-downgrade"]').text()).toContain(
      "Downgrade to v2.0.4",
    );
  });

  it("shows nothing when the server names no release", async () => {
    const wrapper = await mountSection("");
    expect(wrapper.find('[data-testid="settings-downgrade"]').exists()).toBe(false);
  });

  it("shows nothing when the version cannot be read", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    fetchDowngradeTarget.mockRejectedValue(new Error("offline"));
    const wrapper = mount(LibraryDowngradeSection);
    await flushPromises();
    expect(wrapper.find('[data-testid="settings-downgrade"]').exists()).toBe(false);
    warn.mockRestore();
  });

  it("does nothing when the question is cancelled", async () => {
    confirmMock.mockResolvedValue(false);
    const wrapper = await mountSection();
    await wrapper.get('[data-testid="settings-downgrade"]').trigger("click");
    await flushPromises();
    expect(confirmMock.mock.calls[0][0].title).toContain("v2.0.4");
    expect(downgradeActiveLibrary).not.toHaveBeenCalled();
    expect(wrapper.find(".dialog-stub").exists()).toBe(false);
  });

  it("downgrades once confirmed and says to start the old version", async () => {
    confirmMock.mockResolvedValue(true);
    downgradeActiveLibrary.mockResolvedValue({
      version: "2.0.4",
      backup: "/home/me/pictures/vault.db.before-downgrade-to-2.0.4-x",
    });
    const wrapper = await mountSection();
    await wrapper.get('[data-testid="settings-downgrade"]').trigger("click");
    await flushPromises();
    expect(downgradeActiveLibrary).toHaveBeenCalledTimes(1);
    const text = wrapper.get(".dialog-stub").text();
    expect(text).toContain("start PixlStash v2.0.4");
    // The file name only: the folder is the library's own.
    expect(text).toContain("saved beside it as vault.db.before-downgrade-to-2.0.4-x");
    expect(text).not.toContain("/home/me");
  });

  it("reports a refusal and shows no done message", async () => {
    confirmMock.mockResolvedValue(true);
    downgradeActiveLibrary.mockRejectedValue({
      response: { data: { detail: "This library is busy" } },
    });
    const wrapper = await mountSection();
    await wrapper.get('[data-testid="settings-downgrade"]').trigger("click");
    await flushPromises();
    expect(noticeError).toHaveBeenCalledWith("This library is busy");
    expect(wrapper.find(".dialog-stub").exists()).toBe(false);
  });
});
