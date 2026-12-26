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
const apiDelete = vi.fn(async () => ({ data: {} }));

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: vi.fn(),
      put: vi.fn(),
      delete: (...args) => apiDelete(...args),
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
    newOperationBatchId: () => "batch-1",
    operationBatchHeaders: () => ({}),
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

// Named wherever a store is read. A timer of an earlier test's grid can call one
// of its stores, and that makes the earlier test's Pinia the active one again.
let pinia;

const showRunResult = vi.fn();
const showPicture = vi.fn();

function mountGrid() {
  const wrapper = mount(ImageGrid, {
    shallow: true,
    global: {
      plugins: [pinia],
      // The lightbox, as far as a finished filter run reaches into it.
      stubs: {
        Lightbox: {
          template: "<div />",
          methods: { showRunResult, showPicture, removePictures: () => true },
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
  return useNoticeStore(pinia).notices;
}

beforeEach(() => {
  pinia = createPinia();
  setActivePinia(pinia);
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

  it("shows what a successful run left out, as information, once", async () => {
    const sentence = "No ffmpeg on this install, so the filtered video has no sound.";
    pluginResponses.blur = {
      status: "success",
      created_picture_ids: [9],
      duplicate_picture_ids: [],
      output_picture_ids: [9],
      notices: [{ plugin: "blur", message: sentence }],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "blur");
    await runPlugin(wrapper, "blur");

    const shown = notices().filter((n) => n.text === sentence);
    expect(shown).toHaveLength(1);
    expect(shown[0].level).toBe("info");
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

// A filter leaves an animated picture it cannot keep whole out of the run and
// filters the rest, so the pictures it left out are named only in the answer.
describe("ImageGrid - animated pictures a plugin run left out", () => {
  const cannotKeep = "Auto Crop cannot keep the frames of an animated picture";
  const tooLarge = "the frames are too many or too large";

  it("says how many and why, beside the pictures it made", async () => {
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [9],
      duplicate_picture_ids: [],
      output_picture_ids: [9, 43, 44],
      skipped: [
        { picture_id: 43, reason: cannotKeep },
        { picture_id: 44, reason: cannotKeep },
      ],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop", [42, 43, 44]);

    expect(notices().map((n) => [n.level, n.text])).toEqual([
      ["warning", `Skipped 2 animated pictures: ${cannotKeep}`],
    ]);
    // The notice rule: one sentence of at most 120 characters.
    expect(notices()[0].text.length).toBeLessThanOrEqual(120);
    wrapper.unmount();
  });

  it("gives each reason its own count", async () => {
    pluginResponses.blur = {
      status: "success",
      created_picture_ids: [9],
      duplicate_picture_ids: [],
      output_picture_ids: [9, 43, 44, 45],
      skipped: [
        { picture_id: 43, reason: tooLarge },
        { picture_id: 44, reason: "the frames could not be read" },
        { picture_id: 45, reason: tooLarge },
      ],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "blur", [42, 43, 44, 45]);

    expect(notices().map((n) => n.text)).toEqual([
      `Skipped 2 animated pictures: ${tooLarge}`,
      "Skipped 1 animated picture: the frames could not be read",
    ]);
    expect(notices().map((n) => n.count)).toEqual([1, 1]);
    wrapper.unmount();
  });

  it("does not report a skipped picture as failed too", async () => {
    // The server lists the skipped picture's error with the real failures.
    pluginResponses.blur = {
      status: "success",
      created_picture_ids: [9],
      duplicate_picture_ids: [44],
      output_picture_ids: [9, 43, 44],
      skipped: [{ picture_id: 43, reason: tooLarge }],
      errors: [
        { index: 1, message: `Skipped animated picture 43: ${tooLarge}` },
        { index: 2, message: "Blur failed.", details: { error: "bad mask" } },
      ],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "blur", [42, 43, 44]);

    expect(notices().map((n) => n.text)).toEqual([
      `Skipped 1 animated picture: ${tooLarge}`,
      expect.stringMatching(/ failed on 1 image\. bad mask$/),
    ]);
    wrapper.unmount();
  });
});

// A plugin reads each picture's stored description as its caption. Grid rows
// carry none, so a caption sent from the grid could only be blank.
describe("ImageGrid - a plugin run's captions", () => {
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

// A filter that fails on a picture hands back a copy of it and reports an
// error. The server then lists that picture as its own output, and among the
// duplicates, so the answer has to be read by place: `output_picture_ids[i]`
// is what came out of `picture_ids[i]`.
describe("ImageGrid - pictures a plugin run failed on", () => {
  const offline = "Cannot reach https://huggingface.co.";
  const failure = (index, message = offline) => ({
    plugin: "auto_crop",
    index,
    message: "Failed to crop",
    details: { error: message },
  });
  const shown = () => notices().map((n) => [n.level, n.text]);

  it("says the filter failed, not that the pictures are in the library", async () => {
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [],
      duplicate_picture_ids: [42, 43, 44],
      output_picture_ids: [42, 43, 44],
      errors: [failure(0), failure(1), failure(2)],
    };
    const wrapper = mountGrid();
    // The grid selects by string ids; the server answers with numbers.
    await runPlugin(wrapper, "auto_crop", ["42", "43", "44"]);

    expect(shown()).toEqual([
      ["error", `Auto Crop failed on 3 images. ${offline}`],
    ]);
    wrapper.unmount();
  });

  it("says each thing once when some were made, some known and some failed", async () => {
    // 42 made picture 9, 43 gave picture 7 again, 44 failed, and 45 came back
    // unchanged without an error.
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [9],
      duplicate_picture_ids: [7, 44, 45],
      output_picture_ids: [9, 7, 44, 45],
      errors: [failure(2)],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop", [42, 43, 44, 45]);

    expect(shown()).toEqual([
      // A warning: the rest of the run worked.
      ["warning", `Auto Crop failed on 1 image. ${offline}`],
      ["info", "Auto Crop: 2 images are already in your library"],
    ]);
    wrapper.unmount();
  });

  it("still counts a failed picture that another output turned out to be", async () => {
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [],
      duplicate_picture_ids: [42, 42],
      output_picture_ids: [42, 42],
      errors: [failure(0)],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop", [42, 43]);

    expect(shown()).toEqual([
      ["warning", `Auto Crop failed on 1 image. ${offline}`],
      ["info", "Auto Crop: 1 image is already in your library"],
    ]);
    wrapper.unmount();
  });

  it("counts a picture once, however many errors it has", async () => {
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [],
      duplicate_picture_ids: [42],
      output_picture_ids: [42],
      errors: [
        { index: 0, message: "A face of Ann was left as it was: too small" },
        { index: 0, message: "A face of Bo was left as it was: too small" },
      ],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop");

    expect(shown()).toEqual([
      [
        "error",
        "Auto Crop failed on 1 image. A face of Ann was left as it was: too small",
      ],
    ]);
    wrapper.unmount();
  });

  it("gives only the reason when the picture was still made", async () => {
    // Skin detail draws one face and leaves another: a picture came out.
    pluginResponses.auto_crop = {
      status: "success",
      created_picture_ids: [9],
      duplicate_picture_ids: [],
      output_picture_ids: [9],
      errors: [
        { index: 0, message: "A face of Ann was left as it was: too small" },
      ],
    };
    const wrapper = mountGrid();
    await runPlugin(wrapper, "auto_crop");

    expect(shown()).toEqual([
      ["warning", "Auto Crop: A face of Ann was left as it was: too small"],
    ]);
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

// The comparison's trays name every picture that goes. The grid folds a stack
// under its cover, and deleting a folded cover takes every member with it.
describe("ImageGrid - tidying the versions in a comparison", () => {
  it("moves only the named pictures, also when one is the folded stack's cover", async () => {
    apiGet.mockImplementation(async (url) => ({
      data: String(url).includes("/stacks/") ? { id: "s1", picture_ids: [42, 43, 44] } : {},
    }));
    const wrapper = mountGrid();
    wrapper.vm.lightboxOpen = true;
    wrapper.vm.allGridImages = [{ id: 42, stack_id: "s1", stackCount: 3, stack_position: 0 }];
    await wrapper.vm.handleLightboxDelete(null, { ids: ["42"], exact: true });
    const [url, options] = apiDelete.mock.calls.at(-1);
    expect(url).toBe("/pictures");
    expect(options.data.picture_ids).toEqual(["42"]);
    wrapper.unmount();
  });
});
