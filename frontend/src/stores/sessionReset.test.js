// sessionReset.test.js - every Pinia store holding server-sourced data drops it
// the instant the auth context changes (issue #655).
//
// The completeness discipline in CLAUDE.md applies: this file is the executable
// half of the store matrix in docs/frontend_architecture.md §4. A store that
// caches server rows and is NOT listed here is the bug, which is why the last
// test in this file walks the store directory and fails on an unclassified one
// rather than trusting the list to be kept up to date by hand.
//
// Both directions are asserted, per CLAUDE.md's rule that over-blocking is its
// own regression: the cache is empty after the transition, AND it repopulates
// on the next read.

import { beforeEach, afterEach, describe, it, expect, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";

const { axiosInstance } = vi.hoisted(() => ({
  axiosInstance: {
    get: vi.fn().mockResolvedValue({ data: {} }),
    post: vi.fn().mockResolvedValue({ data: {} }),
    patch: vi.fn().mockResolvedValue({ data: {} }),
    put: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  },
}));

// The real apiClient is the point of the test - it owns `notifySessionReset`,
// the chokepoint every store registers on. Only the transport is stubbed.
vi.mock("axios", () => ({ default: { create: () => axiosInstance } }));

const { getLockedMembers } = vi.hoisted(() => ({ getLockedMembers: vi.fn() }));
vi.mock("../api/pictureSets", async (importOriginal) => ({
  ...(await importOriginal()),
  getLockedMembers,
}));

const { listCharacters } = vi.hoisted(() => ({ listCharacters: vi.fn() }));
vi.mock("../api/characters", async (importOriginal) => ({
  ...(await importOriginal()),
  listCharacters,
}));

const { listTags } = vi.hoisted(() => ({ listTags: vi.fn() }));
vi.mock("../api/tags", async (importOriginal) => ({
  ...(await importOriginal()),
  listTags,
}));

import { notifySessionReset } from "../utils/apiClient";
import { useLockedSetsStore } from "./useLockedSetsStore";
import { useEntityNamesStore } from "./useEntityNamesStore";
import { useEntityListsStore } from "./useEntityListsStore";
import { useFilterListsStore } from "./useFilterListsStore";
import { useImportArrivalsStore } from "./useImportArrivalsStore";
import { useProjectStore } from "./useProjectStore";
import { useSelectionStore } from "./useSelectionStore";
import { useSnapshotsStore } from "./useSnapshotsStore";
import { useTrainingComputerStore } from "./useTrainingComputerStore";
import { useTrainingRunsStore } from "./useTrainingRunsStore";
import { useTrainingStore } from "./useTrainingStore";
import { useDedupStore } from "./useDedupStore";
import { useReviewSessionsStore } from "./useReviewSessionsStore";
import { useOperationStore } from "./useOperationStore";
import { useLibrariesStore } from "./useLibrariesStore";
import { useModelShelfStore } from "./useModelShelfStore";
import { useStudioStore } from "./useStudioStore";
import { useGuideStore } from "./useGuideStore";
import { useModelFoldersStore } from "./useModelFoldersStore";
import { useFolderMappingStore } from "./useFolderMappingStore";
import { useModelMovesStore } from "./useModelMovesStore";
import { useMovesStore } from "./useMovesStore";
import { useImportFoldersStore } from "./useImportFoldersStore";
import { useInboxStore } from "./useInboxStore";
import { useWorkflowsStore } from "./useWorkflowsStore";
import { useWorkflowTemplatesStore } from "./useWorkflowTemplatesStore";
import { useWorkflowOperationsStore } from "./useWorkflowOperationsStore";
import { useRunDialogStore } from "./useRunDialogStore";
import { useFilterStore } from "./useFilterStore";
import { useFavouritesStore } from "./useFavouritesStore";
import { useUpscaleStore } from "./useUpscaleStore";
import { useNewBatchStore } from "./useNewBatchStore";
import { useTagClipboardStore } from "./useTagClipboardStore";
import { useTagGroupsStore } from "./useTagGroupsStore";
import { useLocationDrawStore } from "./useLocationDrawStore";
import { useSheetDrawsStore } from "./useSheetDrawsStore";
import { useComfyCloudStore } from "./useComfyCloudStore";

/**
 * The matrix. One row per store that holds server-sourced data: how to fill it
 * with a previous credential's rows, and what "dropped" means for it.
 */
const STORES = [
  {
    // What is left on the owner's Comfy Cloud account.
    name: "useComfyCloudStore",
    use: useComfyCloudStore,
    seed: (s) => {
      s.connected = true;
      s.credits = 100;
    },
    isEmpty: (s) => !s.connected && s.credits === null,
  },
  {
    // Sheet draws closed mid-way (#2819): their runs and sheets are the
    // library's, and a person's id means another person in another one.
    name: "useSheetDrawsStore",
    use: useSheetDrawsStore,
    seed: (s) => {
      s.keep("5", { name: "Mira", kind: "character", snapshot: { phase: "drawing", runs: [] } });
    },
    isEmpty: (s) => s.saved.size === 0,
  },
  {
    // The location draw under way (#2819): it names a location of the
    // library, and its pictures and runs are that library's.
    name: "useLocationDrawStore",
    use: useLocationDrawStore,
    seed: (s) => {
      s.job = { locationId: 30, name: "The pub", status: "Filming", fraction: 0.5 };
      s.dialogOpen = true;
      s.dialogLocation = { id: 30 };
    },
    isEmpty: (s) => s.job === null && !s.dialogOpen && s.dialogLocation === null,
  },
  {
    // What the library holds, read for the Guide's greying (#2825): another
    // library's answer would grey (or light) the wrong concepts.
    name: "useGuideStore",
    use: useGuideStore,
    seed: (s) => {
      s.met = { picture: true, person: false };
      s.readAt = 1;
    },
    isEmpty: (s) => Object.keys(s.met).length === 0 && s.readAt === 0,
  },
  {
    // The owner's scenes, cast, outfits, locations and props (#2819): every
    // /studio route is owner-only, so a session change must not keep them.
    name: "useStudioStore",
    use: useStudioStore,
    seed: (s) => {
      s.overview = { scenes: [{ id: 1 }], cast: [], outfits: [], locations: [], props: [] };
      s.loaded = true;
    },
    isEmpty: (s) => s.overview.scenes.length === 0 && !s.loaded,
  },
  {
    // The model rows are hub-side facts about this machine, but each one
    // carries the characters and sets in the ACTIVE LIBRARY that use it, so
    // the page is stale the moment the credential changes. The `Show`
    // selection is deliberately kept: it is the user's own preference and
    // holds no ids.
    name: "useModelShelfStore",
    use: useModelShelfStore,
    seed: (s) => {
      s.rows = [
        {
          id: 1,
          file_kind: "adapter",
          attachments: [{ entity_type: "character", entity_id: 9 }],
        },
      ];
    },
    isEmpty: (s) => s.rows.length === 0,
  },
  {
    // Absolute paths on the host machine, readable only by the owner. A share
    // or read-only session could never have asked for them, so none of it may
    // survive the transition, and any scan being waited on is abandoned with
    // it, because this session no longer has standing to poll for it.
    name: "useModelFoldersStore",
    use: useModelFoldersStore,
    seed: (s) => {
      s.folders = [
        { id: 1, path: "/home/g/loras", kind: "user", file_count: 91 },
      ];
      s.loaded = true;
    },
    isEmpty: (s) => s.folders.length === 0 && !s.loaded,
  },
  {
    // A move names registered folders by id and shifts files between absolute
    // host paths, so it is owner-only for the same reason the registry is. The
    // job itself carries on server-side - this session simply stops watching
    // it, because it no longer has standing to ask.
    name: "useModelMovesStore",
    use: useModelMovesStore,
    seed: (s) => {
      s.job = {
        status: "running",
        total: 4,
        done: 1,
        results: [],
      };
    },
    isEmpty: (s) => s.job === null && s.status === "idle",
  },
  {
    // v1.11 Phase 3: a host path and the read task id that maps it, same
    // owner-only reasoning as useModelFoldersStore above.
    name: "useFolderMappingStore",
    use: useFolderMappingStore,
    seed: (s) => {
      s.save({
        taskId: "abc123",
        path: "/home/me/Pictures",
        label: "Pictures",
      });
    },
    isEmpty: (s) => s.pending === null,
  },
  {
    // v1.12 F1a, the Workflows grid. The cards are hub-side facts about this
    // machine, but every count on them is read across the ACTIVE library's
    // pictures, and a card's covers are thumbnail URLs of those pictures.
    // None of it may survive a credential change. The sort key is kept - it is
    // the user's own preference and names nothing.
    name: "useWorkflowsStore",
    use: useWorkflowsStore,
    seed: (s) => {
      s.cards = [{ id: "auto:" + "a".repeat(64), picture_count: 12 }];
      s.hidden = 3;
      s.selectedKeys = ["auto:" + "a".repeat(64)];
      s.loaded = true;
    },
    isEmpty: (s) =>
      s.cards.length === 0 &&
      !s.loaded &&
      s.hidden === 0 &&
      s.selectedKeys.length === 0,
  },
  {
    // #2000, the Templates tab: what the owner's ComfyUI serves, its address,
    // and which model files the owner's shelf holds. Owner-only, so none of
    // it survives a credential change.
    name: "useWorkflowTemplatesStore",
    use: useWorkflowTemplatesStore,
    seed: (s) => {
      s.templates = [{ key: "default/x", files: [{ name: "a", present: true }] }];
      s.comfyuiUrl = "http://127.0.0.1:8188";
      s.loaded = true;
      s.selectedKeys = ["default/x"];
    },
    isEmpty: (s) =>
      s.templates.length === 0 &&
      !s.loaded &&
      s.comfyuiUrl === "" &&
      s.selectedKeys.length === 0,
  },
  {
    // Which workflows each operation's menu lists: owner-only hub rows, so
    // none of it survives a credential change.
    name: "useWorkflowOperationsStore",
    use: useWorkflowOperationsStore,
    seed: (s) => {
      s.choices = {
        ...s.choices,
        inpaint: { listed: ["manual:a"], off: [], default_id: "manual:a" },
      };
      s.loaded = true;
      s.shown = "inpaint";
    },
    isEmpty: (s) =>
      s.choices.inpaint.listed.length === 0 &&
      s.choices.inpaint.default_id === null &&
      !s.loaded &&
      s.shown === null,
  },
  {
    // Filter form state otherwise, but it also carries the owner's ComfyUI
    // address, which a share token's session cannot re-read to overwrite.
    name: "useFilterStore",
    use: useFilterStore,
    seed: (s) => {
      s.comfyuiUrl = "http://127.0.0.1:8188/";
      s.comfyuiConfigured = true;
    },
    isEmpty: (s) => s.comfyuiUrl === "" && s.comfyuiConfigured === false,
  },
  {
    // An open Run popup names pictures and a card of the library the old
    // session could see, and is closed with it.
    name: "useRunDialogStore",
    use: useRunDialogStore,
    seed: (s) => {
      s.openRun({ kind: "picture", pictureIds: [11, 12] });
      s.context = { character_id: 3 };
    },
    isEmpty: (s) => !s.source && !s.makeMore && !s.context.character_id,
  },
  {
    // Upscale… (#1868): the shelf's upscalers, and the pictures its dialog
    // was opened on.
    name: "useUpscaleStore",
    use: useUpscaleStore,
    seed: (s) => {
      s.models = [{ sha256: "a".repeat(64), name: "4x-UltraSharp" }];
      s.openFor([11, 12]);
    },
    isEmpty: (s) => s.models === null && s.pictureIds === null,
  },
  {
    // The last run's pictures, marked New on the grid (#1868).
    name: "useNewBatchStore",
    use: useNewBatchStore,
    seed: (s) => {
      s.ids = new Set([11, 12]);
    },
    isEmpty: (s) => !s.isNew(11) && !s.isNew(12),
  },
  {
    // An import's arriving tiles name the pictures they matched (#2512).
    name: "useImportArrivalsStore",
    use: useImportArrivalsStore,
    seed: (s) => {
      const [key] = s.begin("r1", [new File(["x"], "a.png")]);
      s.applyOutcomes("r1", [{ key, outcome: "duplicate", picture_id: 11 }]);
    },
    isEmpty: (s) => s.runs.length === 0,
  },
  {
    // Owner-only hub rows: the next credential may be a share token that
    // must not learn which models and workflows the owner favours.
    name: "useFavouritesStore",
    use: useFavouritesStore,
    seed: (s) => {
      s.keys = { model: ["abc"], workflow: ["wf-1"], set: ["hand:2"] };
      s.loaded = true;
    },
    isEmpty: (s) =>
      !s.isFavourite("model", "abc") &&
      !s.isFavourite("workflow", "wf-1") &&
      s.loaded === false,
  },
  {
    // The tags copied in one session.
    name: "useTagClipboardStore",
    use: useTagClipboardStore,
    seed: (s) => {
      s.clipboardTags = ["umbrella"];
    },
    isEmpty: (s) => s.clipboardTags.length === 0,
  },
  {
    // The library's tag -> group map. Another library files its tags
    // differently, and a share session may not read it at all. The view
    // choices (Tags | By group, Health | Groups) are this machine's and stay.
    name: "useTagGroupsStore",
    use: useTagGroupsStore,
    seed: (s) => {
      s.groups = [{ id: 1, name: "Character", position: 0 }];
      s.groupOf = new Map([["red hood", 1]]);
    },
    isEmpty: (s) => s.groups.length === 0 && s.groupOf.size === 0,
  },
  {
    name: "useLockedSetsStore",
    use: useLockedSetsStore,
    seed: (s) => {
      s.sets = [{ id: 7, name: "Frozen set", picture_ids: [11, 12] }];
    },
    isEmpty: (s) => s.sets.length === 0 && !s.isLocked(11),
  },
  {
    name: "useEntityNamesStore",
    use: useEntityNamesStore,
    seed: (s) => {
      s.mergeCharacterNames([{ id: 1, name: "Ada" }]);
      s.mergeSetNames([{ id: 2, name: "Holiday" }]);
      s.mergeProjectNames([{ id: 3, name: "Client work" }]);
      s.mergeRefFolderLabels([{ id: 4, label: "refs" }]);
    },
    isEmpty: (s) =>
      [
        s.characterNames,
        s.setNames,
        s.projectNames,
        s.refFolderLabels,
      ].every((map) => Object.keys(map).length === 0),
  },
  {
    name: "useEntityListsStore",
    use: useEntityListsStore,
    seed: (s) => {
      s.lists = { characters: [{ id: 1 }], sets: [{ id: 2 }], projects: [] };
    },
    isEmpty: (s) =>
      s.characters.length === 0 &&
      s.pictureSets.length === 0 &&
      s.projects.length === 0,
  },
  {
    // What the search field and the tag rail pick from: GET /tags and the
    // ComfyUI model and LoRA lists answer within the credential's scope, with
    // a picture count per tag. The anomaly tags are the user's own.
    name: "useFilterListsStore",
    use: useFilterListsStore,
    seed: (s) => {
      s.lists = {
        tags: [{ tag: "red hood", count: 3 }],
        models: [{ value: "a.safetensors", name: null }],
        loras: [{ value: "b.safetensors", name: null }],
        workflows: [{ id: 1, name: "Portrait" }],
        anomalies: ["watermark"],
      };
    },
    isEmpty: (s) => Object.values(s.lists).every((rows) => rows.length === 0),
  },
  {
    name: "useProjectStore",
    use: useProjectStore,
    seed: (s) => {
      s.characterProjectIds = { 1: 9 };
      s.setProjectIds = { 2: 9 };
      s.selectedProjectId = 9;
      s.projectViewMode = "project";
    },
    isEmpty: (s) =>
      Object.keys(s.characterProjectIds).length === 0 &&
      Object.keys(s.setProjectIds).length === 0 &&
      s.selectedProjectId === null &&
      s.projectViewMode === "global",
  },
  {
    name: "useSelectionStore",
    use: useSelectionStore,
    seed: (s) => {
      s.selectedSetIds = [2];
      s.selectedSetNames = { 2: "Holiday" };
      s.selectedImageIds = [11, 12];
      s.selectedCharacterIds = [1];
    },
    isEmpty: (s) =>
      s.selectedSetIds.length === 0 &&
      Object.keys(s.selectedSetNames).length === 0 &&
      s.selectedImageIds.length === 0 &&
      s.selectedCharacterIds.length === 0,
  },
  {
    name: "useSnapshotsStore",
    use: useSnapshotsStore,
    seed: (s) => {
      s.snapshots = [{ id: 1, label: "Before the big import" }];
      s.activeJob = { kind: "RESTORE" };
    },
    isEmpty: (s) => s.snapshots.length === 0 && s.activeJob === null,
  },
  {
    name: "useTrainingStore",
    use: useTrainingStore,
    seed: (s) => {
      s.jobs = [{ id: 1, name: "Ada", status: "completed" }];
      s.aiToolkitRepoPath = "/srv/ai-toolkit";
      s.configLoaded = true;
      s.aiToolkitDiscovery = { found: true, repo_path: "/srv/ai-toolkit" };
      s.aiToolkitCheck = { ok: true, version: "0.13.34" };
      s.aiToolkitStatus = { configured: true, runs: { run_count: 3 } };
    },
    isEmpty: (s) =>
      s.jobs.length === 0 &&
      s.aiToolkitRepoPath === "" &&
      s.configLoaded === false &&
      s.aiToolkitDiscovery === null &&
      s.aiToolkitCheck === null &&
      s.aiToolkitStatus === null,
  },
  {
    name: "useTrainingComputerStore",
    use: useTrainingComputerStore,
    seed: (s) => {
      s.listing = { default: "vastai", vast: { connected: true, balance_usd: 18.4 } };
      s.vastDialogOpen = true;
    },
    isEmpty: (s) => s.listing === null && s.vastDialogOpen === false,
  },
  {
    name: "useTrainingRunsStore",
    use: useTrainingRunsStore,
    seed: (s) => {
      s.runs = [{ name: "aria_v3", checkpoints: [] }];
      s.jobs = [{ id: 1, uuid: "u1", name: "aria_v4", status: "running" }];
      s.chosen = ["run:aria_v3"];
    },
    isEmpty: (s) =>
      s.runs.length === 0 && s.jobs.length === 0 && s.chosen.length === 0,
  },
  {
    name: "useDedupStore",
    use: useDedupStore,
    seed: (s) => {
      s.groups = [{ signature: "abc", candidates: [{ picture_id: 11 }] }];
      s.total = 1;
      s.openCount = 4;
      s.scopeCounts = { "set:2": 4 };
      s.mixedStacks = [{ id: 5 }];
    },
    isEmpty: (s) =>
      s.groups.length === 0 &&
      s.total === 0 &&
      s.openCount === 0 &&
      Object.keys(s.scopeCounts).length === 0 &&
      s.mixedStacks.length === 0,
  },
  {
    name: "useReviewSessionsStore",
    use: useReviewSessionsStore,
    seed: (s) => {
      s.sessions = [{ id: 1, tag: "blurry" }];
      s.archived = [{ id: 2, tag: "duplicate" }];
      s.healthRows = [{ tag: "blurry" }];
      s.details = { 1: { receipt: {} } };
    },
    isEmpty: (s) =>
      s.sessions.length === 0 &&
      s.archived.length === 0 &&
      s.healthRows.length === 0 &&
      Object.keys(s.details).length === 0,
  },
  {
    name: "useOperationStore",
    use: useOperationStore,
    seed: (s) => {
      s.operations = [{ id: 1, status: "applied", op_type: "pictures.score" }];
      s.appliedOperations = s.operations;
      s.canUndo = true;
    },
    isEmpty: (s) =>
      s.operations.length === 0 &&
      s.appliedOperations.length === 0 &&
      s.canUndo === false,
  },
  {
    name: "useLibrariesStore",
    use: useLibrariesStore,
    seed: (s) => {
      s.libraries = [{ uuid: "a", name: "Main", is_active: true }];
      s.canManage = true;
      s.cliHint = "pixlstash --library /srv/main";
      s.importingPath = "/srv/importing";
      s.hasLoadedSuccessfully = true;
    },
    isEmpty: (s) =>
      s.libraries.length === 0 &&
      s.canManage === false &&
      s.cliHint === "" &&
      s.importingPath === "" &&
      s.hasLoadedSuccessfully === false,
  },
  {
    // v1.11 Phase 5. Every row names a picture in the previous credential's
    // library, so it is exactly the class of server-sourced cache §655 is
    // about.
    name: "useMovesStore",
    use: useMovesStore,
    seed: (s) => {
      s.unambiguous = [{ review_id: 1, picture_id: 11 }];
      s.ambiguous = [{ review_id: 2, picture_id: 12 }];
      s.offLayout = [{ review_id: 3, picture_id: 13 }];
      s.loaded = true;
    },
    isEmpty: (s) =>
      s.unambiguous.length === 0 &&
      s.ambiguous.length === 0 &&
      s.offLayout.length === 0 &&
      s.loaded === false,
  },
  {
    // Import-folder roots on the previous credential's host.
    name: "useImportFoldersStore",
    use: useImportFoldersStore,
    seed: (s) => {
      s.folders = [{ id: 1, folder: "/home/me/renders" }];
      s.loaded = true;
    },
    isEmpty: (s) => s.folders.length === 0 && s.loaded === false,
  },
  {
    // The Inbox counts of the previous credential's library. The period is
    // the reader's view setting and stays.
    name: "useInboxStore",
    use: useInboxStore,
    seed: (s) => {
      s.counts = { "14d": 56, "90d": 403 };
    },
    isEmpty: (s) => Object.keys(s.counts).length === 0,
  },
];

beforeEach(() => {
  setActivePinia(createPinia());
  getLockedMembers.mockReset();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("every store holding server data drops it on an auth-context change", () => {
  for (const { name, use, seed, isEmpty } of STORES) {
    it(`${name} is empty the instant the credential changes`, () => {
      const store = use();
      seed(store);
      expect(isEmpty(store)).toBe(false); // the seed actually seeded

      notifySessionReset("test");

      expect(isEmpty(store)).toBe(true);
    });
  }

  // One reset must reach EVERY registered store, not just the one under test.
  // A store that silently failed to register would still pass its own case
  // above if something else cleared it; this catches that.
  it("drops all of them from a single notification", () => {
    const instances = STORES.map(({ use, seed, isEmpty }) => {
      const store = use();
      seed(store);
      return { store, isEmpty };
    });

    notifySessionReset("test");

    for (const { store, isEmpty } of instances) {
      expect(isEmpty(store)).toBe(true);
    }
  });
});

// The other direction. Over-blocking is its own regression: a store that empties
// and then stays empty is as broken as one that never empties.
describe("the caches repopulate for the next credential", () => {
  it("useLockedSetsStore reads again after the reset", async () => {
    const store = useLockedSetsStore();
    getLockedMembers.mockResolvedValue({
      sets: [{ id: 7, name: "Frozen", picture_ids: [11] }],
    });
    await store.fetch();
    expect(store.isLocked(11)).toBe(true);

    notifySessionReset("test");
    expect(store.sets).toEqual([]);

    getLockedMembers.mockResolvedValue({
      sets: [{ id: 8, name: "The next one's set", picture_ids: [99] }],
    });
    await store.fetch();
    expect(store.isLocked(99)).toBe(true);
    expect(store.isLocked(11)).toBe(false);
  });

  it("useFilterListsStore reads the tags again within the 30 s", async () => {
    const store = useFilterListsStore();
    listTags.mockResolvedValue([{ tag: "red hood", count: 3 }]);
    await store.load("tags");

    notifySessionReset("test");
    listTags.mockResolvedValue([{ tag: "blue sky", count: 1 }]);
    await store.load("tags");

    expect(store.lists.tags).toEqual([{ tag: "blue sky", count: 1 }]);
  });

  it("useEntityNamesStore resolves names again after the reset", () => {
    const store = useEntityNamesStore();
    store.mergeCharacterNames([{ id: 1, name: "Ada" }]);
    notifySessionReset("test");
    store.mergeCharacterNames([{ id: 1, name: "Someone else" }]);
    expect(store.characterNames).toEqual({ 1: "Someone else" });
  });
});

// The window the epoch guards exist to close: a read that was already on the
// wire when the credential changed must be DISCARDED, not written into the new
// session's cache. Without the guard the store is empty for a few hundred
// milliseconds and then quietly refills with the previous credential's rows,
// which is the same leak with a delay on it.
describe("a response in flight across the reset is discarded", () => {
  it("useLockedSetsStore drops a read that started before the change", async () => {
    const store = useLockedSetsStore();
    let release;
    getLockedMembers.mockReturnValue(
      new Promise((resolve) => {
        release = () => resolve({ sets: [{ id: 7, picture_ids: [11] }] });
      }),
    );

    const pending = store.fetch();
    notifySessionReset("test");
    release();
    await pending;

    expect(store.sets).toEqual([]);
    expect(store.isLocked(11)).toBe(false);
  });

  it("useEntityListsStore drops a list read that started before the change", async () => {
    const store = useEntityListsStore();
    let release;
    listCharacters.mockReturnValue(
      new Promise((resolve) => {
        release = () => resolve([{ id: 1, name: "Ada" }]);
      }),
    );

    const pending = store.refresh("characters");
    notifySessionReset("test");
    release();
    await pending;

    expect(store.characters).toEqual([]);
  });

  it("useFilterListsStore drops a tag read that started before the change", async () => {
    const store = useFilterListsStore();
    let release;
    listTags.mockReturnValue(
      new Promise((resolve) => {
        release = () => resolve([{ tag: "red hood", count: 3 }]);
      }),
    );

    const pending = store.load("tags");
    notifySessionReset("test");
    release();
    await pending;

    expect(store.lists.tags).toEqual([]);
  });

  it("useFilterListsStore keeps the read that started after the change", async () => {
    const store = useFilterListsStore();
    const answers = [];
    const answerLater = () => new Promise((resolve) => answers.push(resolve));
    listTags.mockImplementationOnce(answerLater).mockImplementationOnce(answerLater);

    const before = store.load("tags");
    notifySessionReset("test");
    const after = store.load("tags");
    answers[0]([{ tag: "red hood", count: 3 }]);
    await before;
    answers[1]([{ tag: "blue sky", count: 1 }]);
    await after;

    expect(store.lists.tags).toEqual([{ tag: "blue sky", count: 1 }]);
  });
});

// Arithmetic completeness, not judgement (CLAUDE.md). The matrix above is only
// trustworthy if a NEW store cannot quietly skip it, so the directory is walked
// and every store must appear in exactly one of the two lists. A store added
// without a decision recorded here fails this test rather than being discovered
// by a later incident - the same shape as the backend's
// `test_all_routes_declare_access_policy` guardrail.
describe("the store matrix is complete", () => {
  // Stores that hold NO server-sourced data, with the reason each is exempt.
  // Purely local UI state, or client-side preferences that are the user's own
  // and carry no authorization decision in their content.
  const NO_SERVER_DATA = {
    "useExportStore.js": "export dialog form state",
    "useGenStackPrefsStore.js": "localStorage view preference",
    "useGridStore.js": "grid layout and display toggles",
    "useLightboxWindowStore.js":
      "whether the Lightbox is detached, and the picture id it shows",
    "useNoticeStore.js": "transient toast queue",
    "useScrapheapRetentionStore.js":
      "server-level policy from server-config.json, identical for every " +
      "credential - no scope dimension, so nothing to leak between them",
    "useSearchStore.js": "the user's own query text and history",
    "useSidebarStore.js": "sidebar open/collapsed state",
    "useSortStore.js": "the active sort order",
    "useTasksStore.js":
      "server-wide worker progress, owner-only, re-polled every few seconds",
    "useUserPrefsStore.js":
      "the owner's own preferences, re-hydrated from /config on login; " +
      "clearing them mid-transition would flash the theme (see the issue)",
    "useViewStore.js": "which view is open",
    "useWsStore.js": "the per-tab client id and socket status",
  };

  it("classifies every store as either reset-on-session-change or no-server-data", () => {
    const modules = import.meta.glob("./use*.js");
    const files = Object.keys(modules)
      .map((path) => path.replace("./", ""))
      .filter((name) => !name.endsWith(".test.js"));

    // A glob that resolved to nothing would make every assertion below pass
    // vacuously, which is the one way this guardrail could silently stop
    // guarding anything.
    expect(files.length).toBeGreaterThanOrEqual(20);

    const covered = new Set(STORES.map(({ name }) => `${name}.js`));
    const exempt = new Set(Object.keys(NO_SERVER_DATA));

    // Likewise, a renamed store would silently drop out of `covered`.
    for (const name of covered) expect(files).toContain(name);

    const unclassified = files.filter(
      (name) => !covered.has(name) && !exempt.has(name),
    );

    expect(unclassified).toEqual([]);
    // And the two lists must not disagree about the same store.
    expect(files.filter((n) => covered.has(n) && exempt.has(n))).toEqual([]);
  });
});
