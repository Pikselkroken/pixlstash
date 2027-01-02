// LightboxDescriptionPanel - ending an edit returns the keyboard to the overlay.
//
// The regression this pins: after Enter saved the description (or Escape
// cancelled the edit), the textarea kept DOM focus, so the lightbox's Ctrl+Z -
// which rightly defers to typing targets - stayed dead until a click. Ending
// an edit must blur the field and tell the parent, which refocuses its canvas.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

const patchPicture = vi.fn();
const resetPictureDescription = vi.fn();
const listTaggers = vi.fn();

vi.mock("../../api/pictures", () => ({
  patchPicture: (...a) => patchPicture(...a),
  resetPictureDescription: (...a) => resetPictureDescription(...a),
}));

vi.mock("../../api/taggers", () => ({
  listTaggers: (...a) => listTaggers(...a),
}));

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return { isReadOnly: ref(false) };
});

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  VProgressCircular: { name: "v-progress-circular", template: "<i></i>" },
  VTooltip: { name: "v-tooltip", template: "<span></span>" },
}));

import LightboxDescriptionPanel from "./LightboxDescriptionPanel.vue";
import FoldList from "../widgets/FoldList.vue";
import { foldSection, resetFoldSections } from "../../composables/useFoldSections";
import { useNoticeStore } from "../../stores/useNoticeStore";
import {
  activeConfirm,
  registerConfirmHost,
  resolveConfirm,
  unregisterConfirmHost,
} from "../../composables/useConfirm";

const IMAGE = { id: 7, description: "a quiet harbour" };

function mountPanel(props = {}, options = {}) {
  return mount(LightboxDescriptionPanel, {
    props: { image: IMAGE, backendUrl: "http://b.test", ...props },
    attachTo: document.body,
    ...options,
  });
}

// v-menu is not registered here; render its activator so the caret mounts.
const WITH_MENU = {
  global: {
    stubs: {
      "v-menu": { template: '<span><slot name="activator" :props="{}" /></span>' },
    },
  },
};

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
  patchPicture.mockResolvedValue({});
  listTaggers.mockResolvedValue([]);
});

describe("LightboxDescriptionPanel - ending an edit", () => {
  it("saves on Enter, blurs the field and signals editing-finished", async () => {
    const w = mountPanel();
    const area = w.find("textarea");
    await area.trigger("focus");
    expect(w.vm.isEditingDescription).toBe(true);

    await area.setValue("a louder harbour");
    await area.trigger("keydown.enter");
    await Promise.resolve();
    await w.vm.$nextTick();

    expect(patchPicture).toHaveBeenCalledWith(7, {
      description: "a louder harbour",
      base_description: "a quiet harbour",
    });
    expect(w.emitted("update-description")).toBeTruthy();
    expect(w.emitted("editing-finished")).toBeTruthy();
    expect(document.activeElement).not.toBe(area.element);
  });

  it("does not save or cancel on an input method's Enter or Escape", async () => {
    const w = mountPanel();
    const area = w.find("textarea");
    await area.trigger("focus");
    await area.setValue("a louder harbour");
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await area.trigger("keydown", { key: "Enter", ...init });
      await area.trigger("keydown", { key: "Escape", ...init });
    }
    expect(patchPicture).not.toHaveBeenCalled();
    expect(w.vm.isEditingDescription).toBe(true);
    w.unmount();
  });

  it("cancel blurs the field and signals editing-finished too", async () => {
    const w = mountPanel();
    const area = w.find("textarea");
    await area.trigger("focus");
    w.vm.cancelEditDescription();
    await w.vm.$nextTick();

    expect(w.emitted("editing-finished")).toBeTruthy();
    expect(w.vm.isEditingDescription).toBe(false);
    expect(document.activeElement).not.toBe(area.element);
  });

  it("the Save button saves the text when focus reaches it first", async () => {
    // A mouse press (or Tab) moves focus from the field to Save before the
    // click lands. That must not end the edit and throw the text away.
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("a louder harbour");

    const save = w.find('button[aria-label="Save description"]');
    save.element.focus();
    await w.vm.$nextTick();
    expect(w.vm.isEditingDescription).toBe(true);

    await w.find('button[aria-label="Save description"]').trigger("click");
    await Promise.resolve();
    await w.vm.$nextTick();
    expect(patchPicture).toHaveBeenCalledWith(7, {
      description: "a louder harbour",
      base_description: "a quiet harbour",
    });
    w.unmount();
  });

  it("focus returning from Save to the field keeps the typed text", async () => {
    // Tab to Save, then Shift+Tab back: the edit is still open, so the field
    // must not reload the stored description over the draft.
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("a louder harbour");

    w.find('button[aria-label="Save description"]').element.focus();
    await w.vm.$nextTick();
    area.element.focus();
    await w.vm.$nextTick();
    expect(area.element.value).toBe("a louder harbour");
    w.unmount();
  });

  it("a click in the field during an edit keeps the typed text", async () => {
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("a louder harbour");

    await area.trigger("click");
    await w.vm.$nextTick();
    expect(area.element.value).toBe("a louder harbour");
    w.unmount();
  });

  it("a failed save keeps the text when the busy Save button loses focus", async () => {
    // Chromium moves focus off a button that becomes disabled. A keyboard
    // Save disables its own button, and that focus loss must not cancel the
    // edit while the request runs, or a failed save loses the text.
    let rejectSave;
    patchPicture.mockReturnValue(
      new Promise((_, reject) => {
        rejectSave = reject;
      }),
    );
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("a louder harbour");

    const save = w.find('button[aria-label="Save description"]');
    save.element.focus();
    await save.trigger("click");
    await w.vm.$nextTick();
    save.element.dispatchEvent(
      new FocusEvent("focusout", { bubbles: true, relatedTarget: null }),
    );
    rejectSave(new Error("offline"));
    await Promise.resolve();
    await w.vm.$nextTick();

    expect(w.vm.isEditingDescription).toBe(true);
    expect(area.element.value).toBe("a louder harbour");
    w.unmount();
  });

  it("pressing Save or Cancel keeps the caret in the field", async () => {
    const w = mountPanel();
    w.find("textarea").element.focus();
    await w.vm.$nextTick();
    for (const label of ["Save description", "Cancel editing"]) {
      const press = new MouseEvent("mousedown", { cancelable: true });
      w.find(`button[aria-label="${label}"]`).element.dispatchEvent(press);
      expect(press.defaultPrevented).toBe(true);
    }
    w.unmount();
  });

  it("focus leaving the editor still cancels the edit", async () => {
    const outside = document.createElement("button");
    document.body.appendChild(outside);
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("a louder harbour");

    outside.focus();
    await w.vm.$nextTick();
    expect(w.vm.isEditingDescription).toBe(false);
    expect(area.element.value).toBe("a quiet harbour");
    expect(patchPicture).not.toHaveBeenCalled();
    w.unmount();
    outside.remove();
  });

  it("moving to another picture ends the edit, so Save cannot write to it", async () => {
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("text for picture 7");

    await w.setProps({ image: { id: 8, description: "picture 8's own" } });
    await w.vm.$nextTick();

    expect(w.vm.isEditingDescription).toBe(false);
    expect(w.find('button[aria-label="Save description"]').exists()).toBe(false);
    expect(w.find("textarea").element.value).toBe("picture 8's own");
    expect(patchPicture).not.toHaveBeenCalled();
    w.unmount();
  });

  it("moving to another picture ends the edit, so Enter cannot write to it", async () => {
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("text for picture 7");

    await w.setProps({ image: { id: 8, description: "picture 8's own" } });
    await w.vm.$nextTick();
    await w.find("textarea").trigger("keydown.enter");
    await Promise.resolve();

    expect(patchPicture).not.toHaveBeenCalled();
    expect(w.find("textarea").element.value).toBe("picture 8's own");
    w.unmount();
  });

  it("a fresh copy of the same picture keeps the edit", async () => {
    // The lightbox replaces the picture object when it rereads it.
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("a louder harbour");

    await w.setProps({ image: { ...IMAGE } });
    await w.vm.$nextTick();

    expect(w.vm.isEditingDescription).toBe(true);
    expect(w.find("textarea").element.value).toBe("a louder harbour");
    w.unmount();
  });

  it("adopts an external description change while not editing", async () => {
    // This is the panel half of undo/redo reaching an open overlay: the
    // parent refetches metadata and the prop moves; the field must follow.
    const w = mountPanel();
    await w.setProps({ image: { id: 7, description: "restored text" } });
    await w.vm.$nextTick();
    expect(w.find("textarea").element.value).toBe("restored text");
  });
});

describe("LightboxDescriptionPanel - a description it does not know", () => {
  // The grid's rows carry no description, so until the lightbox's read lands
  // (or when it fails) the picture has none on the client while the server
  // may hold one.
  const UNREAD = { id: 7 };
  const regenerate = (w) =>
    w.find('button[aria-label^="Regenerate description - "]');
  const regenerateWith = (w) =>
    w.find('button[aria-label="Regenerate description with a specific model..."]');
  const status = (w) => w.find('[role="status"]');

  it("while the read is loading: the field cannot be edited or saved", async () => {
    const w = mountPanel({ image: UNREAD });
    const area = w.find("textarea");
    expect(area.exists()).toBe(true);
    area.element.focus();
    await area.trigger("click");
    await w.vm.$nextTick();
    expect(w.vm.isEditingDescription).toBe(false);
    expect(area.attributes("readonly")).toBeDefined();
    expect(w.find('button[aria-label="Save description"]').exists()).toBe(false);

    await w.vm.saveDescription();
    expect(patchPicture).not.toHaveBeenCalled();
    expect(w.find(".section-head__count").exists()).toBe(false);
    w.unmount();
  });

  it("while the read is loading: regenerate is off", async () => {
    const w = mountPanel({ image: UNREAD }, WITH_MENU);
    expect(regenerate(w).attributes("disabled")).toBeDefined();
    expect(regenerateWith(w).attributes("disabled")).toBeDefined();
    await w.vm.refreshDescription();
    expect(patchPicture).not.toHaveBeenCalled();
    w.unmount();
  });

  it("a picture whose description is known to be empty can be edited", async () => {
    const w = mountPanel({ image: { id: 7, description: null } }, WITH_MENU);
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    expect(w.vm.isEditingDescription).toBe(true);
    expect(regenerate(w).attributes("disabled")).toBeUndefined();
    w.unmount();
  });

  it("a failed read says so, offers no field to type in and shows no count", () => {
    const w = mountPanel({ image: UNREAD, readFailed: true });
    expect(status(w).text()).toContain("Couldn't read this picture's description.");
    expect(w.find("textarea").exists()).toBe(false);
    expect(w.find(".section-head__count").exists()).toBe(false);
    w.unmount();
  });

  it("a failed read cannot be saved over or regenerated", async () => {
    const w = mountPanel({ image: UNREAD, readFailed: true }, WITH_MENU);
    w.vm.selectText("harbour");
    await w.vm.saveDescription();
    expect(regenerate(w).attributes("disabled")).toBeDefined();
    expect(regenerateWith(w).attributes("disabled")).toBeDefined();
    await w.vm.refreshDescription();
    expect(patchPicture).not.toHaveBeenCalled();
    w.unmount();
  });

  it("a failed read offers Try again, which asks the parent to read again", async () => {
    const w = mountPanel({ image: UNREAD, readFailed: true });
    const retry = status(w).find("button");
    expect(retry.text()).toBe("Try again");
    await retry.trigger("click");
    expect(w.emitted("retry-read")).toEqual([[]]);
    w.unmount();
  });

  it("Try again keeps the focus while it reads, and hands it back after", async () => {
    const w = mountPanel({ image: UNREAD, readFailed: true });
    const retry = status(w).find("button");
    retry.element.focus();
    await retry.trigger("click");
    // The parent starts the read: the description is loading again.
    await w.setProps({ readFailed: false });
    const busy = status(w).find("button");
    expect(busy.element).toBe(retry.element);
    expect(busy.attributes("aria-disabled")).toBe("true");
    expect(document.activeElement).toBe(retry.element);
    expect(status(w).text()).toContain("Reading the description again");
    expect(w.find("textarea").exists()).toBe(false);
    // A second press while it reads asks for nothing.
    await busy.trigger("click");
    expect(w.emitted("retry-read")).toHaveLength(1);

    // It fails again: said again, and the focus stays on Try again.
    await w.setProps({ readFailed: true });
    expect(status(w).text()).toContain("Couldn't read this picture's description.");
    expect(document.activeElement).toBe(retry.element);
    expect(retry.attributes("aria-disabled")).toBeUndefined();

    // Then it reads: the button goes, and the keyboard goes back to the parent.
    await retry.trigger("click");
    await w.setProps({ readFailed: false });
    await w.setProps({ image: IMAGE });
    expect(status(w).find("button").exists()).toBe(false);
    expect(w.emitted("editing-finished")).toHaveLength(1);
    w.unmount();
  });

  it("the status region is on the page before a read fails", async () => {
    // A live region only announces a change to a region already in the page.
    const w = mountPanel({ image: UNREAD });
    const region = status(w);
    expect(region.exists()).toBe(true);
    expect(region.text()).toBe("");
    await w.setProps({ readFailed: true });
    expect(status(w).element).toBe(region.element);
    expect(region.text()).toContain("Couldn't read this picture's description.");
    w.unmount();
  });

  it("drops an edit when the description stops being known", async () => {
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("typed over nothing");
    expect(w.vm.isEditingDescription).toBe(true);

    await w.setProps({ image: { id: 7 }, readFailed: true });
    await w.vm.saveDescription();

    expect(w.vm.isEditingDescription).toBe(false);
    expect(patchPicture).not.toHaveBeenCalled();
    w.unmount();
  });

  it("offers the field again once the description is read", async () => {
    const w = mountPanel({ image: UNREAD, readFailed: true });
    await w.setProps({ image: IMAGE, readFailed: false });
    expect(w.find("textarea").element.value).toBe("a quiet harbour");
    expect(status(w).text()).toBe("");
    w.unmount();
  });
});

describe("LightboxDescriptionPanel - a description file changed outside", () => {
  it("a reset the server refuses does not offer to save text", async () => {
    patchPicture.mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail:
            "The picture's description file was changed outside PixlStash " +
            "and has been read in. Save again to replace it with your text.",
        },
      },
    });
    const w = mountPanel();
    await w.vm.refreshDescription();

    expect(patchPicture).toHaveBeenCalledWith(7, { description: null });
    expect(useNoticeStore().notices.at(-1).text).toBe(
      "Couldn't reset the description. Its description file was changed " +
        "outside PixlStash and has been read in. Reset again to replace it.",
    );
  });
});

describe("LightboxDescriptionPanel - a description that changed during the edit", () => {
  const CHANGED = {
    response: {
      status: 409,
      data: {
        detail: {
          code: "description_changed",
          message: "This description changed after you started editing.",
          description: "a harbour at dusk, by the captioner",
        },
      },
    },
  };

  async function refusedEdit() {
    patchPicture.mockRejectedValueOnce(CHANGED);
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("my harbour");
    await area.trigger("keydown.enter");
    await Promise.resolve();
    await w.vm.$nextTick();
    return w;
  }

  it("keeps the edit open and offers both choices, with no error notice", async () => {
    const w = await refusedEdit();

    expect(patchPicture).toHaveBeenCalledWith(7, {
      description: "my harbour",
      base_description: "a quiet harbour",
    });
    const alert = w.find(".description-conflict");
    expect(alert.attributes("role")).toBe("alert");
    expect(alert.text()).toContain(
      "This description changed after you started editing.",
    );
    expect(w.vm.isEditingDescription).toBe(true);
    expect(w.find("textarea").element.value).toBe("my harbour");
    expect(useNoticeStore().notices).toHaveLength(0);
    expect(w.emitted("update-description")).toBeFalsy();
    w.unmount();
  });

  it("Save, Enter and Ctrl+Enter send nothing until a choice is made", async () => {
    const w = await refusedEdit();
    const save = w.find('button[aria-label="Save description"]');
    await save.trigger("click");
    const area = w.find("textarea");
    await area.trigger("keydown.enter");
    await area.trigger("keydown", { key: "Enter", ctrlKey: true });
    await Promise.resolve();
    await w.vm.$nextTick();

    // Each would send the base the server just refused.
    expect(patchPicture).toHaveBeenCalledTimes(1);
    // Held back, not disabled: the button keeps its focus, and the strip's
    // text says why.
    expect(save.attributes("disabled")).toBeUndefined();
    expect(save.attributes("aria-disabled")).toBe("true");
    const reason = w.find(".description-conflict-text span").attributes("id");
    expect(reason).toBeTruthy();
    expect(save.attributes("aria-describedby")).toBe(reason);
    expect(w.vm.isEditingDescription).toBe(true);
    expect(w.find(".description-conflict").exists()).toBe(true);
    w.unmount();
  });

  it("Save mine anyway sends the text again without the base", async () => {
    const w = await refusedEdit();
    const save = w
      .findAll(".description-conflict button")
      .find((b) => b.text() === "Save mine anyway");
    await save.trigger("click");
    await Promise.resolve();
    await w.vm.$nextTick();

    expect(patchPicture).toHaveBeenLastCalledWith(7, {
      description: "my harbour",
    });
    expect(w.emitted("update-description").at(-1)).toEqual([7, "my harbour"]);
    expect(w.vm.isEditingDescription).toBe(false);
    expect(w.find(".description-conflict").exists()).toBe(false);
    w.unmount();
  });

  it("Save mine anyway sends nothing once the description is not known", async () => {
    const w = await refusedEdit();
    await w.setProps({ image: { id: 7 }, readFailed: true });
    expect(w.find(".description-conflict").exists()).toBe(false);
    // A click that was already on its way when the strip closed.
    await w.vm.saveMineAnyway();

    expect(patchPicture).toHaveBeenCalledTimes(1);
    expect(w.emitted("update-description")).toBeFalsy();
    w.unmount();
  });

  it("Keep the current one drops the edit and asks for the stored text", async () => {
    const w = await refusedEdit();
    const keep = w
      .findAll(".description-conflict button")
      .find((b) => b.text() === "Keep the current one");
    await keep.trigger("click");
    await w.setProps({
      image: { id: 7, description: "a harbour at dusk, by the captioner" },
    });
    await w.vm.$nextTick();

    expect(patchPicture).toHaveBeenCalledTimes(1);
    expect(w.emitted("reread-description")).toEqual([[7]]);
    expect(w.vm.isEditingDescription).toBe(false);
    expect(w.find(".description-conflict").exists()).toBe(false);
    expect(w.find("textarea").element.value).toBe(
      "a harbour at dusk, by the captioner",
    );
    w.unmount();
  });

  it("Keep the current one does not put back the text the refusal named", async () => {
    const w = await refusedEdit();
    // Another tab saves again while the choices are open, and the live
    // update brings its text in.
    await w.setProps({
      image: { id: 7, description: "a harbour at night, from the other tab" },
    });
    const keep = w
      .findAll(".description-conflict button")
      .find((b) => b.text() === "Keep the current one");
    await keep.trigger("click");
    await w.vm.$nextTick();

    expect(w.emitted("update-description")).toBeFalsy();
    expect(w.find("textarea").element.value).toBe(
      "a harbour at night, from the other tab",
    );
    w.unmount();
  });

  it("Save mine anyway with an empty draft clears the newer text", async () => {
    patchPicture.mockRejectedValueOnce(CHANGED);
    const w = mountPanel({ image: { id: 7, description: null } });
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.trigger("keydown.enter");
    await Promise.resolve();
    await w.vm.$nextTick();
    expect(patchPicture).toHaveBeenLastCalledWith(7, {
      description: null,
      base_description: null,
    });

    const save = w
      .findAll(".description-conflict button")
      .find((b) => b.text() === "Save mine anyway");
    await save.trigger("click");
    await Promise.resolve();

    expect(patchPicture).toHaveBeenLastCalledWith(7, { description: "" });
    w.unmount();
  });

  it("a refusal that comes after the person moved on offers no choices", async () => {
    let refuse;
    patchPicture.mockImplementationOnce(
      () => new Promise((_resolve, reject) => (refuse = reject)),
    );
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("my harbour");
    await area.trigger("keydown.enter");
    await w.setProps({ image: { id: 8, description: "a lighthouse" } });
    w.find("textarea").element.focus();
    await w.vm.$nextTick();

    refuse(CHANGED);
    await Promise.resolve();
    await w.vm.$nextTick();

    expect(w.find(".description-conflict").exists()).toBe(false);
    expect(w.vm.isEditingDescription).toBe(true);
    expect(w.find("textarea").element.value).toBe("a lighthouse");
    expect(w.emitted("update-description")).toBeFalsy();
    expect(useNoticeStore().notices.at(-1).text).toBe(
      "Couldn't save the description. This description changed after you started editing.",
    );
    w.unmount();
  });

  it("a save that lands after the person moved on keeps the next edit", async () => {
    let saved;
    patchPicture.mockImplementationOnce(
      () => new Promise((resolve) => (saved = resolve)),
    );
    const w = mountPanel();
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("my harbour");
    await area.trigger("keydown.enter");
    await w.setProps({ image: { id: 8, description: "a lighthouse" } });
    w.find("textarea").element.focus();
    await w.vm.$nextTick();

    saved({});
    await Promise.resolve();
    await w.vm.$nextTick();

    expect(w.emitted("update-description").at(-1)).toEqual([7, "my harbour"]);
    expect(w.vm.isEditingDescription).toBe(true);
    w.unmount();
  });

  it("a reset that lands after the person moved on keeps the next edit", async () => {
    let reset;
    patchPicture.mockImplementationOnce(
      () => new Promise((resolve) => (reset = resolve)),
    );
    const w = mountPanel();
    await w
      .find('button[aria-label^="Regenerate description"]')
      .trigger("click");
    await w.setProps({ image: { id: 8, description: "a lighthouse" } });
    w.find("textarea").element.focus();
    await w.vm.$nextTick();

    reset({});
    await Promise.resolve();
    await w.vm.$nextTick();

    expect(patchPicture).toHaveBeenCalledWith(7, { description: null });
    expect(w.emitted("update-description").at(-1)).toEqual([7, null]);
    expect(w.vm.isEditingDescription).toBe(true);
    w.unmount();
  });
});

describe("LightboxDescriptionPanel - clearing a description", () => {
  async function saveEmpty(image) {
    const w = mountPanel({ image });
    const area = w.find("textarea");
    area.element.focus();
    await w.vm.$nextTick();
    await area.setValue("  ");
    await area.trigger("keydown.enter");
    await Promise.resolve();
    await w.vm.$nextTick();
    return w;
  }

  it("a clear is saved as an empty description, not as none", async () => {
    const w = await saveEmpty(IMAGE);

    expect(patchPicture).toHaveBeenCalledWith(7, {
      description: "",
      base_description: "a quiet harbour",
    });
    expect(w.emitted("update-description").at(-1)).toEqual([7, ""]);
    w.unmount();
  });

  it("an empty save over no description keeps none", async () => {
    const w = await saveEmpty({ id: 7, description: null });

    expect(patchPicture).toHaveBeenCalledWith(7, {
      description: null,
      base_description: null,
    });
    w.unmount();
  });
});

describe("LightboxDescriptionPanel - Description and Text tabs (#1197)", () => {
  const word = (text, matched = false) => ({
    text,
    box: [0.1, 0.1, 0.1, 0.05],
    matched,
  });
  const LINES = [[word("BAKERY"), word("No.4")], [word("C0FFEE", true)]];

  it("no text: today's Description header, no tablist", () => {
    const w = mountPanel({ textState: "none" });
    expect(w.find('[role="tablist"]').exists()).toBe(false);
    expect(w.find(".section-head").text()).toContain("Description");
  });

  it("read with no words: still no tablist", () => {
    const w = mountPanel({ textState: "read", textLines: [[]] });
    expect(w.find('[role="tablist"]').exists()).toBe(false);
  });

  it("pending: a Text tab that cannot be opened", () => {
    const w = mountPanel({ textState: "pending" });
    const tabs = w.findAll('[role="tab"]');
    expect(tabs).toHaveLength(2);
    expect(tabs[1].attributes("disabled")).toBeDefined();
    expect(tabs[0].attributes("aria-selected")).toBe("true");
  });

  it("text found: both tabs, and picking Text asks the parent", async () => {
    const w = mountPanel({ textState: "read", textLines: LINES });
    const tabs = w.findAll('[role="tab"]');
    expect(tabs[1].attributes("disabled")).toBeUndefined();
    await tabs[1].trigger("click");
    expect(w.emitted("pick-tab")).toEqual([["text"]]);
  });

  it("the Text panel lists one button per word, marks matches, and reports shift", async () => {
    const w = mountPanel({
      textState: "read",
      textLines: LINES,
      activeTab: "text",
      selectedWords: [0],
    });
    expect(w.find("textarea").exists()).toBe(false);
    const words = w.findAll(".picture-text-word");
    expect(words.map((b) => b.text())).toEqual(["BAKERY", "No.4", "C0FFEE"]);
    expect(words[2].classes()).toContain("picture-text-word--match");
    expect(words[0].attributes("aria-pressed")).toBe("true");
    expect(w.find(".picture-text-selection").text()).toContain("BAKERY");
    // The header count is the whole text, lines joined by a newline.
    expect(w.find(".section-head__count").text()).toBe("18");

    await words[1].trigger("click", { shiftKey: true });
    expect(w.emitted("select-word")).toEqual([[1, true]]);
  });

  it("with nothing selected the strip is the hint", () => {
    const w = mountPanel({
      textState: "read",
      textLines: LINES,
      activeTab: "text",
    });
    expect(w.find(".picture-text-selection").text()).toContain(
      "Click a word to find it in the picture",
    );
  });

  it("with a selected word whose text is empty, the strip still offers Copy and Clear", () => {
    const w = mountPanel({
      textState: "read",
      textLines: [[word("")], [word("EXIT")]],
      activeTab: "text",
      selectedWords: [0],
    });
    expect(
      w.findAll(".picture-text-mini").map((b) => b.text()),
    ).toEqual(["Copy", "Clear"]);
  });
});

/** Dispatch a real, bubbling keydown and report whether window heard it. */
function keydownReachesWindow(el, key) {
  const heard = vi.fn();
  window.addEventListener("keydown", heard);
  const event = new KeyboardEvent("keydown", {
    key,
    bubbles: true,
    cancelable: true,
  });
  el.dispatchEvent(event);
  window.removeEventListener("keydown", heard);
  return { event, reached: heard.mock.calls.length > 0 };
}

describe("LightboxDescriptionPanel - keyboard in the text (#1197)", () => {
  const word = (text) => ({ text, box: [0.1, 0.1, 0.1, 0.05] });
  // Line 0: A B C, line 1: D E.
  const LINES = [
    [word("A"), word("B"), word("C")],
    [word("D"), word("E")],
  ];
  const mountText = (props = {}) =>
    mountPanel({
      textState: "read",
      textLines: LINES,
      activeTab: "text",
      ...props,
    });
  const wordButtons = (w) => w.findAll(".picture-text-word");

  it("the word list is one tab stop", () => {
    const w = mountText();
    expect(wordButtons(w).map((b) => b.attributes("tabindex"))).toEqual([
      "0",
      "-1",
      "-1",
      "-1",
      "-1",
    ]);
  });

  it("Left/Right move by word, Up/Down by line, and never reach the overlay", async () => {
    const w = mountText();
    const buttons = wordButtons(w);
    buttons[0].element.focus();

    const { event, reached } = keydownReachesWindow(
      buttons[0].element,
      "ArrowRight",
    );
    await w.vm.$nextTick();
    expect(reached).toBe(false);
    expect(event.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(buttons[1].element);
    expect(buttons[1].attributes("tabindex")).toBe("0");
    expect(buttons[0].attributes("tabindex")).toBe("-1");

    keydownReachesWindow(buttons[1].element, "ArrowDown");
    await w.vm.$nextTick();
    expect(document.activeElement).toBe(buttons[4].element);

    keydownReachesWindow(buttons[4].element, "ArrowUp");
    await w.vm.$nextTick();
    expect(document.activeElement).toBe(buttons[1].element);

    keydownReachesWindow(buttons[1].element, "ArrowLeft");
    await w.vm.$nextTick();
    expect(document.activeElement).toBe(buttons[0].element);

    // At the edge the key is still kept from the lightbox.
    const edge = keydownReachesWindow(buttons[0].element, "ArrowLeft");
    expect(edge.reached).toBe(false);
    expect(document.activeElement).toBe(buttons[0].element);
  });

  it("other keys are left alone", () => {
    const w = mountText();
    const { reached } = keydownReachesWindow(wordButtons(w)[0].element, "a");
    expect(reached).toBe(true);
  });

  it("arrow keys on a tab switch tabs and never reach the overlay", async () => {
    const w = mountPanel({ textState: "read", textLines: LINES });
    const tabs = w.findAll('[role="tab"]');
    const { event, reached } = keydownReachesWindow(
      tabs[0].element,
      "ArrowRight",
    );
    expect(reached).toBe(false);
    expect(event.defaultPrevented).toBe(true);
    expect(w.emitted("pick-tab")).toEqual([["text"]]);
  });
});

describe("LightboxDescriptionPanel - reading the text again (#1197)", () => {
  const LINES = [[{ text: "EXIT", box: [0.1, 0.1, 0.1, 0.05] }]];
  const readAgainButton = (w) =>
    w.find('[aria-label="Read the text again"]');

  it("keeps the pressed button mounted and focusable while busy", async () => {
    const w = mountPanel({
      textState: "read",
      textLines: LINES,
      activeTab: "text",
    });
    const button = readAgainButton(w);
    button.element.focus();
    await button.trigger("click");
    expect(w.emitted("read-text-again")).toHaveLength(1);

    await w.setProps({ textReadBusy: true });
    const busy = readAgainButton(w);
    expect(busy.element).toBe(button.element);
    expect(busy.attributes("disabled")).toBeUndefined();
    expect(busy.attributes("aria-disabled")).toBe("true");
    expect(document.activeElement).toBe(button.element);
    // A second press while busy asks for nothing.
    await busy.trigger("click");
    expect(w.emitted("read-text-again")).toHaveLength(1);
  });

  it("stays on the Text panel, showing that it is reading instead of the old words", () => {
    const w = mountPanel({
      textState: "read",
      textLines: LINES,
      activeTab: "text",
      textReadBusy: true,
    });
    expect(w.find("textarea").exists()).toBe(false);
    expect(w.find(".picture-text").attributes("aria-busy")).toBe("true");
    expect(w.find(".picture-text-reading").exists()).toBe(true);
    expect(w.findAll(".picture-text-word")).toHaveLength(0);
  });
});

describe("LightboxDescriptionPanel - regenerate with a specific model", () => {
  // This request records no operation, so Undo cannot bring the text back.
  const OPEN_MENU = {
    global: {
      stubs: {
        "v-menu": {
          template: '<span><slot name="activator" :props="{}" /><slot /></span>',
        },
      },
    },
  };
  let w;

  async function pickModel(image) {
    listTaggers.mockResolvedValue({
      plugins: [{ name: "florence", supports_descriptions: true }],
    });
    w = mountPanel({ image }, OPEN_MENU);
    await w
      .find('button[aria-label="Regenerate description with a specific model..."]')
      .trigger("click");
    await flush();
    await w.find('[role="menuitem"]').trigger("click");
    await flush();
  }
  const flush = () => new Promise((r) => setTimeout(r, 0));

  beforeEach(() => {
    window.localStorage.clear();
    registerConfirmHost();
    resetPictureDescription.mockResolvedValue({});
  });
  afterEach(() => {
    w.unmount();
    unregisterConfirmHost();
  });

  it("asks before it replaces a description, and cancel keeps it", async () => {
    await pickModel(IMAGE);
    expect(activeConfirm.value?.options.title).toBe("Generate a new description?");
    expect(resetPictureDescription).not.toHaveBeenCalled();

    resolveConfirm(false);
    await flush();
    expect(resetPictureDescription).not.toHaveBeenCalled();
    expect(w.emitted("update-description")).toBeUndefined();
  });

  it("replaces the description of the picture it asked about", async () => {
    await pickModel(IMAGE);
    await w.setProps({ image: { id: 8, description: "a loud harbour" } });
    expect(resetPictureDescription).not.toHaveBeenCalled();

    resolveConfirm(true);
    await flush();
    expect(resetPictureDescription.mock.calls).toEqual([
      [7, { model: "florence" }],
    ]);
    expect(w.emitted("update-description")).toEqual([[7, null]]);
  });

  it.each([null, "", "__description::joycaption"])(
    "starts at once when there is no description to lose (%j)",
    async (description) => {
      await pickModel({ id: 7, description });
      expect(activeConfirm.value).toBeNull();
      expect(resetPictureDescription.mock.calls).toEqual([
        [7, { model: "florence" }],
      ]);
    },
  );

  it("the plain button does not ask: Undo brings that description back", async () => {
    w = mountPanel({}, OPEN_MENU);
    await w.find('button[aria-label^="Regenerate description - "]').trigger("click");
    await flush();
    expect(activeConfirm.value).toBeNull();
    expect(patchPicture).toHaveBeenCalledWith(7, { description: null });
  });
});

describe("LightboxDescriptionPanel - header controls match Tags", () => {
  // v-menu is not registered here; render its activator so the caret mounts.
  const mountHeader = (props) =>
    mount(LightboxDescriptionPanel, {
      props: { image: IMAGE, backendUrl: "http://b.test", textState: "none", ...props },
      global: {
        stubs: {
          "v-menu": { template: '<span><slot name="activator" :props="{}" /></span>' },
        },
      },
    });
  const labels = (w) =>
    w.findAll(".section-head .section-meta-btn").map((b) => b.attributes("aria-label"));

  it("copy comes first, then the wand and its model caret", () => {
    const w = mountHeader();
    expect(labels(w)).toEqual([
      "Copy description",
      expect.stringMatching(/^Regenerate description - /),
      "Regenerate description with a specific model...",
    ]);
    expect(w.find(".section-split").text()).toContain("mdi-auto-fix");
  });

  it("a locked picture keeps copy and drops the wand and caret", () => {
    const w = mountHeader({ locked: true });
    expect(labels(w)).toEqual(["Copy description"]);
  });
});

describe("LightboxDescriptionPanel - the head's title in the description", () => {
  const image = { id: 9, description: "The old man reads. A dog sleeps." };

  it("marks the title's words, ignoring case, only while one is given", async () => {
    const w = mountPanel({ image, highlight: "Old man reads" });
    expect(w.find(".description-mark mark").text()).toBe("old man reads");
    expect(w.find(".description-mark").text()).toBe(image.description);
    await w.setProps({ highlight: "" });
    expect(w.find(".description-mark").exists()).toBe(false);
  });

  it("drops the mark while the caret is in the field", async () => {
    const w = mountPanel({ image, highlight: "Old man reads" });
    await w.find("textarea").trigger("focus");
    expect(w.find(".description-mark").exists()).toBe(false);
  });

  it("a click on the title selects its words in the field and starts the edit", async () => {
    const w = mountPanel({ image });
    w.vm.selectText("Old man reads");
    await w.vm.$nextTick();
    await w.vm.$nextTick();
    const area = w.find("textarea").element;
    expect(document.activeElement).toBe(area);
    expect([area.selectionStart, area.selectionEnd]).toEqual([4, 17]);
    expect(w.vm.isEditingDescription).toBe(true);
    w.unmount();
  });

  it("a locked field still takes the selection, without an edit", async () => {
    const w = mountPanel({ image, locked: true });
    w.vm.selectText("Old man reads");
    await w.vm.$nextTick();
    const area = w.find("textarea").element;
    expect(document.activeElement).toBe(area);
    expect([area.selectionStart, area.selectionEnd]).toEqual([4, 17]);
    expect(w.vm.isEditingDescription).toBe(false);
    w.unmount();
  });

  it("leaves the Text tab for the description and selects there", async () => {
    // The parent switches tabs as the lightbox does: in the emit's handler.
    const w = mountPanel({
      image,
      textState: "read",
      textLines: [[{ text: "EXIT", box: [0.1, 0.1, 0.1, 0.05] }]],
      activeTab: "text",
      "onPick-tab": (tab) => w.setProps({ activeTab: tab }),
    });
    w.vm.selectText("Old man reads");
    expect(w.emitted("pick-tab")).toEqual([["description"]]);
    await w.vm.$nextTick();
    await w.vm.$nextTick();
    const area = w.find("textarea").element;
    expect(document.activeElement).toBe(area);
    expect([area.selectionStart, area.selectionEnd]).toEqual([4, 17]);
    w.unmount();
  });
});

// Opening another section can fold this one while a save is out.
describe("LightboxDescriptionPanel - folded while it saves", () => {
  it("keeps the text of a refused save and opens again to say so", async () => {
    resetFoldSections();
    let refuse;
    patchPicture.mockReturnValue(new Promise((_, reject) => (refuse = reject)));
    const w = mount(
      { components: { FoldList, LightboxDescriptionPanel }, data: () => ({ image: IMAGE }),
        template: '<FoldList><LightboxDescriptionPanel :image="image" backend-url="http://b.test" /></FoldList>' },
      { attachTo: document.body },
    );
    const area = w.find("textarea");
    await area.trigger("focus");
    await area.setValue("a louder harbour");
    await area.trigger("keydown.enter");
    const folded = () => w.find(".fold-section__clip").attributes("inert") !== undefined;
    foldSection("description");
    await w.vm.$nextTick();
    expect(folded()).toBe(true);

    refuse({
      response: {
        status: 409,
        data: { detail: { code: "description_changed", message: "Changed.", description: "new" } },
      },
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(area.element.value).toBe("a louder harbour");
    expect(w.find(".description-conflict").exists()).toBe(true);
    expect(folded()).toBe(false);
    w.unmount();
    resetFoldSections();
  });
});
