import { describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
}));
vi.mock("../../api/skinDetail.js", () => ({ faceMapForPicture: vi.fn() }));

import SkinDetailLayerEditor from "./SkinDetailLayerEditor.vue";

const LIMITS = {
  strength: { freckles: [0, 1, 1], moles: [0.4, 0.65, 0.5], blemishes: [0, 1, 1] },
  freckles: { amount: [0, 0.67, 0.24], nose: [0, 1, 0.3] },
  max_moles: 3,
  max_blemishes: 8,
  blemish_count: [0, 8, 6],
};

describe("SkinDetailLayerEditor", () => {
  // An existing blemish layer opens at its own count (here 3, not the default
  // 6), so saving it without touching the count keeps its blemishes.
  it("an existing blemish layer opens and saves at its own count", async () => {
    const layer = {
      id: 8,
      name: "Blemishes · three",
      kind: "blemishes",
      set_ids: [1],
      blemishes: [{ id: "a" }, { id: "b" }, { id: "c" }],
    };
    const wrapper = mount(SkinDetailLayerEditor, {
      props: { layer, kind: "blemishes", characterId: 3, limits: LIMITS, strength: 1 },
    });
    expect(wrapper.get('[data-testid="skin-layer-count"]').element.value).toBe("3");
    await wrapper.get('[data-testid="skin-layer-save"]').trigger("click");
    expect(wrapper.emitted("save").at(-1)[0].body).toEqual({ count: 3 });
  });
});
