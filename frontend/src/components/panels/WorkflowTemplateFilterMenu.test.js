// The Templates tab's Filters panel takes the search key's focus request.

import { describe, it, expect, beforeEach } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

import WorkflowTemplateFilterMenu from "./WorkflowTemplateFilterMenu.vue";
import { useWorkflowTemplatesStore } from "../../stores/useWorkflowTemplatesStore";

describe("WorkflowTemplateFilterMenu", () => {
  beforeEach(() => setActivePinia(createPinia()));

  it("focuses the name field when the request that opened it came first", async () => {
    // The view bumps the request and opens the menu in one go, so the panel
    // mounts already holding it.
    const wrapper = mount(WorkflowTemplateFilterMenu, {
      props: { focusNameRequest: 1 },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    await flushPromises();
    expect(document.activeElement).toBe(wrapper.find("input").element);
    wrapper.unmount();
  });

  it("finds categories by search and ticks several, as ComfyUI's list does", async () => {
    const store = useWorkflowTemplatesStore();
    store.templates = [
      { key: "default/a", source: "builtin", categories: ["Image"] },
      { key: "default/b", source: "builtin", categories: ["Video"] },
      { key: "default/c", source: "builtin", categories: ["Video Tools"] },
    ];
    const wrapper = mount(WorkflowTemplateFilterMenu, {
      props: { open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    await wrapper.find('[data-kind="category"]').trigger("click");
    await flushPromises();
    const sub = () => wrapper.find('[data-testid="wtf-sub-category"]');
    const rows = () => sub().findAll('[data-testid="wtf-option"]');
    const labels = () => rows().map((row) => row.text());
    expect(labels()).toEqual(["Image1", "Video1", "Video Tools1"]);
    await sub().find("input").setValue("video");
    expect(labels()).toEqual(["Video1", "Video Tools1"]);
    // Several at once, as ComfyUI's own.
    await rows()[0].find("input").setValue(true);
    await rows()[1].find("input").setValue(true);
    expect(store.filters.category).toEqual(["Video", "Video Tools"]);
    // A ticked row stays whatever is typed.
    await sub().find("input").setValue("image");
    expect(labels()).toEqual(["Image1", "Video1", "Video Tools1"]);
    await rows()[1].find("input").setValue(false);
    expect(store.filters.category).toEqual(["Video Tools"]);
    wrapper.unmount();
  });

  it("keeps Enter in a search that matches nothing from the menu", async () => {
    // With no row under it the field is the menu's last control, where the
    // menu reads Enter as "close".
    const store = useWorkflowTemplatesStore();
    store.templates = [
      { key: "default/a", source: "builtin", categories: ["Image"] },
    ];
    const wrapper = mount(WorkflowTemplateFilterMenu, {
      props: { open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    const reached = [];
    wrapper.element.addEventListener("keydown", (e) => reached.push(e.key));
    await wrapper.find('[data-kind="category"]').trigger("click");
    await flushPromises();
    const field = wrapper.find('[data-testid="wtf-sub-category"] input');
    await field.setValue("nothing");
    await field.trigger("keydown", { key: "Enter" });
    expect(reached).toEqual([]);
    wrapper.unmount();
  });

  it("leaves an input method's ↓ in the name and search fields to it", async () => {
    const store = useWorkflowTemplatesStore();
    store.templates = [
      { key: "default/a", source: "builtin", categories: ["Image"] },
    ];
    const wrapper = mount(WorkflowTemplateFilterMenu, {
      props: { open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    const composing = [{ isComposing: true }, { keyCode: 229 }];
    const name = wrapper.find(
      'input[aria-label="Filter templates by title, tag or model"]',
    );
    name.element.focus();
    for (const init of composing) {
      await name.trigger("keydown", { key: "ArrowDown", ...init });
      expect(document.activeElement).toBe(name.element);
    }
    await name.trigger("keydown", { key: "ArrowDown" });
    expect(document.activeElement).toBe(
      wrapper.find('[data-kind="category"]').element,
    );

    await wrapper.find('[data-kind="category"]').trigger("click");
    await flushPromises();
    const sub = wrapper.find('[data-testid="wtf-sub-category"]');
    const field = sub.find("input");
    field.element.focus();
    for (const init of composing) {
      await field.trigger("keydown", { key: "ArrowDown", ...init });
      expect(document.activeElement).toBe(field.element);
    }
    await field.trigger("keydown", { key: "ArrowDown" });
    expect(document.activeElement).toBe(
      sub.find('[data-testid="wtf-option"] input').element,
    );
    wrapper.unmount();
  });

  it("draws the PixlStash mark on its own pack's row only", async () => {
    const store = useWorkflowTemplatesStore();
    store.templates = [
      { key: "Alpha/a", source: "pack", module: "Alpha" },
      { key: "ComfyUI-PixlStash/b", source: "pack", module: "ComfyUI-PixlStash" },
    ];
    const wrapper = mount(WorkflowTemplateFilterMenu, {
      props: { open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    await wrapper.find('[data-kind="category"]').trigger("click");
    await flushPromises();
    const rows = wrapper
      .find('[data-testid="wtf-sub-category"]')
      .findAll('[data-testid="wtf-option"]');
    expect(rows.map((row) => row.text())).toEqual(["PixlStash1", "Alpha1"]);
    expect(
      rows.map((row) => row.find('[data-testid="wtf-option-pixlstash"]').exists()),
    ).toEqual([true, false]);
    wrapper.unmount();
  });
});
