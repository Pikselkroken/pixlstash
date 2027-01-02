// The fold list and its sections together: jsdom lays nothing out, so the
// heights come from a stand-in ResizeObserver and `data-h`.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { resetFoldSections } from "../../composables/useFoldSections";
import FoldList from "./FoldList.vue";
import FoldSection from "./FoldSection.vue";

enableAutoUnmount(afterEach);

let observers = [];
const layout = async () => {
  observers.forEach((fire) => fire());
  await nextTick();
};
let paneHeight = 0;

beforeEach(() => {
  window.localStorage.clear();
  resetFoldSections();
  observers = [];
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(fire) {
        observers.push(fire);
      }
      observe() {}
      disconnect() {}
    },
  );
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(
    () => paneHeight,
  );
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(
    function height() {
      if (this.classList.contains("fold-section__head")) return 36;
      return Number(this.querySelector("[data-h]")?.dataset.h ?? 0);
    },
  );
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const Pane = {
  components: { FoldList, FoldSection },
  props: { hold: Boolean, tagsHeight: { type: Number, default: 200 } },
  emits: ["file"],
  template: `
    <FoldList :hold="hold">
      <FoldSection name="tags" label="Tags" :count="3" :rank="2">
        <template #summary>rain, coat</template>
        <template #actions><button class="copy">Copy</button></template>
        <div :data-h="tagsHeight"><input class="in-tags" /></div>
      </FoldSection>
      <FoldSection name="file" label="File" :rank="1" @update:open="$emit('file', $event)">
        <template #summary>PNG</template>
        <div data-h="100"><input class="in-file" /></div>
      </FoldSection>
    </FoldList>`,
};

async function mountPane(height, props = {}) {
  paneHeight = height;
  const wrapper = mount(Pane, {
    props,
    global: { stubs: { "v-icon": true } },
    attachTo: document.body,
  });
  await layout();
  return wrapper;
}
const part = (w, label) => w.find(`section[aria-label="${label}"]`);
const isOpen = (w, label) =>
  part(w, label).find(".fold-section__clip").attributes("inert") === undefined;
const press = (w, label) => part(w, label).find(".section-head").trigger("click");

describe("a fold list", () => {
  it("says the answer on a folded head and shows the verbs on an open one", async () => {
    const w = await mountPane(300);
    expect(isOpen(w, "Tags")).toBe(true);
    expect(part(w, "Tags").find(".copy").exists()).toBe(true);
    expect(part(w, "Tags").text()).not.toContain("rain, coat");
    // 300 less two heads leaves 228: tags, not the file.
    expect(isOpen(w, "File")).toBe(false);
    expect(part(w, "File").find(".section-head").text()).toContain("PNG");
    // Out of sight, but still mounted.
    expect(part(w, "File").find(".in-file").exists()).toBe(true);
  });

  it("opening one folds the one used longest ago, and more room brings it back", async () => {
    const w = await mountPane(300);
    await press(w, "File");
    expect([isOpen(w, "Tags"), isOpen(w, "File")]).toEqual([false, true]);
    expect(w.emitted("file").at(-1)).toEqual([true]);
    paneHeight = 372;
    await layout();
    expect([isOpen(w, "Tags"), isOpen(w, "File")]).toEqual([true, true]);
  });

  it("is remembered by the next list", async () => {
    const w = await mountPane(1000);
    await press(w, "Tags");
    w.unmount();
    observers = [];
    expect(isOpen(await mountPane(1000), "Tags")).toBe(false);
  });

  it("never folds the section being worked in", async () => {
    const w = await mountPane(372);
    await part(w, "File").find(".in-file").trigger("focusin");
    // The tags grow under it: they fold, not the section in use.
    await w.setProps({ tagsHeight: 260 });
    await layout();
    expect([isOpen(w, "Tags"), isOpen(w, "File")]).toEqual([false, true]);
  });

  it("scrolls the one section too tall for the pane inside itself", async () => {
    const w = await mountPane(172);
    const { style } = part(w, "Tags").find(".fold-section__clip").element;
    expect([style.maxHeight, style.overflowY]).toEqual(["100px", "auto"]);
  });

  it("keeps every height while held, then fits the new picture", async () => {
    const w = await mountPane(372);
    await w.setProps({ hold: true, tagsHeight: 20 });
    await layout();
    const body = () => part(w, "Tags").find(".fold-section__body").element;
    expect(body().style.minHeight).toBe("200px");
    // A press is still answered.
    await press(w, "File");
    expect(isOpen(w, "File")).toBe(false);
    await press(w, "File");
    await w.setProps({ hold: false, tagsHeight: 300 });
    await layout();
    expect(body().style.minHeight).toBe("");
    expect([isOpen(w, "Tags"), isOpen(w, "File")]).toEqual([false, true]);
  });
});

it("measures again when a hold ends, though nothing changes size then", async () => {
  const w = await mountPane(372);
  expect(isOpen(w, "File")).toBe(true);
  await w.setProps({ hold: true, tagsHeight: 260 });
  await layout();
  // No layout() after this: the observer has nothing new to report.
  await w.setProps({ hold: false });
  await nextTick();
  expect([isOpen(w, "Tags"), isOpen(w, "File")]).toEqual([true, false]);
});

it("outside a list, a section is a plain heading that does not fold", async () => {
  const w = mount(FoldSection, {
    props: { name: "tags", label: "Tags" },
    slots: { default: "<p class='body'>rain</p>" },
    global: { stubs: { "v-icon": true } },
  });
  expect(w.find(".section-head__chevron").exists()).toBe(false);
  await w.find(".section-head").trigger("click");
  expect(w.find(".fold-section__clip").attributes("inert")).toBeUndefined();
});
