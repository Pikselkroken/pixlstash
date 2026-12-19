// The Font size control: three steps, bound to the user prefs store, which
// saves the choice with the user's settings.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { ref } from "vue";

vi.mock("vuetify/components", () => ({
  VSwitch: {
    name: "VSwitch",
    props: ["modelValue", "label", "disabled"],
    template: "<div />",
  },
}));
vi.mock("../../utils/apiClient", () => ({
  isReadOnly: ref(false),
  sessionContext: ref(null),
  onSessionReset: () => () => {},
  newOperationBatchId: () => "batch",
}));
vi.mock("../../api/pictures", () => ({
  clearGuestScoreSession: vi.fn(),
}));
vi.mock("../../api/config", () => ({
  patchUserConfig: vi.fn().mockResolvedValue({}),
}));

import { patchUserConfig } from "../../api/config";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";
import { systemReducedMotion } from "../../utils/reducedMotion";
import AppearanceSection from "./AppearanceSection.vue";

describe("AppearanceSection: Font size", () => {
  let pinia;

  beforeEach(() => {
    vi.clearAllMocks();
    pinia = createPinia();
    setActivePinia(pinia);
  });

  function mountSection() {
    return mount(AppearanceSection, {
      global: {
        plugins: [pinia],
        stubs: {
          AppSelect: true,
          AppButton: true,
          SettingsSliderRow: true,
          Segmented: false,
        },
      },
    });
  }

  it("offers Small, Medium and Large, with the current size on", async () => {
    const wrapper = mountSection();
    const font = wrapper.find('[aria-label="Font size"]');
    expect(font.findAll("button").map((b) => b.text())).toEqual([
      "Small",
      "Medium",
      "Large",
    ]);
    expect(font.find(".seg__opt--on").text()).toBe("Medium");
  });

  it("picking a size sets it on the store and saves it", async () => {
    const wrapper = mountSection();
    const store = useUserPrefsStore();
    const large = wrapper
      .find('[aria-label="Font size"]')
      .findAll("button")
      .find((b) => b.text() === "Large");
    await large.trigger("click");
    await flushPromises();

    expect(store.fontSize).toBe("large");
    expect(patchUserConfig).toHaveBeenCalledWith({ font_size: "large" });
  });

  it("the Reduced motion switch saves, and follows the system when it asks", async () => {
    const wrapper = mountSection();
    const motion = () =>
      wrapper
        .findAllComponents({ name: "VSwitch" })
        .find((s) => s.props("label").startsWith("Reduced motion"));
    expect(motion().props("modelValue")).toBe(false);

    motion().vm.$emit("update:modelValue", true);
    await flushPromises();
    expect(patchUserConfig).toHaveBeenCalledWith({ reduced_motion: true });
    expect(motion().props("modelValue")).toBe(true);
    await useUserPrefsStore().setReducedMotion(false);

    systemReducedMotion.value = true;
    await flushPromises();
    expect(motion().props("modelValue")).toBe(true);
    expect(motion().props("disabled")).toBe(true);
    expect(motion().props("label")).toContain("set by your system");
    systemReducedMotion.value = false;
  });
});
