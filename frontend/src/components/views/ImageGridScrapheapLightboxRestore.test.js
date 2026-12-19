// Restore in the Scrapheap lightbox. A restore that works takes the picture
// out of the Scrapheap, so the lightbox steps to the next picture the way a
// delete made there does, and closes only when none is left. A restore the
// server refuses changes nothing: the tile and the lightbox stay, and the
// error is shown.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { useSortStore } from "../../stores/useSortStore";
import { useNoticeStore } from "../../stores/useNoticeStore";

const apiGet = vi.fn();
const apiPost = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref, computed } = await import("vue");
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
    onSessionReset: () => () => {},
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: ref(true),
    isReadOnly: computed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext: ref({ scope: "ALL" }),
    setRequestClientId: vi.fn(),
    API_BASE_URL: "/api/v1",
  };
});
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(async () => {}),
    replace: vi.fn(async () => {}),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

// The lightbox as far as a restore reaches into it. `removePictures` answers
// whether a picture is left to show.
const removePictures = vi.fn(() => true);
const Lightbox = {
  render: () => null,
  methods: { removePictures },
};

function restoreCalls() {
  return apiPost.mock.calls.filter(([url]) =>
    String(url ?? "").includes("/pictures/scrapheap/restore"),
  );
}

function errorKeys() {
  return useNoticeStore().notices.map((n) => n.key);
}

/** The Scrapheap with two tiles and the lightbox open on the second. */
async function openScrapheapLightbox() {
  useSelectionStore().selectedCharacter = "SCRAPHEAP";
  useSortStore().selectedSort = "DATE";
  const wrapper = mount(ImageGrid, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      stubs: { Lightbox },
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
  });
  await flushPromises();
  wrapper.vm.allGridImages = [
    { id: 1, idx: 0 },
    { id: 2, idx: 1 },
  ];
  wrapper.vm.lightboxOpen = true;
  wrapper.vm.lightboxCtxImage = { id: 2 };
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiPost.mockReset();
  removePictures.mockReset();
  removePictures.mockReturnValue(true);
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPost.mockResolvedValue({ data: {} });
});

describe("Restore in the Scrapheap lightbox", () => {
  it("changes nothing when the restore fails", async () => {
    const wrapper = await openScrapheapLightbox();
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    apiPost.mockRejectedValue(new Error("Internal Server Error"));
    try {
      await wrapper.vm.handleLightboxScrapheapRestore();
      await flushPromises();

      expect(restoreCalls()).toHaveLength(1);
      expect(errorKeys()).toContain("scrapheap-restore-lightbox");
      expect(wrapper.vm.allGridImages.map((card) => card.id)).toEqual([1, 2]);
      expect(wrapper.vm.lightboxOpen).toBe(true);
      expect(removePictures).not.toHaveBeenCalled();
      expect(wrapper.emitted("refresh-sidebar")).toBeUndefined();
    } finally {
      consoleError.mockRestore();
      wrapper.unmount();
    }
  });

  it("steps to the next picture when the restore works", async () => {
    const wrapper = await openScrapheapLightbox();
    try {
      await wrapper.vm.handleLightboxScrapheapRestore();
      await flushPromises();

      expect(restoreCalls()).toHaveLength(1);
      expect(removePictures).toHaveBeenCalledWith([2]);
      expect(wrapper.vm.lightboxOpen).toBe(true);
      expect(wrapper.emitted("refresh-sidebar")).toHaveLength(1);
    } finally {
      wrapper.unmount();
    }
  });

  it("closes when the restored picture was the last one", async () => {
    const wrapper = await openScrapheapLightbox();
    removePictures.mockReturnValue(false);
    try {
      await wrapper.vm.handleLightboxScrapheapRestore();
      await flushPromises();

      expect(removePictures).toHaveBeenCalledWith([2]);
      expect(wrapper.vm.lightboxOpen).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });
});
