// Successful character-assignment undo/redo must re-read a character grid, and
// a project or set membership undo/redo must re-read a project or set view,
// and a stack undo/redo must re-read any view, since the grid folds stacks.
// The backend emits pictures_changed for the restored face metadata, but the
// realtime layer intentionally suppresses this tab's own echo. Without the
// explicit post-history reconciliation in ImageGrid, the changed assignment
// stays rendered until the user manually refreshes.
//
// The same suppression hits an undone rating or heart, which the last block
// covers: the card has to re-read the picture the undo changed.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { computed, ref } from "vue";
import { createPinia, setActivePinia } from "pinia";
import { useNoticeStore } from "../../stores/useNoticeStore.js";
import { useOperationStore } from "../../stores/useOperationStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useFilterStore } from "../../stores/useFilterStore.js";

const apiGet = vi.fn();
const apiPost = vi.fn();
const apiPatch = vi.fn();
const apiPut = vi.fn();
const apiDelete = vi.fn();

vi.mock("../../utils/apiClient", () => {
  const isAuthenticated = ref(true);
  const sessionContext = ref({ scope: "ALL" });
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: (...args) => apiPatch(...args),
      put: (...args) => apiPut(...args),
      delete: (...args) => apiDelete(...args),
    },
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated,
    isReadOnly: computed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext,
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

const ASSIGNMENT = {
  id: 17,
  batch_id: null,
  op_type: "characters.assign",
  target_ids: [101],
  target_count: 1,
  undoable: true,
  status: "applied",
  summary: "Assigned pictures to a character",
};

let characterHasPicture;

function isGridQuery(url) {
  const value = String(url ?? "");
  return value.includes("/pictures/count") || value.includes("/pictures/stream");
}

function gridQueryCount() {
  return apiGet.mock.calls.filter(([url]) => isGridQuery(url)).length;
}

// The grid reads its count a moment after it mounts. Wait for that read, so a
// late count cannot pass for the refetch an undo should cause, or show up as
// one an unrelated undo should not cause.
async function settleMount() {
  await flushPromises();
  await vi.waitFor(() =>
    expect(
      apiGet.mock.calls.some(([url]) => String(url).includes("/pictures/count")),
    ).toBe(true),
  );
  await flushPromises();
}

function mountGrid(selectedCharacter) {
  const selectionStore = useSelectionStore();
  selectionStore.selectedCharacter = selectedCharacter;
  selectionStore.selectedCharacterIds =
    Number.isFinite(Number(selectedCharacter)) && Number(selectedCharacter) > 0
      ? [Number(selectedCharacter)]
      : [];
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];

  return mount(ImageGrid, {
    shallow: true,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: { backendUrl: "/api/v1" },
  });
}

function primeUndo(op = ASSIGNMENT) {
  const store = useOperationStore();
  store.operations = [op];
  store.canUndo = true;
  store.nextUndo = op;
  return store;
}

function primeRedo(op = ASSIGNMENT) {
  const undone = { ...op, status: "undone" };
  const store = useOperationStore();
  store.operations = [undone];
  store.canRedo = true;
  store.nextRedo = undone;
  return store;
}

beforeEach(() => {
  setActivePinia(createPinia());
  characterHasPicture = true;
  apiGet.mockReset();
  apiPost.mockReset();
  apiPatch.mockReset();
  apiPut.mockReset();
  apiDelete.mockReset();

  apiGet.mockImplementation(async (url) => {
    const value = String(url ?? "");
    if (value.includes("/operations/undo-state")) {
      return {
        data: {
          can_undo: false,
          can_redo: true,
          next_undo: null,
          next_redo: { ...ASSIGNMENT, status: "undone" },
        },
      };
    }
    if (value.includes("/operations")) {
      return { data: [{ ...ASSIGNMENT, status: "undone" }] };
    }
    if (value.includes("/pictures/count")) {
      return { data: { count: characterHasPicture ? 1 : 0 } };
    }
    if (value.includes("/pictures/stream")) {
      return {
        data: {
          pictures: characterHasPicture
            ? [
                {
                  id: 101,
                  name: "assigned.jpg",
                  width: 100,
                  height: 100,
                },
              ]
            : [],
        },
      };
    }
    if (value.includes("/characters/42")) {
      return { data: { id: 42, name: "Ada", image_count: 1 } };
    }
    return { data: {} };
  });
  apiPost.mockImplementation(async (url) => {
    if (String(url ?? "").includes("/operations/undo")) {
      characterHasPicture = false;
      return {
        data: {
          operations: [{ ...ASSIGNMENT, status: "undone" }],
          picture_ids: [101],
          picture_count: 1,
        },
      };
    }
    if (String(url ?? "").includes("/operations/redo")) {
      characterHasPicture = true;
      return {
        data: {
          operations: [{ ...ASSIGNMENT, status: "applied" }],
          picture_ids: [101],
          picture_count: 1,
        },
      };
    }
    return { data: {} };
  });
});

describe("character assignment undo grid reconciliation", () => {
  it("refetches the active character after the undo succeeds", async () => {
    const store = primeUndo();
    const wrapper = mountGrid(42);
    await flushPromises();
    apiGet.mockClear();

    await store.undo();
    await flushPromises();

    expect(gridQueryCount()).toBeGreaterThan(0);
    expect(wrapper.vm.allGridImages).toEqual([]);
    // The shared store still owns and exposes the normal undone receipt.
    expect(store.receipt).toMatchObject({ mode: "undone", operationId: 17 });

    wrapper.unmount();
  });

  it("does not refetch All Pictures for the same undo", async () => {
    const store = primeUndo();
    const wrapper = mountGrid("ALL");
    await flushPromises();
    apiGet.mockClear();

    await store.undo();
    await flushPromises();

    expect(gridQueryCount()).toBe(0);
    wrapper.unmount();
  });

  it("does not refetch a character view for an unrelated undo", async () => {
    const unrelated = { ...ASSIGNMENT, id: 18, op_type: "pictures.tags.add" };
    const store = primeUndo(unrelated);
    const wrapper = mountGrid(42);
    await settleMount();
    apiGet.mockClear();

    await store.undo();
    await flushPromises();

    expect(gridQueryCount()).toBe(0);
    wrapper.unmount();
  });
});

describe("character assignment redo grid reconciliation", () => {
  it("refetches the active character after redoing an assignment", async () => {
    characterHasPicture = false;
    const store = primeRedo();
    const wrapper = mountGrid(42);
    await flushPromises();
    expect(wrapper.vm.allGridImages).toEqual([]);
    apiGet.mockClear();

    await store.redo();
    await flushPromises();

    expect(gridQueryCount()).toBeGreaterThan(0);
    expect(wrapper.vm.allGridImages.map((picture) => picture.id)).toEqual([101]);
    // Redo keeps the shared store's normal replay receipt intact.
    expect(store.receipt).toMatchObject({ mode: "did", operationId: 17 });

    wrapper.unmount();
  });

  it("refetches the active character after redoing an unassignment", async () => {
    const unassignment = {
      ...ASSIGNMENT,
      id: 18,
      op_type: "characters.unassign",
      summary: "Unassigned pictures from a character",
    };
    const store = primeRedo(unassignment);
    apiPost.mockImplementation(async (url) => {
      if (String(url ?? "").includes("/operations/redo")) {
        characterHasPicture = false;
        return {
          data: {
            operations: [{ ...unassignment, status: "applied" }],
            picture_ids: [101],
            picture_count: 1,
          },
        };
      }
      return { data: {} };
    });
    const wrapper = mountGrid(42);
    await flushPromises();
    apiGet.mockClear();

    await store.redo();
    await flushPromises();

    expect(gridQueryCount()).toBeGreaterThan(0);
    expect(wrapper.vm.allGridImages).toEqual([]);

    wrapper.unmount();
  });

  it("does not refetch All Pictures for the same redo", async () => {
    characterHasPicture = false;
    const store = primeRedo();
    const wrapper = mountGrid("ALL");
    await flushPromises();
    apiGet.mockClear();

    await store.redo();
    await flushPromises();

    expect(gridQueryCount()).toBe(0);
    wrapper.unmount();
  });

  it("does not refetch a character view for an unrelated redo", async () => {
    const unrelated = { ...ASSIGNMENT, id: 19, op_type: "pictures.tags.add" };
    const store = primeRedo(unrelated);
    const wrapper = mountGrid(42);
    await flushPromises();
    apiGet.mockClear();

    await store.redo();
    await flushPromises();

    expect(gridQueryCount()).toBe(0);
    wrapper.unmount();
  });

  it("does not refetch when redo fails", async () => {
    characterHasPicture = false;
    const store = primeRedo();
    apiPost.mockRejectedValueOnce(new Error("redo failed"));
    const wrapper = mountGrid(42);
    await flushPromises();
    apiGet.mockClear();

    await store.redo();
    await flushPromises();

    expect(gridQueryCount()).toBe(0);
    expect(wrapper.vm.allGridImages).toEqual([]);
    wrapper.unmount();
  });

  it("defers the redo refetch while the lightbox is open", async () => {
    characterHasPicture = false;
    const store = primeRedo();
    const wrapper = mountGrid(42);
    await flushPromises();
    wrapper.vm.$.setupState.lightboxOpen = true;
    apiGet.mockClear();

    await store.redo();
    await flushPromises();

    expect(gridQueryCount()).toBe(0);
    expect(wrapper.vm.$.setupState.pendingLightboxGridRefresh).toBe(true);
    expect(wrapper.vm.allGridImages).toEqual([]);
    wrapper.unmount();
  });
});

describe("undo and redo in the views of unfiled pictures", () => {
  // Unassigned and the Inbox hold pictures with no person and no set: undoing
  // the move brings the picture back, redoing it takes the picture out again.
  const VIEWS = [
    ["Unassigned", "UNASSIGNED", null],
    ["the Inbox", "ALL", { inbox: true, label: "Inbox" }],
  ];
  const OP_TYPES = [
    "characters.assign",
    "characters.unassign",
    "picture_sets.members.add",
    "picture_sets.members.remove",
    "picture_sets.members.replace",
  ];

  it.each(
    VIEWS.flatMap(([view, character, folder]) =>
      OP_TYPES.map((opType) => [opType, view, character, folder]),
    ),
  )("reads the grid again for %s in %s", async (opType, _view, character, folder) => {
    const op = { ...ASSIGNMENT, op_type: opType };
    // What the view holds is the reverse of what the person's view holds.
    let unfiled = false;
    const get = apiGet.getMockImplementation();
    apiGet.mockImplementation(async (url) => {
      characterHasPicture = unfiled;
      return get(url);
    });
    apiPost.mockImplementation(async (url) => {
      unfiled = String(url).includes("/operations/undo");
      return {
        data: {
          operations: [{ ...op, status: unfiled ? "undone" : "applied" }],
          picture_ids: [101],
          picture_count: 1,
        },
      };
    });
    useSelectionStore().selectedFolderFilter = folder;
    const store = primeUndo(op);
    const wrapper = mountGrid(character);
    const shown = () => wrapper.vm.allGridImages.map((picture) => picture.id);
    await settleMount();
    expect(shown()).toEqual([]);

    await store.undo();
    await flushPromises();
    expect(shown()).toEqual([101]);

    primeRedo(op);
    await store.redo();
    await flushPromises();
    expect(shown()).toEqual([]);
    wrapper.unmount();
  });
});

describe("project, set and stack membership undo grid reconciliation", () => {
  // The same suppressed echo left a project view without the picture an undo
  // had just put back in the project, and a set view without the picture an
  // undo had put back in the set. Reported: remove a picture from the project
  // in its own view, press Ctrl+Z, and the tile stays gone although the
  // sidebar count goes back up. Undoing a new stack in All Pictures likewise
  // left its members folded away behind a cover that was no longer a stack.
  const PROJECT_REMOVE = {
    ...ASSIGNMENT,
    id: 30,
    op_type: "pictures.project",
    summary: "Changed project membership (remove) for 1 picture(s)",
  };
  const SET_REMOVE = {
    ...ASSIGNMENT,
    id: 31,
    op_type: "picture_sets.members.remove",
    summary: "Removed a picture from a set",
  };
  const STACK_CREATE = {
    ...ASSIGNMENT,
    id: 32,
    op_type: "stacks.create",
    summary: "Stacked 2 picture(s)",
  };

  function mountScopedGrid({ projectId = null, setId = null }) {
    const projectStore = useProjectStore();
    if (projectId != null) {
      projectStore.projectViewMode = "project";
      projectStore.selectedProjectId = projectId;
    }
    const selectionStore = useSelectionStore();
    selectionStore.selectedCharacter = "ALL";
    selectionStore.selectedCharacterIds = [];
    selectionStore.selectedSet = setId;
    selectionStore.selectedSetIds = setId != null ? [setId] : [];
    return mount(ImageGrid, {
      shallow: true,
      global: {
        config: {
          compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
        },
      },
      props: { backendUrl: "/api/v1" },
    });
  }

  it.each([
    ["project", PROJECT_REMOVE, { projectId: 7 }],
    ["set", SET_REMOVE, { setId: 9 }],
    ["All Pictures", STACK_CREATE, {}],
  ])("refetches the %s view after an undo puts a picture back", async (_, op, scope) => {
    characterHasPicture = false;
    const store = primeUndo(op);
    apiPost.mockImplementation(async (url) => {
      if (String(url ?? "").includes("/operations/undo")) {
        characterHasPicture = true;
        return {
          data: {
            operations: [{ ...op, status: "undone" }],
            picture_ids: [101],
            picture_count: 1,
          },
        };
      }
      return { data: {} };
    });
    const wrapper = mountScopedGrid(scope);
    await settleMount();
    expect(wrapper.vm.allGridImages).toEqual([]);
    apiGet.mockClear();

    await store.undo();
    await flushPromises();

    expect(gridQueryCount()).toBeGreaterThan(0);
    expect(wrapper.vm.allGridImages.map((picture) => picture.id)).toEqual([101]);
    wrapper.unmount();
  });

  it("does not refetch All Pictures for a project undo", async () => {
    const store = primeUndo(PROJECT_REMOVE);
    const wrapper = mountScopedGrid({});
    await settleMount();
    apiGet.mockClear();

    await store.undo();
    await flushPromises();

    expect(gridQueryCount()).toBe(0);
    wrapper.unmount();
  });
});

// Creating a person from selected pictures must not claim the pictures were
// assigned when the route found no face in them (F1). This drives the real
// handler: the menu captures the selection, the editor reports the new person.
describe("a person created from selected pictures says what was assigned", () => {
  async function createPersonFrom(answer) {
    apiPost.mockImplementation(async (url) => {
      if (String(url ?? "").includes("/characters/9/faces")) {
        return { data: { status: "success", face_ids: [], ...answer } };
      }
      return { data: {} };
    });
    const wrapper = mountGrid("ALL");
    await flushPromises();
    wrapper.vm.$.setupState.selectedImageIds = [101, 102];
    await wrapper.vm.$.setupState.handleCreateCharacterFromMenu("Wren");
    await wrapper.vm.$.setupState.handleCreatePersonSaved({
      id: 9,
      name: "Wren",
    });
    await flushPromises();
    const notice = useNoticeStore().notices.find(
      (n) => n.key === "create-person-assign",
    );
    return { wrapper, notice };
  }

  it("warns when neither picture has a face", async () => {
    const { wrapper, notice } = await createPersonFrom({
      assigned_picture_ids: [],
      pending_picture_ids: [],
      no_face_picture_ids: [101, 102],
    });
    expect(notice?.level).toBe("warning");
    expect(notice?.text).toBe("Created Wren. No face found in these 2 pictures.");
    wrapper.unmount();
  });

  it("counts only the picture that has a face", async () => {
    const { wrapper, notice } = await createPersonFrom({
      assigned_picture_ids: [101],
      pending_picture_ids: [],
      no_face_picture_ids: [102],
    });
    expect(notice?.level).toBe("success");
    expect(notice?.text).toBe(
      "Created Wren, assigned 1 of 2 pictures; 1 has no face.",
    );
    wrapper.unmount();
  });

  it("counts a picture still waiting for face detection as assigned", async () => {
    const { wrapper, notice } = await createPersonFrom({
      assigned_picture_ids: [101],
      pending_picture_ids: [102],
      no_face_picture_ids: [],
    });
    expect(notice?.level).toBe("success");
    expect(notice?.text).toBe(
      "Created Wren, assigned 2 pictures; 1 picture waits for face detection.",
    );
    wrapper.unmount();
  });
});

describe("rating undo card refresh", () => {
  const RATING = {
    ...ASSIGNMENT,
    id: 20,
    target_type: "picture",
    op_type: "pictures.score",
    summary: "Rated 1 picture(s)",
  };

  it("shows the rating from before the undo on the card", async () => {
    let score = 3;
    const base = apiGet.getMockImplementation();
    apiGet.mockImplementation(async (url) => {
      const value = String(url ?? "");
      if (value.includes("/pictures/101/metadata")) {
        return { data: { id: 101, score, favourite: false, tags: [] } };
      }
      return base(url);
    });
    apiPost.mockImplementation(async (url) => {
      if (String(url ?? "").includes("/operations/undo")) {
        score = null;
        return {
          data: {
            operations: [{ ...RATING, status: "undone" }],
            picture_ids: [101],
            picture_count: 1,
            scrapheaped_picture_ids: [],
            restored_picture_ids: [],
          },
        };
      }
      return { data: {} };
    });
    const store = primeUndo(RATING);
    // The rating is not a character change, so the character refetch above
    // stays out of it: only the card refresh can repair the card.
    const wrapper = mountGrid(42);
    await flushPromises();
    wrapper.vm.$.setupState.allGridImages = [
      { id: 101, name: "rated.jpg", width: 100, height: 100, score: 3 },
    ];
    apiGet.mockClear();

    await store.undo();
    await flushPromises();

    expect(gridQueryCount()).toBe(0);
    // The undo cleared the rating; the card reads an unrated picture as 0.
    expect(wrapper.vm.allGridImages[0].score).toBe(0);
    wrapper.unmount();
  });

  // A heart given just before the undo may still be saving, so the server
  // still holds the old one. The undo set only the rating, so the card and the
  // fetched row keep the heart and take only the rating from the server.
  it("keeps a heart that is still saving when an undo re-reads the card", async () => {
    let score = 3;
    const base = apiGet.getMockImplementation();
    apiGet.mockImplementation(async (url) => {
      const value = String(url ?? "");
      if (value.includes("/pictures/101/metadata")) {
        return { data: { id: 101, score, favourite: false, tags: [] } };
      }
      return base(url);
    });
    apiPost.mockImplementation(async (url) => {
      if (String(url ?? "").includes("/operations/undo")) {
        score = null;
        return {
          data: {
            operations: [{ ...RATING, status: "undone" }],
            picture_ids: [101],
            picture_count: 1,
            scrapheaped_picture_ids: [],
            restored_picture_ids: [],
          },
        };
      }
      return { data: {} };
    });
    const store = primeUndo(RATING);
    const wrapper = mountGrid(42);
    await flushPromises();
    const card = {
      id: 101,
      name: "rated.jpg",
      width: 100,
      height: 100,
      score: 3,
      favourite: true,
    };
    wrapper.vm.$.setupState.allGridImages = [{ ...card }];
    wrapper.vm.$.setupState.lastFetchedGridImages = [{ ...card }];

    await store.undo();
    await flushPromises();

    expect(wrapper.vm.allGridImages[0].score).toBe(0);
    expect(wrapper.vm.allGridImages[0].favourite).toBe(true);
    expect(wrapper.vm.$.setupState.lastFetchedGridImages[0].favourite).toBe(
      true,
    );
    wrapper.unmount();
  });

  // A card re-read changes the card's value but not its place. When the value
  // decides the order or what the grid holds, the grid has to be read again.
  it.each([
    ["sorted by rating", "pictures.score", { sort: "SCORE" }],
    ["showing favourites only", "pictures.favourite", { favouritesOnly: true }],
  ])("re-reads the grid when %s", async (_label, opType, view) => {
    apiPost.mockImplementation(async (url) => {
      if (String(url ?? "").includes("/operations/undo")) {
        return {
          data: {
            operations: [
              {
                ...RATING,
                op_type: opType,
                status: "undone",
              },
            ],
            picture_ids: [101],
            picture_count: 1,
            scrapheaped_picture_ids: [],
            restored_picture_ids: [],
          },
        };
      }
      return { data: {} };
    });
    if (view.sort) useSortStore().selectedSort = view.sort;
    if (view.favouritesOnly) useFilterStore().favouriteOnlyFilter = true;
    const store = primeUndo({ ...RATING, op_type: opType });
    const wrapper = mountGrid("ALL");
    await flushPromises();
    apiGet.mockClear();

    await store.undo();
    await flushPromises();

    expect(gridQueryCount()).toBeGreaterThan(0);
    wrapper.unmount();
  });
});

describe("card refresh racing the character refetch", () => {
  // An undone assignment names its picture for the card refresh and makes the
  // character view refetch. When the refetch lands first, the card's late read
  // must not write into the rebuilt grid at the index the card used to have.
  it("keeps the refetched card when the late read lands", async () => {
    let releaseRead;
    const read = new Promise((resolve) => {
      releaseRead = resolve;
    });
    const base = apiGet.getMockImplementation();
    apiGet.mockImplementation(async (url) => {
      const value = String(url ?? "");
      if (value.includes("/pictures/101/metadata")) {
        await read;
        return { data: { id: 101, name: "assigned.jpg", score: 5, tags: [] } };
      }
      if (value.includes("/pictures/stream") && !characterHasPicture) {
        return {
          data: {
            pictures: [{ id: 102, name: "other.jpg", width: 100, height: 100 }],
          },
        };
      }
      if (value.includes("/pictures/count") && !characterHasPicture) {
        return { data: { count: 1 } };
      }
      return base(url);
    });
    const store = primeUndo();
    const wrapper = mountGrid(42);
    await flushPromises();
    wrapper.vm.$.setupState.allGridImages = [
      { id: 101, name: "assigned.jpg", width: 100, height: 100 },
    ];

    await store.undo();
    await flushPromises();
    expect(wrapper.vm.allGridImages.map((img) => img.id)).toEqual([102]);

    releaseRead();
    await flushPromises();

    expect(wrapper.vm.allGridImages.map((img) => img.id)).toEqual([102]);
    expect(wrapper.vm.allGridImages[0].name).toBe("other.jpg");
    wrapper.unmount();
  });
});

describe("card refresh ordering", () => {
  // Two undos in a row each re-read the card. The reads can finish out of
  // order, and the user can star the card while one is in flight: neither may
  // put an older value back on the card.
  function serveMetadata(replies) {
    const base = apiGet.getMockImplementation();
    apiGet.mockImplementation(async (url) => {
      if (String(url ?? "").includes("/pictures/101/metadata")) {
        const reply = replies.shift();
        await reply.wait;
        return { data: { id: 101, tags: [], ...reply.data } };
      }
      return base(url);
    });
  }

  function deferred() {
    let release;
    const wait = new Promise((resolve) => {
      release = resolve;
    });
    return { wait, release };
  }

  async function mountWithCard(score) {
    const wrapper = mountGrid(42);
    await flushPromises();
    wrapper.vm.$.setupState.allGridImages = [
      { id: 101, name: "rated.jpg", width: 100, height: 100, score },
    ];
    return wrapper;
  }

  it("keeps the newer read when an older one lands last", async () => {
    const older = deferred();
    const newer = deferred();
    serveMetadata([
      { wait: older.wait, data: { score: 4 } },
      { wait: newer.wait, data: { score: 2 } },
    ]);
    const wrapper = await mountWithCard(5);
    const { refreshGridImage } = wrapper.vm.$.setupState;

    const first = refreshGridImage(101, { force: true });
    const second = refreshGridImage(101, { force: true });
    newer.release();
    await second;
    older.release();
    await first;
    await flushPromises();

    expect(wrapper.vm.allGridImages[0].score).toBe(2);
    wrapper.unmount();
  });

  it("keeps a star given while the read was in flight", async () => {
    const read = deferred();
    serveMetadata([{ wait: read.wait, data: { score: 3 } }]);
    const wrapper = await mountWithCard(3);
    const { refreshGridImage } = wrapper.vm.$.setupState;

    const pending = refreshGridImage(101, { force: true });
    await flushPromises();
    wrapper.vm.$.setupState.allGridImages = [
      { ...wrapper.vm.allGridImages[0], score: 5 },
    ];
    read.release();
    await pending;
    await flushPromises();

    expect(wrapper.vm.allGridImages[0].score).toBe(5);
    wrapper.unmount();
  });

  it("puts the read rating on the fetched row too, so a stack rebuild keeps it", async () => {
    const read = deferred();
    serveMetadata([{ wait: read.wait, data: { score: 2, favourite: false } }]);
    const wrapper = await mountWithCard(5);
    wrapper.vm.$.setupState.lastFetchedGridImages = [
      {
        id: 101,
        name: "rated.jpg",
        width: 100,
        height: 100,
        score: 5,
        favourite: true,
      },
    ];
    const { refreshGridImage } = wrapper.vm.$.setupState;

    const pending = refreshGridImage(101, { force: true });
    read.release();
    await pending;
    await flushPromises();

    const row = wrapper.vm.$.setupState.lastFetchedGridImages[0];
    expect(row.score).toBe(2);
    expect(row.favourite).toBe(false);
    wrapper.unmount();
  });
});
