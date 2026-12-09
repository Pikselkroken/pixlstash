import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

const api = vi.hoisted(() => ({
  listOperationChoices: vi.fn(),
  setOperationChoice: vi.fn(),
}));
vi.mock("../api/workflowOperations", () => api);

import { useWorkflowOperationsStore } from "./useWorkflowOperationsStore";
import { useNoticeStore } from "./useNoticeStore";
import { notifySessionReset } from "../utils/apiClient";

const menu = (listed) => ({
  operations: { inpaint: { listed, off: [], default_id: null } },
});

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
  localStorage.clear();
});

describe("the operation menus store", () => {
  it("keeps a save in flight when an older read lands over it", async () => {
    const store = useWorkflowOperationsStore();
    let answerSave;
    api.setOperationChoice.mockReturnValue(
      new Promise((resolve) => (answerSave = resolve)),
    );
    const saved = store.save("inpaint", { listed: ["mine"] });
    api.listOperationChoices.mockResolvedValue(menu([]));
    await store.load();
    expect(store.choiceOf("inpaint").listed).toEqual(["mine"]);
    answerSave(menu(["mine"]));
    await saved;
    // Once the save has landed, a read is taken again.
    api.listOperationChoices.mockResolvedValue(menu(["other"]));
    await store.load();
    expect(store.choiceOf("inpaint").listed).toEqual(["other"]);
  });

  it("puts a refused save back, says so, and reads again afterwards", async () => {
    const store = useWorkflowOperationsStore();
    api.setOperationChoice.mockRejectedValue(new Error("offline"));
    await store.save("inpaint", { listed: ["mine"] });
    expect(store.choiceOf("inpaint").listed).toEqual([]);
    expect(useNoticeStore().notices.some((n) => n.level === "error")).toBe(true);
    api.listOperationChoices.mockResolvedValue(menu(["other"]));
    await store.load();
    expect(store.choiceOf("inpaint").listed).toEqual(["other"]);
  });

  it("says when the menus could not be read", async () => {
    const store = useWorkflowOperationsStore();
    api.listOperationChoices.mockRejectedValue(new Error("offline"));
    await store.load();
    expect(useNoticeStore().notices.some((n) => n.level === "warning")).toBe(true);
  });

  it("drops a read started before a session change, and the remembered fits", async () => {
    const store = useWorkflowOperationsStore();
    localStorage.setItem("pixlstash:operationFits:v2", "{}");
    localStorage.setItem("pixlstash:operationFits:v1", "{}");
    let answer;
    api.listOperationChoices.mockReturnValue(
      new Promise((resolve) => (answer = resolve)),
    );
    const reading = store.load();
    notifySessionReset();
    answer(menu(["owner-only"]));
    await reading;
    expect(store.choiceOf("inpaint").listed).toEqual([]);
    expect(localStorage.getItem("pixlstash:operationFits:v2")).toBeNull();
    expect(localStorage.getItem("pixlstash:operationFits:v1")).toBeNull();
  });
});
