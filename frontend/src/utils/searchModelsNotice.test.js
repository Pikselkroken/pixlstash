import { beforeEach, describe, expect, it } from "vitest";
import { createPinia, setActivePinia } from "pinia";

import { useNoticeStore } from "../stores/useNoticeStore";
import { noteSearchWithoutModels } from "./searchModelsNotice";

beforeEach(() => setActivePinia(createPinia()));

describe("noteSearchWithoutModels", () => {
  it("says to try again while the models load, on one card", () => {
    noteSearchWithoutModels("loading");
    noteSearchWithoutModels("loading");
    const { notices } = useNoticeStore();
    expect(notices).toHaveLength(1);
    expect(notices[0].level).toBe("info");
    expect(notices[0].text).toContain("still starting up");
  });

  it("warns, without promising a better answer, when they failed", () => {
    noteSearchWithoutModels("failed");
    const [notice] = useNoticeStore().notices;
    expect(notice.level).toBe("warning");
    expect(notice.text).toContain("could not be loaded");
    expect(notice.text).not.toContain("again");
  });
});
