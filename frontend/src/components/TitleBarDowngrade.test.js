// The dev-build Downgrade button: it asks first, and once the server has closed
// the library it leaves a message nobody can dismiss.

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
vi.mock("../api/libraries", () => ({
  downgradeActiveLibrary: (...args) => downgradeActiveLibrary(...args),
}));

const confirmMock = vi.fn();
vi.mock("../composables/useConfirm", () => ({
  useConfirm: () => ({ confirm: confirmMock }),
}));

const noticeError = vi.fn();
vi.mock("../stores/useNoticeStore", () => ({
  useNoticeStore: () => ({ error: noticeError }),
}));

import TitleBarDowngrade from "./TitleBarDowngrade.vue";

function mountButton() {
  return mount(TitleBarDowngrade, { props: { version: "2.0.4" } });
}

describe("TitleBarDowngrade", () => {
  beforeEach(() => {
    downgradeActiveLibrary.mockReset();
    confirmMock.mockReset();
    noticeError.mockReset();
  });

  it("names the release it goes back to", () => {
    const wrapper = mountButton();
    expect(
      wrapper.get('[data-testid="titlebar-downgrade"]').attributes("aria-label"),
    ).toBe("Downgrade your library to v2.0.4");
  });

  it("does nothing when the question is cancelled", async () => {
    confirmMock.mockResolvedValue(false);
    const wrapper = mountButton();
    await wrapper.get('[data-testid="titlebar-downgrade"]').trigger("click");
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
    const wrapper = mountButton();
    await wrapper.get('[data-testid="titlebar-downgrade"]').trigger("click");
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
    const wrapper = mountButton();
    await wrapper.get('[data-testid="titlebar-downgrade"]').trigger("click");
    await flushPromises();
    expect(noticeError).toHaveBeenCalledWith("This library is busy");
    expect(wrapper.find(".dialog-stub").exists()).toBe(false);
  });
});
