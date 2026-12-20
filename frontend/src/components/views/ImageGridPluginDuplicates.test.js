// A filter whose output the library already holds.
//
// Re-running a deterministic filter reproduces a byte-identical image, the
// importer refuses it as a duplicate, and no picture is created. Nothing on the
// grid moves, so the only thing separating that from a filter that silently did
// nothing is the notice asserted here.
//
// Driven through `handlePluginRunRequest` - the handler behind `@run-plugin`,
// which is what both the selection bar and the lightbox emit. Calling the inner
// function directly would assert against an argument shape no caller produces.
//
// Two things beyond the sentence are pinned, because both are wrong by default:
// the level (an `error` is sticky and would leave the card on screen) and the
// key (a global one lets the next plugin's run overwrite this text while
// wearing a count badge that then contradicts it).

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";
import { useNoticeStore } from "../../stores/useNoticeStore.js";

const apiGet = vi.fn();
const apiPost = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: makeRef(true),
    isReadOnly: makeComputed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext: makeRef({ scope: "ALL" }),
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
    push: vi.fn(),
    replace: vi.fn(),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

/** Keyed by plugin name - what `POST /pictures/plugins/{name}` answers. */
let pluginResponses = {};

const showRunResult = vi.fn();
const showPicture = vi.fn();
const removePictures = vi.fn();

function mountGrid() {
  const wrapper = mount(ImageGrid, {
    shallow: true,
    global: {
      // The lightbox, as far as a finished filter run reaches into it.
      stubs: {
        Lightbox: {
          name: "Lightbox",
          template: "<div />",
          methods: { showRunResult, showPicture, removePictures },
        },
      },
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: { backendUrl: "/api/v1" },
  });
  return wrapper;
}

/** Emit what SelectionBar/Lightbox emit, and let the run settle. */
async function runPlugin(wrapper, pluginName, pictureIds = [42], extra = {}) {
  // Let the mount's own registry fetch land first, so the run reads the same
  // plugin list the menus do.
  for (let i = 0; i < 4; i++) await new Promise((r) => setTimeout(r, 0));
  wrapper.vm.handlePluginRunRequest({
    pluginName,
    pictureIds,
    parameters: {},
    ...extra,
  });
  for (let i = 0; i < 4; i++) await new Promise((r) => setTimeout(r, 0));
}

function notices() {
  return useNoticeStore().notices;
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiPost.mockReset();
  apiGet.mockImplementation(async (url) => {
    // The registry the plugin menus render from: the user picked "Auto Crop",
    // so that is the name they are owed back.
    if (String(url ?? "").endsWith("/pictures/plugins")) {
      return {
        data: {
          plugins: [
            { name: "auto_crop", display_name: "Auto Crop" },
            { name: "blur", display_name: "Blur" },
          ],
        },
      };
    }
    return { data: { pictures: [], count: 0, total: 0 } };
  });
  apiPost.mockImplementation(async (url) => {
    const match = /\/pictures\/plugins\/([^/?]+)/.exec(String(url ?? ""));
    if (match) return { data: pluginResponses[match[1]] ?? {} };
    return { data: {} };
  });
  pluginResponses = {};
  showRunResult.mockReset();
  showPicture.mockReset();
  removePictures.mockReset();
});

describe("ImageGrid - plugin run whose output already exists", () => {
  it("says so, by the plugin's display name, when the output was a duplicate", async () => {
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [],
      duplicate_picture_ids: [7],
      output_picture_ids: [7],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop");

    expect(notices()).toHaveLength(1);
    expect(notices()[0].text).toBe(
      "Auto Crop: 1 image is already in your library",
    );
    // Not `error`: nothing failed, and an error card carries no dismiss timer.
    expect(notices()[0].level).toBe("info");
    expect(notices()[0].timeout).toBeGreaterThan(0);
    wrapper.unmount();
  });

  it("counts pictures, not outputs", async () => {
    // The backend walks output hashes, so two sources that filter down to the
    // same image name the same picture id twice. One picture, one image.
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [],
      duplicate_picture_ids: [7, 7],
      output_picture_ids: [7, 7],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop", [42, 43]);

    expect(notices()[0].text).toBe(
      "Auto Crop: 1 image is already in your library",
    );
    wrapper.unmount();
  });

  it("reports the duplicates in a run that also created something", async () => {
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [9],
      duplicate_picture_ids: [7, 8],
      output_picture_ids: [9, 7, 8],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop", [42, 43, 44]);

    expect(notices()[0].text).toBe(
      "Auto Crop: 2 images are already in your library",
    );
    wrapper.unmount();
  });

  it("says nothing when every output was new", async () => {
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [9],
      duplicate_picture_ids: [],
      output_picture_ids: [9],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop");

    expect(notices()).toEqual([]);
    wrapper.unmount();
  });

  it("says nothing when the field is absent altogether", async () => {
    // An older backend, or any response that simply does not carry the list.
    pluginResponses.auto_crop = { status: "success", created_picture_ids: [9] };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop");

    expect(notices()).toEqual([]);
    wrapper.unmount();
  });

  it("keeps one plugin's report from overwriting another's", async () => {
    // A global key would coalesce these: the Auto Crop sentence would be
    // replaced by the Blur one and badged ×2, claiming a count it never had.
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [],
      duplicate_picture_ids: [7, 8],
      output_picture_ids: [7, 8],
    };
    pluginResponses.blur = {
      status: "success",
      created_picture_ids: [],
      duplicate_picture_ids: [11],
      output_picture_ids: [11],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop", [42, 43]);
    await runPlugin(wrapper, "blur");

    expect(notices().map((n) => n.text)).toEqual([
      "Auto Crop: 2 images are already in your library",
      "Blur: 1 image is already in your library",
    ]);
    expect(notices().map((n) => n.count)).toEqual([1, 1]);
    wrapper.unmount();
  });

  it("coalesces a repeat run of the same plugin", async () => {
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [],
      duplicate_picture_ids: [7],
      output_picture_ids: [7],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop");
    await runPlugin(wrapper, "auto_crop");

    expect(notices()).toHaveLength(1);
    expect(notices()[0].count).toBe(2);
    wrapper.unmount();
  });
});

// A plugin reads each picture's stored description as its caption. Grid rows
// carry none, so a caption sent from the grid could only be blank.
describe("ImageGrid - a plugin run's captions", () => {
  // A copy beside a result: `replace: false` reaches the server, and a run that names nothing sends no key.
  it("sends replace: false only when the run asks for a copy beside the result", async () => {
    const wrapper = mountGrid();
    await runPlugin(wrapper, "skin_detail", [41], { shownId: 42, replace: false });
    const [, copy] = apiPost.mock.calls.find(([url]) => String(url).endsWith("/pictures/plugins/skin_detail"));
    expect(copy.replace).toBe(false);
    wrapper.unmount();

    apiPost.mockClear();
    const plain = mountGrid();
    await runPlugin(plain, "blur", [42]);
    const [, body] = apiPost.mock.calls.find(([url]) => String(url).endsWith("/pictures/plugins/blur"));
    expect(body).not.toHaveProperty("replace");
    plain.unmount();
  });

  it("leaves them to the server", async () => {
    const wrapper = mountGrid();
    await runPlugin(wrapper, "blur", [42, 43]);

    const [, body] = apiPost.mock.calls.find(([url]) =>
      String(url).endsWith("/pictures/plugins/blur"),
    );
    expect(body.picture_ids).toEqual([42, 43]);
    expect(body).not.toHaveProperty("captions");
    wrapper.unmount();
  });
});

// The lightbox's filter menu asks for its result as a before / after; the
// lightbox opens it only while the reader is still on the source picture.
describe("ImageGrid - a filter run from the lightbox", () => {
  beforeEach(() => {
    pluginResponses.blur = { status: "success", created_picture_ids: [9] };
  });

  it("opens the result over the source picture", async () => {
    const wrapper = mountGrid();
    wrapper.vm.lightboxOpen = true;
    await runPlugin(wrapper, "blur", [42], { compare: true });

    expect(showRunResult).toHaveBeenCalledWith("9", 42, null);
    expect(showPicture).not.toHaveBeenCalled();
    expect(wrapper.vm.lightboxImageId).not.toBe("9");
    wrapper.unmount();
  });

  it("only moves to the result of a run on several pictures", async () => {
    const wrapper = mountGrid();
    wrapper.vm.lightboxOpen = true;
    await runPlugin(wrapper, "blur", [42, 43], { compare: true });

    expect(showRunResult).not.toHaveBeenCalled();
    // Through the lightbox, which reads the new picture in: it is in none of
    // its lists yet, so a bare `lightboxImageId` move would show nothing new.
    expect(showPicture).toHaveBeenCalledWith("9");
    wrapper.unmount();
  });

  it("only moves to the result for any other run", async () => {
    const wrapper = mountGrid();
    wrapper.vm.lightboxOpen = true;
    await runPlugin(wrapper, "blur");

    expect(showRunResult).not.toHaveBeenCalled();
    // Through the lightbox, which reads the new picture in: it is in none of
    // its lists yet, so a bare `lightboxImageId` move would show nothing new.
    expect(showPicture).toHaveBeenCalledWith("9");
    wrapper.unmount();
  });
});

// Skin detail sends the results it replaced to the Scrapheap. The lightbox
// still held them as stack members, so its stack arrows stayed hidden.
describe("ImageGrid - a Skin detail run that replaced an earlier result", () => {
  it("drops the replaced result from the lightbox once the new one shows", async () => {
    const order = [];
    let shown;
    showRunResult.mockImplementation(
      () =>
        new Promise((resolve) => {
          shown = () => {
            order.push("shown");
            resolve();
          };
        }),
    );
    removePictures.mockImplementation(() => order.push("removed"));
    pluginResponses.skin_detail = {
      status: "success",
      created_picture_ids: [9],
      replaced_picture_ids: [8],
    };
    const wrapper = mountGrid();
    wrapper.vm.lightboxOpen = true;
    await runPlugin(wrapper, "skin_detail", [42], {
      compare: true,
      shownId: 8,
    });

    expect(showRunResult).toHaveBeenCalledWith("9", 8, null);
    // Dropping the picture on screen first would step away from it, and the
    // lightbox would then refuse to move to the result.
    expect(removePictures).not.toHaveBeenCalled();
    shown();
    for (let i = 0; i < 4; i++) await new Promise((r) => setTimeout(r, 0));
    expect(removePictures).toHaveBeenCalledWith([8]);
    expect(order).toEqual(["shown", "removed"]);
    wrapper.unmount();
  });

  it("leaves the lightbox alone when nothing was replaced", async () => {
    pluginResponses.blur = { status: "success", created_picture_ids: [9] };
    const wrapper = mountGrid();
    wrapper.vm.lightboxOpen = true;
    await runPlugin(wrapper, "blur", [42], { compare: true });

    expect(removePictures).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});

// A filter installed in Settings (#3297). The server loads a new image filter
// the next time its list is read, and nothing tells the grid when an install
// ends: the pane may be closed by then, or in another window. So every menu
// that offers Filters… reads the list again as it opens.
describe("ImageGrid - a filter installed in Settings", () => {
  const listReads = () =>
    apiGet.mock.calls.filter(([url]) =>
      String(url ?? "").endsWith("/pictures/plugins"),
    ).length;
  const settle = async () => {
    for (let i = 0; i < 4; i++) await new Promise((r) => setTimeout(r, 0));
  };
  const listedNames = (wrapper) =>
    wrapper.vm.availablePlugins.map((plugin) => plugin.name);
  // The server now lists a filter installed since the grid mounted.
  const serveSepiaToo = () => {
    const served = apiGet.getMockImplementation();
    apiGet.mockImplementation(async (url) => {
      const answer = await served(url);
      if (!String(url ?? "").endsWith("/pictures/plugins")) return answer;
      const plugins = [...answer.data.plugins, { name: "sepia" }];
      return { data: { plugins } };
    });
  };

  it("shows in each Filters menu the next time it opens", async () => {
    const wrapper = mountGrid();
    await settle();
    const before = listReads();
    serveSepiaToo();

    // The right-click menu.
    wrapper.vm.contextMenuVisible = true;
    await settle();
    expect(listReads()).toBe(before + 1);
    expect(listedNames(wrapper)).toEqual(["auto_crop", "blur", "sepia"]);
    wrapper.vm.contextMenuVisible = false;
    await settle();

    // The selection pill's ⋯ menu.
    wrapper.vm.toolbarSelectionMenuOpen = true;
    await settle();
    expect(listReads()).toBe(before + 2);

    // The lightbox's Filters menu.
    wrapper.findComponent({ name: "Lightbox" }).vm.$emit("filters-menu-open");
    await settle();
    expect(listReads()).toBe(before + 3);
    wrapper.unmount();
  });

  it("keeps the list it has when the read fails", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const wrapper = mountGrid();
    await settle();
    const served = apiGet.getMockImplementation();
    apiGet.mockImplementation(async (url) => {
      if (String(url ?? "").endsWith("/pictures/plugins")) {
        throw new Error("network down");
      }
      return served(url);
    });

    wrapper.vm.contextMenuVisible = true;
    await settle();

    expect(listedNames(wrapper)).toEqual(["auto_crop", "blur"]);
    expect(warn).toHaveBeenCalledWith(
      expect.stringContaining("Failed to load image plugins"),
      expect.any(Error),
    );
    warn.mockRestore();
    wrapper.unmount();
  });
});
