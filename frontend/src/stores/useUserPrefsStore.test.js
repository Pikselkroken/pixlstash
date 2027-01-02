import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { ref } from "vue";

const isReadOnly = ref(false);
vi.mock("../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  get isReadOnly() {
    return isReadOnly;
  },
}));

vi.mock("../api/config", () => ({
  getUserConfig: vi.fn(),
  patchUserConfig: vi.fn(),
}));

import { getUserConfig, patchUserConfig } from "../api/config";
import { useUserPrefsStore } from "./useUserPrefsStore";

beforeEach(() => {
  setActivePinia(createPinia());
  isReadOnly.value = false;
  getUserConfig.mockReset();
  patchUserConfig.mockReset();
});

describe("useUserPrefsStore consent persistence", () => {
  it("persists the whole consent choice in one request", async () => {
    patchUserConfig.mockResolvedValue({ status: "success" });
    const prefs = useUserPrefsStore();
    const decision = {
      check_for_updates: true,
      telemetry_send_install_id: true,
      telemetry_consent_prompted: true,
    };

    expect(await prefs.saveTelemetry(decision)).toBe(true);

    expect(patchUserConfig).toHaveBeenCalledTimes(1);
    expect(patchUserConfig).toHaveBeenCalledWith(decision);
    expect(prefs.checkForUpdates).toBe(true);
    expect(prefs.telemetrySendInstallId).toBe(true);
    expect(prefs.telemetryConsentPrompted).toBe(true);
  });

  it("applies none of the choice locally when the request fails", async () => {
    patchUserConfig.mockRejectedValue(new Error("offline"));
    const prefs = useUserPrefsStore();

    expect(
      await prefs.saveTelemetry({
        check_for_updates: true,
        telemetry_send_install_id: true,
        telemetry_consent_prompted: true,
      }),
    ).toBe(false);

    expect(prefs.checkForUpdates).toBe(null);
    expect(prefs.telemetrySendInstallId).toBe(false);
    expect(prefs.telemetryConsentPrompted).toBe(false);
  });
});

describe("font size", () => {
  it("is hydrated, saved and set as the root font size", async () => {
    patchUserConfig.mockResolvedValue({});
    const prefs = useUserPrefsStore();
    prefs.hydrateFontSize({ font_size: "small" });
    await Promise.resolve();
    expect(document.documentElement.style.fontSize).toBe("82.5%");
    await prefs.setFontSize("large");
    expect(patchUserConfig).toHaveBeenCalledWith({ font_size: "large" });
    expect(document.documentElement.style.fontSize).toBe("125%");
    await prefs.setFontSize("medium");
    expect(document.documentElement.style.fontSize).toBe("");
  });

  it("falls back to medium on an unknown value", () => {
    const prefs = useUserPrefsStore();
    prefs.hydrateFontSize({ font_size: "huge" });
    expect(prefs.fontSize).toBe("medium");
  });
});

describe("the tags for Q and R (#3898)", () => {
  it("are loaded, saved together and put back when a save is refused", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    getUserConfig.mockResolvedValue({ tag_shortcuts: ["portfolio", ""] });
    patchUserConfig.mockResolvedValue({});
    const prefs = useUserPrefsStore();
    expect(prefs.tagShortcutsLoaded).toBe(false);
    prefs.hydrateTagShortcuts({ tag_shortcuts: ["portfolio", ""] });
    expect(prefs.tagShortcutsLoaded).toBe(true);

    expect(prefs.tagShortcuts).toEqual([["portfolio"], []]);

    expect(await prefs.setTagShortcut(1, [" retouch ", "", "hero", "Hero"])).toBe(true);
    expect(patchUserConfig).toHaveBeenLastCalledWith({
      tag_shortcuts: [["portfolio"], ["retouch", "hero"]],
    });
    // The same tags again are no save.
    expect(await prefs.setTagShortcut(1, ["retouch", "hero"])).toBe(true);
    expect(patchUserConfig).toHaveBeenCalledTimes(1);

    patchUserConfig.mockRejectedValue(new Error("refused"));
    expect(await prefs.setTagShortcut(0, ["__tag"])).toBe(false);
    expect(prefs.tagShortcuts).toEqual([["portfolio"], ["retouch", "hero"]]);
  });

  it("keep the other key as another window left it", async () => {
    getUserConfig.mockResolvedValue({ tag_shortcuts: ["sky", ""] });
    patchUserConfig.mockResolvedValue({});
    const prefs = useUserPrefsStore();
    prefs.hydrateTagShortcuts({ tag_shortcuts: ["portfolio", ""] });

    expect(await prefs.setTagShortcut(1, "retouch")).toBe(true);

    expect(patchUserConfig).toHaveBeenCalledWith({
      tag_shortcuts: [["sky"], ["retouch"]],
    });
    expect(prefs.tagShortcuts).toEqual([["sky"], ["retouch"]]);
  });
});

describe("Smart score turns", () => {
  it("runs the next turn after a failed one, and the caller sees the failure", async () => {
    const prefs = useUserPrefsStore();
    const failed = prefs.inSmartScoreTurn(() => {
      throw new Error("save failed");
    });
    const next = prefs.inSmartScoreTurn(() => "read");

    await expect(failed).rejects.toThrow("save failed");
    await expect(next).resolves.toBe("read");
  });
});

describe("reduced motion", () => {
  it("is put on the page and saved, once per change", async () => {
    patchUserConfig.mockResolvedValue({});
    const prefs = useUserPrefsStore();
    const root = document.documentElement;
    await prefs.setReducedMotion(true);
    await prefs.setReducedMotion(true);
    expect(patchUserConfig).toHaveBeenCalledTimes(1);
    expect(patchUserConfig).toHaveBeenCalledWith({ reduced_motion: true });
    expect(root.hasAttribute("data-reduced-motion")).toBe(true);
    await prefs.setReducedMotion(false);
    expect(root.hasAttribute("data-reduced-motion")).toBe(false);
  });
});
