// "Restore selected" in the two selection menus, in the Scrapheap.
//
// Restoring puts pictures back in the library. It undoes a delete, so it must
// not wear the danger style that Delete forever wears beside it.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount } from "@vue/test-utils";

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

vi.mock("../../api/snapshots", () => ({
  hashCompareSnapshot: vi.fn(),
}));

import SelectionMenu from "./SelectionMenu.vue";
import ImageGridContextMenu from "../widgets/ImageGridContextMenu.vue";

const stubs = {
  Tooltip: true,
  "v-icon": { template: "<i><slot /></i>" },
  teleport: true,
  AddToEntityControl: true,
};

const MENUS = [
  {
    name: "SelectionMenu.vue",
    mountMenu: () =>
      mount(SelectionMenu, {
        props: {
          open: true,
          selectedCount: 2,
          selectedImageIds: ["10", "11"],
          isReadOnly: false,
          isScrapheapView: true,
        },
        global: { stubs },
      }),
  },
  {
    name: "ImageGridContextMenu.vue",
    mountMenu: () =>
      mount(ImageGridContextMenu, {
        props: {
          visible: true,
          selectedImageIds: ["10", "11"],
          scrapheapPicturesId: "SCRAPHEAP",
          selectedCharacter: "SCRAPHEAP",
          backendUrl: "http://x",
        },
        global: { stubs },
      }),
  },
];

function rowByText(wrapper, text) {
  return wrapper
    .findAll("button.ctx-item")
    .find((button) => button.text().toLowerCase().includes(text));
}

beforeEach(() => {
  setActivePinia(createPinia());
});

describe.each(MENUS)("$name in the Scrapheap", ({ mountMenu }) => {
  it("draws Restore selected as an ordinary row, and Delete forever as danger", () => {
    const wrapper = mountMenu();

    const restore = rowByText(wrapper, "restore selected");
    expect(restore).toBeDefined();
    expect(restore.classes()).not.toContain("ctx-item--danger");
    expect(restore.text()).toContain("mdi-backup-restore");

    const purge = rowByText(wrapper, "permanently delete");
    expect(purge.classes()).toContain("ctx-item--danger");
  });
});
