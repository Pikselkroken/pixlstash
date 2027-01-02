// PictureSetEditor locking behaviour (picture-set locking, plan §3.2):
//   - a locked set renders its name/description/project/appearance fields
//     disabled (only the Locked checkbox stays active);
//   - saving a locked set sends ONLY { id, locked } (never the other fields,
//     which would 423 server-side), so unticking Locked + Save is the unlock
//     path;
//   - saving an UNLOCKED set sends only what was changed in the editor.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { h } from "vue";

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    apiClient: {
      get: vi.fn(),
      post: vi.fn().mockResolvedValue({ data: {} }),
      patch: vi.fn().mockResolvedValue({ data: {} }),
    },
    // The grid store reads it when it starts.
    isReadOnly: ref(false),
    // The entity list store registers with it when it starts.
    onSessionReset: () => () => {},
  };
});

// The editor imports VIcon directly from vuetify, which pulls in CSS vitest
// can't load; replace it with a trivial stub.
vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  // Tooltip.vue wraps VTooltip: render the activator only, as a closed tip does.
  VTooltip: {
    name: "VTooltip",
    setup: (_p, { slots }) => () => slots.activator?.({ props: {} }),
  },
}));

import { apiClient } from "../../utils/apiClient";
import { useGridStore } from "../../stores/useGridStore";
import PictureSetEditor from "./PictureSetEditor.vue";

// Lightweight stubs for the App* widgets so we can read their `disabled` prop
// and drive the Save button without pulling in the whole design-system tree.
const AppDialog = {
  name: "AppDialog",
  props: ["open", "title", "size"],
  template: `<div><slot /><slot name="footer" /></div>`,
};
const fieldStub = (name) => ({
  name,
  props: ["modelValue", "disabled", "label", "options", "rows", "multiple"],
  emits: ["update:modelValue"],
  template: `<div class="${name}-stub" :data-disabled="disabled ? 'true' : 'false'" :data-multiple="multiple ? 'true' : 'false'"></div>`,
});
const AppButton = {
  name: "AppButton",
  props: ["disabled", "variant"],
  emits: ["click"],
  template: `<button class="app-button-stub" :disabled="disabled" @click="$emit('click')"><slot /></button>`,
};
const VIcon = {
  name: "v-icon",
  setup: (_p, { slots }) => () => h("i", slots.default?.()),
};

// The editor reports save failures through `useNoticeStore`, so a mount needs an
// active Pinia even though these tests never assert on a notice.
const globalOpts = {
  plugins: [],
  stubs: {
    AppDialog,
    AppInput: fieldStub("AppInput"),
    AppTextarea: fieldStub("AppTextarea"),
    AppSelect: fieldStub("AppSelect"),
    AppButton,
    FieldLabel: { name: "FieldLabel", template: "<div><slot /></div>" },
    "v-icon": VIcon,
  },
};

function mountEditor(set) {
  return mount(PictureSetEditor, {
    props: { open: true, set, backendUrl: "http://x", projects: [] },
    global: globalOpts,
  });
}

const lockedSet = {
  id: 7,
  name: "Eval slice",
  description: "frozen",
  project_id: null,
  set_icon: "mdi-layers-triple",
  set_color: "#b0732b",
  locked: true,
};

beforeEach(() => {
  const pinia = createPinia();
  setActivePinia(pinia);
  globalOpts.plugins = [pinia];
  apiClient.get.mockReset();
  apiClient.post.mockClear();
  apiClient.patch.mockClear();
});

describe("PictureSetEditor - locked set", () => {
  it("disables name/description/project fields", () => {
    const wrapper = mountEditor(lockedSet);
    expect(wrapper.find(".AppInput-stub").attributes("data-disabled")).toBe(
      "true",
    );
    expect(wrapper.find(".AppTextarea-stub").attributes("data-disabled")).toBe(
      "true",
    );
    expect(wrapper.find(".AppSelect-stub").attributes("data-disabled")).toBe(
      "true",
    );
  });

  it("disables the appearance (icon/color) buttons", () => {
    const wrapper = mountEditor(lockedSet);
    const disabledButtons = wrapper
      .findAll("button.icon-btn, button.color-swatch")
      .filter((b) => b.attributes("disabled") !== undefined);
    // Every icon/colour button is disabled while locked.
    expect(disabledButtons.length).toBeGreaterThan(0);
    expect(
      wrapper
        .findAll("button.icon-btn, button.color-swatch")
        .every((b) => b.attributes("disabled") !== undefined),
    ).toBe(true);
  });

  it("keeps the Locked checkbox active and saves only { id, locked:false } on unlock", async () => {
    const wrapper = mountEditor(lockedSet);
    const checkbox = wrapper.find("input[type=checkbox]");
    expect(checkbox.exists()).toBe(true);
    expect(checkbox.element.disabled).toBe(false);

    // Untick Locked → save should PATCH only the unlock.
    await checkbox.setValue(false);
    const saveBtn = wrapper
      .findAll("button.app-button-stub")
      .find((b) => b.text().includes("Save"));
    await saveBtn.trigger("click");

    expect(apiClient.patch).toHaveBeenCalledTimes(1);
    const [url, body] = apiClient.patch.mock.calls[0];
    expect(url).toContain("/picture_sets/7");
    expect(body).toEqual({ id: 7, locked: false });
    // Crucially, the disabled fields are NOT sent (they would 423).
    expect(body).not.toHaveProperty("name");
    expect(body).not.toHaveProperty("set_color");
  });
});

describe("PictureSetEditor - unlocked set", () => {
  it("sends only what was changed, so another window's edit stays", async () => {
    const wrapper = mountEditor({ ...lockedSet, locked: false });
    // Fields are enabled.
    expect(wrapper.find(".AppInput-stub").attributes("data-disabled")).toBe(
      "false",
    );
    wrapper
      .findComponent({ name: "AppInput" })
      .vm.$emit("update:modelValue", "Eval slice 2");
    await wrapper.vm.$nextTick();
    const saveBtn = wrapper
      .findAll("button.app-button-stub")
      .find((b) => b.text().includes("Save"));
    await saveBtn.trigger("click");

    expect(apiClient.patch).toHaveBeenCalledTimes(1);
    const [, body] = apiClient.patch.mock.calls[0];
    expect(body).toEqual({ id: 7, name: "Eval slice 2" });
  });

  it("loads multiple projects and PATCHes the edit onto the stored list", async () => {
    const wrapper = mount(PictureSetEditor, {
      props: {
        open: true,
        set: { ...lockedSet, locked: false, project_ids: [1, 2] },
        backendUrl: "http://x",
        projects: [
          { id: 1, name: "One" },
          { id: 2, name: "Two" },
          { id: 3, name: "Three" },
        ],
      },
      global: globalOpts,
    });
    const projectSelect = wrapper.findComponent({ name: "AppSelect" });
    expect(projectSelect.attributes("data-multiple")).toBe("true");
    expect(projectSelect.props("modelValue")).toEqual(["1", "2"]);

    // Another window has put the set in 7 since the form opened.
    apiClient.get.mockResolvedValue({
      data: { id: 7, project_ids: [1, 2, 7] },
    });
    projectSelect.vm.$emit("update:modelValue", ["2", "3"]);
    await wrapper.vm.$nextTick();
    const saveBtn = wrapper
      .findAll("button.app-button-stub")
      .find((button) => button.text().includes("Save"));
    await saveBtn.trigger("click");
    await flushPromises();

    expect(apiClient.patch).toHaveBeenCalledTimes(1);
    const [, body] = apiClient.patch.mock.calls[0];
    expect(body).toMatchObject({ project_ids: [2, 7, 3] });
    expect(body).not.toHaveProperty("project_id");
  });
});

// The adapter tray is wired here, not tested here - `AdapterTray.test.js` owns
// its behaviour. What only this file can prove is the WIRING: that the editor
// mounts it at all, and that it hands it this set rather than some other
// entity. Both are invisible to the tray's own suite, and a tray pointed at the
// wrong entity type renders another entity's adapters under this set's name.
describe("PictureSetEditor - colour grid", () => {
  // The grid scrolls top to bottom only. With overflow-x left visible it
  // computes to auto, and at a 150% display scale the selected swatch's
  // scale(1.1) overhang showed an empty horizontal scrollbar. jsdom does no
  // layout, so this reads the rule from the stylesheet.
  it("never scrolls sideways", async () => {
    const { readFileSync } = await import("node:fs");
    const path = `${process.cwd()}/src/components/editors/PictureSetEditor.vue`;
    const css = readFileSync(path, "utf8")
      .split("<style scoped>")[1]
      .replace(/\/\*[\s\S]*?\*\//g, "");
    const body = css
      .split("}")
      .find((rule) => rule.split("{")[0].trim() === ".color-grid")
      ?.split("{")[1];
    expect(body).toBeTruthy();
    expect(body).toMatch(/overflow-y:\s*auto;/);
    expect(body).toMatch(/overflow-x:\s*hidden;/);
  });
});

const AdapterTrayStub = {
  name: "AdapterTray",
  props: ["entityType", "entityId"],
  template: `<div class="adapter-tray-stub" :data-type="entityType" :data-id="entityId"></div>`,
};

describe("PictureSetEditor - adapter tray", () => {
  function mountWithTray(props) {
    return mount(PictureSetEditor, {
      props: { backendUrl: "http://x", projects: [], ...props },
      global: {
        ...globalOpts,
        stubs: { ...globalOpts.stubs, AdapterTray: AdapterTrayStub },
      },
    });
  }

  it("points the tray at this set", () => {
    const tray = mountWithTray({ open: true, set: lockedSet }).find(
      ".adapter-tray-stub",
    );
    expect(tray.exists()).toBe(true);
    expect(tray.attributes("data-type")).toBe("set");
    expect(tray.attributes("data-id")).toBe("7");
  });

  it("shows it even for a locked set, because it is read-only", () => {
    // Everything else on this dialog is disabled while the set is locked. The
    // tray writes nothing, so hiding it would withhold a fact for no reason.
    expect(
      mountWithTray({ open: true, set: lockedSet })
        .find(".adapter-tray-stub")
        .exists(),
    ).toBe(true);
  });

  it("does not mount it before the dialog has ever been opened", () => {
    // The mount is what triggers the read, and the hosts keep this component
    // alive for the life of the view. Once opened it stays mounted - including
    // through the close, so the widest row does not vanish from under the leave
    // transition - and re-reads via its key on the next open. What must never
    // happen is a read for a dialog the user has not opened at all.
    expect(
      mountWithTray({ open: false, set: lockedSet })
        .find(".adapter-tray-stub")
        .exists(),
    ).toBe(false);
  });
});

describe("PictureSetEditor - smart sets (#2148)", () => {
  const saveButton = (wrapper) =>
    wrapper
      .findAll("button.app-button-stub")
      .find((b) => b.text().includes("Save"));

  it("creates a smart set with the filter it was opened with", async () => {
    apiClient.post.mockResolvedValueOnce({
      data: { status: "success", picture_set: { id: 9, name: "Best" } },
    });
    const wrapper = mountEditor({
      name: "Best",
      smart_filter: "tag=portrait&min_score=4",
      smart_summary: "Tag portrait · Score 4+",
    });
    expect(wrapper.findComponent({ name: "AppDialog" }).props("title")).toBe(
      "New smart set",
    );
    expect(wrapper.find("[data-testid=smart-set-line]").text()).toContain(
      "Fills itself with Tag portrait · Score 4+",
    );

    await saveButton(wrapper).trigger("click");
    expect(apiClient.post).toHaveBeenCalledTimes(1);
    const [, body] = apiClient.post.mock.calls[0];
    expect(body).toMatchObject({
      name: "Best",
      smart_filter: "tag=portrait&min_score=4",
      smart_summary: "Tag portrait · Score 4+",
    });
  });

  it("says a hand-edited smart set is custom, and never resends its filter", async () => {
    const wrapper = mountEditor({
      ...lockedSet,
      locked: false,
      smart: { filter: "tag=cat", summary: "Tag cat", removed: [3], custom: true },
    });
    expect(wrapper.findComponent({ name: "AppDialog" }).props("title")).toBe(
      "Edit picture set",
    );
    expect(wrapper.find("[data-testid=smart-set-line]").text()).toContain(
      "Custom: you added or took out pictures by hand.",
    );
    await saveButton(wrapper).trigger("click");
    const [, body] = apiClient.patch.mock.calls[0];
    expect(body).not.toHaveProperty("smart_filter");
    expect(body).not.toHaveProperty("smart");
  });

  // The save runs the filter again on the server, and the change events name
  // this tab, so the grid keeps them back as its own echo. It must read the
  // view again itself.
  it("reads the grid again after saving an existing smart set", async () => {
    const gridStore = useGridStore();
    const wrapper = mountEditor({
      ...lockedSet,
      smart: { filter: "tag=cat", summary: "Tag cat", removed: [], custom: false },
    });
    const before = gridStore.gridVersion;
    await saveButton(wrapper).trigger("click");
    await flushPromises();
    expect(apiClient.patch).toHaveBeenCalledTimes(1);
    expect(gridStore.gridVersion).toBe(before + 1);
  });

  // Creating a smart set runs every other unlocked smart set's filter too, and
  // those events name this tab as well.
  it("reads the grid again after creating a smart set", async () => {
    const gridStore = useGridStore();
    const before = gridStore.gridVersion;
    apiClient.post.mockResolvedValueOnce({
      data: { status: "success", picture_set: { id: 9, name: "Best" } },
    });
    const created = mountEditor({ name: "Best", smart_filter: "tag=portrait" });
    await saveButton(created).trigger("click");
    await flushPromises();
    expect(apiClient.post).toHaveBeenCalledTimes(1);
    expect(gridStore.gridVersion).toBe(before + 1);
  });

  it("leaves the grid alone after saving an ordinary set", async () => {
    const gridStore = useGridStore();
    const before = gridStore.gridVersion;
    const ordinary = mountEditor({ ...lockedSet, locked: false });
    await saveButton(ordinary).trigger("click");
    await flushPromises();
    expect(apiClient.patch).toHaveBeenCalledTimes(1);
    expect(gridStore.gridVersion).toBe(before);
  });

  it("draws no smart line for an ordinary set", () => {
    const wrapper = mountEditor({ ...lockedSet, locked: false });
    expect(wrapper.find("[data-testid=smart-set-line]").exists()).toBe(false);
    expect(wrapper.findComponent({ name: "AppDialog" }).props("title")).toBe(
      "Edit picture set",
    );
  });
});
