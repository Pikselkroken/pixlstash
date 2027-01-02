// Saving a project sends only what was changed in the editor.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
vi.mock("../../api/projects", () => ({
  createProject: vi.fn(),
  updateProject: vi.fn(),
  deleteProject: vi.fn(),
}));

import { updateProject } from "../../api/projects";
import ProjectEditor from "./ProjectEditor.vue";

function mountEditor() {
  return mount(ProjectEditor, {
    props: {
      open: true,
      project: { id: 4, name: "Book", description: "First draft" },
    },
    global: {
      stubs: {
        AppDialog: {
          props: ["open", "title", "size"],
          template: "<div><slot /><slot name='footer' /></div>",
        },
      },
    },
  });
}

async function saveWithDescription(text) {
  const wrapper = mountEditor();
  wrapper
    .findComponent({ name: "AppTextarea" })
    .vm.$emit("update:modelValue", text);
  await wrapper.vm.$nextTick();
  await wrapper
    .findAll("button")
    .find((button) => button.text().includes("Save"))
    .trigger("click");
  await flushPromises();
}

beforeEach(() => {
  setActivePinia(createPinia());
  updateProject.mockReset().mockResolvedValue({});
});

describe("ProjectEditor - saving a project", () => {
  it("sends only what was changed, so another window's rename stays", async () => {
    await saveWithDescription("Second draft");
    expect(updateProject).toHaveBeenCalledWith(4, {
      description: "Second draft",
    });
  });

  it("empties the description", async () => {
    await saveWithDescription(" ");
    // The server reads null as "not changed".
    expect(updateProject).toHaveBeenCalledWith(4, { description: "" });
  });
});
