// The Guide wizard's Escape ends it, but the Escape that drops an input
// method's composition (a guide step can ask for typing in the search field)
// belongs to the input method.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vue-router", () => ({
  useRoute: () => ({ path: "/", query: {} }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));
vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return { isReadOnly: ref(false), onSessionReset: () => () => {} };
});

import GuideWizard from "./GuideWizard.vue";
import { useGuideStore } from "../../stores/useGuideStore";

enableAutoUnmount(afterEach);

beforeEach(() => setActivePinia(createPinia()));

function pressEscape(init = {}) {
  window.dispatchEvent(
    new KeyboardEvent("keydown", {
      key: "Escape",
      bubbles: true,
      cancelable: true,
      ...init,
    }),
  );
}

describe("GuideWizard - Escape", () => {
  it("leaves an input method's Escape to it and ends on a plain one", () => {
    const guide = useGuideStore();
    const end = vi.spyOn(guide, "endWizard");
    mount(GuideWizard, {
      props: { openSettings: vi.fn() },
      global: { stubs: { VIcon: true } },
      attachTo: document.body,
    });
    pressEscape({ isComposing: true });
    pressEscape({ keyCode: 229 });
    expect(end).not.toHaveBeenCalled();
    pressEscape();
    expect(end).toHaveBeenCalledTimes(1);
  });
});
