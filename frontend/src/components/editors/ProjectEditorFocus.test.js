// The project editor puts the caret in its name field on open, as the person
// editor does, so a keyboard user can type the name without reaching for it.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";

vi.mock("../../api/projects", () => ({
  createProject: vi.fn(),
  updateProject: vi.fn(),
  deleteProject: vi.fn(),
}));

import ProjectEditor from "./ProjectEditor.vue";

const globalOpts = {
  global: {
    stubs: {
      AppDialog: {
        name: "AppDialog",
        props: ["open", "title"],
        emits: ["close"],
        template: '<div v-if="open"><slot /><slot name="footer" /></div>',
      },
      "v-icon": true,
    },
  },
};

beforeEach(() => {
  setActivePinia(createPinia());
});

describe("ProjectEditor focus on open", () => {
  it("focuses the name field of a new project", async () => {
    const wrapper = mount(ProjectEditor, {
      ...globalOpts,
      props: { open: false, project: null },
      attachTo: document.body,
    });
    await wrapper.setProps({ open: true });
    await flushPromises();

    const input = wrapper.find("input");
    expect(document.activeElement).toBe(input.element);
    wrapper.unmount();
  });

  it("focuses and selects the name of a project being edited", async () => {
    const wrapper = mount(ProjectEditor, {
      ...globalOpts,
      props: { open: false, project: { id: 4, name: "Trip" } },
      attachTo: document.body,
    });
    await wrapper.setProps({ open: true });
    await flushPromises();

    const input = wrapper.find("input").element;
    expect(document.activeElement).toBe(input);
    expect([input.selectionStart, input.selectionEnd]).toEqual([0, 4]);
    wrapper.unmount();
  });
});
