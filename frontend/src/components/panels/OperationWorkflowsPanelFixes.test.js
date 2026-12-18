// An operation's page, for what can be fixed on it: PixlStash's own stay at
// the top while they only lack a model or node, the ones that cannot do the
// job go to the list below, and a landed download checks the rows that
// lacked models again without the server's cached answer.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const preflightWorkflowRun = vi.fn();
vi.mock("../../api/workflows", () => ({
  preflightWorkflowRun: (...args) => preflightWorkflowRun(...args),
  getWorkflowCard: vi.fn(),
  duplicateWorkflow: vi.fn(),
  inpaintCopyWorkflow: vi.fn(),
  outpaintCopyWorkflow: vi.fn(),
  faceDetailerCopyWorkflow: vi.fn(),
  sheetCopyWorkflow: vi.fn(),
  deleteWorkflow: vi.fn(),
}));
vi.mock("../../api/modelDownloads", () => ({
  startModelDownload: vi.fn(),
  cancelModelDownload: vi.fn(),
}));
vi.mock("../../api/workers", () => ({ getWorkerProgress: vi.fn() }));

import OperationWorkflowsPanel from "./OperationWorkflowsPanel.vue";
import { useTasksStore } from "../../stores/useTasksStore";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";

const inpaint = (id) => ({ id, name: id, type: "inpaint", built_in: true });
const ANSWERS = {
  // Lacks a model PixlStash can fetch.
  models: [
    {
      code: "missing_models",
      models: [{ file: "a.safetensors", downloadable: true }],
    },
  ],
  // Lacks a node pack.
  nodes: [{ code: "missing_nodes" }],
  // Cannot do the job at all.
  broken: [{ code: "no_runnable_source" }],
  fine: [],
};

function answer(id) {
  return { groups: [{ reasons: ANSWERS[id] || [] }] };
}

async function mountPage() {
  const store = useWorkflowsStore();
  store.cards = [
    inpaint("models"),
    inpaint("nodes"),
    inpaint("broken"),
    inpaint("fine"),
    { id: "video", name: "video", type: "video", built_in: true },
  ];
  store.loaded = true;
  const wrapper = mount(OperationWorkflowsPanel, {
    props: { operation: "inpaint" },
    global: { stubs: { Tooltip: true } },
  });
  await flushPromises();
  return wrapper;
}

const section = (wrapper, n) => {
  const box = wrapper.findAll("ul.owp-box")[n];
  return box.findAll(".owp-name").map((name) => name.text());
};

beforeEach(() => {
  setActivePinia(createPinia());
  localStorage.clear();
  vi.clearAllMocks();
  preflightWorkflowRun.mockImplementation(async ({ workflow_id }) =>
    answer(workflow_id),
  );
});

describe("OperationWorkflowsPanel, fixing a workflow", () => {
  it("keeps a built-in that lacks a model or node at the top, and moves the rest below", async () => {
    const wrapper = await mountPage();
    expect(section(wrapper, 0)).toEqual(["fine", "models", "nodes"]);
    expect(section(wrapper, 1)).toEqual(["broken", "video"]);
    const below = wrapper.findAll("ul.owp-box")[1];
    expect(below.findAll(".owp-badge")).toHaveLength(2);
    expect(wrapper.findAll('[data-testid="fit-download"]')).toHaveLength(1);
  });

  it("checks the rows that lacked models again, afresh, when a download lands", async () => {
    await mountPage();
    preflightWorkflowRun.mockClear();
    preflightWorkflowRun.mockResolvedValue(answer("fine"));
    useTasksStore().downloadsLanded += 1;
    await flushPromises();
    expect(preflightWorkflowRun).toHaveBeenCalledTimes(1);
    expect(preflightWorkflowRun).toHaveBeenCalledWith(
      expect.objectContaining({ workflow_id: "models" }),
      { cached: false },
    );
  });
});
