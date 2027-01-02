// AppDialog - where keyboard focus goes when a dialog opens and closes.
//
// AppDialog.test.js mocks `vuetify/components` for the whole file, which is
// fine for the key contract but useless here: the question is how AppDialog
// works with Vuetify's real VDialog, which moves focus into its content box
// once the dialog has entered and traps it there while the dialog is the top
// layer. `vi.mock` is file-scoped, so this needs its own file.
//
// Found on the Windows desktop app: plain Enter did nothing in a dialog that
// had just opened, closing any dialog left focus on <body>, and Shift+Tab from
// the first control of Settings left the dialog for the page behind.

import { afterEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { createVuetify } from "vuetify";
import * as components from "vuetify/components";
import * as directives from "vuetify/directives";

import AppDialog from "./AppDialog.vue";
import AppInput from "./AppInput.vue";

const vuetify = createVuetify({ components, directives });

const mounted = [];
afterEach(() => {
  while (mounted.length) mounted.pop().unmount();
  document.body.innerHTML = "";
});

/** Wait for a condition the dialog reaches asynchronously (Vuetify enters a
 * dialog over animation frames). Fails with `what` rather than timing out. */
async function until(condition, what) {
  for (let i = 0; i < 100; i += 1) {
    if (condition()) return;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  throw new Error(`timed out waiting for ${what}`);
}

/** A page with an opener button, a dialog it opens, and a second dialog that
 * opens from a button inside the first (New project over Import). */
function mountPage() {
  const wrapper = mount(
    {
      components: { AppDialog },
      data: () => ({ outer: false, inner: false, shown: true, accepted: 0 }),
      template: `
        <div>
          <button class="opener" type="button" @click="outer = true">Open</button>
          <AppDialog
            v-if="shown"
            :open="outer"
            title="Outer"
            @close="outer = false"
            @accept="accepted += 1"
          >
            <input class="outer-field" type="text" />
            <button class="inner-opener" type="button" @click="inner = true">
              New
            </button>
            <AppDialog :open="inner" title="Inner" @close="inner = false">
              <input class="inner-field" type="text" />
            </AppDialog>
          </AppDialog>
        </div>`,
    },
    {
      attachTo: document.body,
      // Test-utils stubs <Transition> by default, and Vuetify only moves focus
      // into a dialog from the transition's after-enter.
      global: { plugins: [vuetify], stubs: { transition: false } },
    },
  );
  mounted.push(wrapper);
  return wrapper;
}

const overlayOf = (title) =>
  [...document.querySelectorAll(".v-overlay--active")].find(
    (el) => el.querySelector("h2")?.textContent === title,
  );

const focusIsIn = (title) =>
  !!overlayOf(title)?.contains(document.activeElement);

function press(key) {
  document.activeElement.dispatchEvent(
    new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }),
  );
}

/** Open the outer dialog from the page's opener and let it take focus. */
async function openOuter() {
  const opener = document.querySelector(".opener");
  opener.focus();
  opener.click();
  await until(() => focusIsIn("Outer"), "the outer dialog to take focus");
  return opener;
}

describe("AppDialog focus", () => {
  it("accepts plain Enter as soon as it has taken focus, before any click", async () => {
    const wrapper = mountPage();
    await openOuter();

    press("Enter");

    expect(wrapper.vm.accepted).toBe(1);
  });

  it("gives focus back to the button that opened it", async () => {
    const wrapper = mountPage();
    const opener = await openOuter();

    wrapper.vm.outer = false;
    await nextTick();
    await nextTick();

    expect(document.activeElement).toBe(opener);
  });

  it("gives focus back when it goes away while open", async () => {
    const wrapper = mountPage();
    const opener = await openOuter();

    wrapper.vm.shown = false;
    await nextTick();
    await nextTick();

    expect(document.activeElement).toBe(opener);
  });

  it("closes one layer per Escape, each giving focus back to its own opener", async () => {
    const wrapper = mountPage();
    const opener = await openOuter();
    const innerOpener = document.querySelector(".inner-opener");
    innerOpener.focus();
    innerOpener.click();
    await until(() => focusIsIn("Inner"), "the inner dialog to take focus");

    press("Escape");
    await nextTick();
    await nextTick();

    expect(wrapper.vm.inner).toBe(false);
    expect(wrapper.vm.outer).toBe(true);
    expect(document.activeElement).toBe(innerOpener);

    press("Escape");
    await nextTick();
    await nextTick();

    expect(wrapper.vm.outer).toBe(false);
    expect(document.activeElement).toBe(opener);
  });

  // Save as recipe over the Run dialog: the name field takes focus as its
  // dialog mounts, and the two focus traps passed it back and forth until the
  // stack ran out. Typing then went to a button.
  it("leaves focus in the field of a dialog that opens over another", async () => {
    const errors = [];
    const onError = (event) => {
      event.preventDefault();
      errors.push(event.message);
    };
    window.addEventListener("error", onError);
    const wrapper = mount(
      {
        components: { AppDialog, AppInput },
        data: () => ({ outer: false, inner: false }),
        template: `
          <div>
            <AppDialog :open="outer" title="Outer">
              <button class="inner-opener" type="button">Save as</button>
            </AppDialog>
            <AppDialog v-if="inner" open title="Inner">
              <AppInput aria-label="Name" autofocus />
            </AppDialog>
          </div>`,
      },
      {
        attachTo: document.body,
        global: { plugins: [vuetify], stubs: { transition: false } },
      },
    );
    mounted.push(wrapper);
    await wrapper.setData({ outer: true });
    await until(() => focusIsIn("Outer"), "the outer dialog to take focus");
    document.querySelector(".inner-opener").focus();

    await wrapper.setData({ inner: true });
    const field = document.querySelector('[aria-label="Name"]');
    expect(document.activeElement).toBe(field);

    // The trap is back once the stack has settled.
    await new Promise((resolve) => setTimeout(resolve, 10));
    document.querySelector(".inner-opener").focus();
    expect(focusIsIn("Inner")).toBe(true);
    window.removeEventListener("error", onError);
    expect(errors).toEqual([]);
  });

  // New project from the sidebar band's folded caret, and every other dialog a
  // Vuetify menu item opens: the item is gone with its menu by the time the
  // dialog closes, and the menu never put focus back on its trigger.
  it("gives focus back to the menu's trigger when a menu item opened it", async () => {
    const wrapper = mount(
      {
        components: { AppDialog },
        data: () => ({ menu: false, dialog: false }),
        template: `
          <div>
            <v-menu v-model="menu">
              <template #activator="{ props }">
                <button class="menu-trigger" type="button" v-bind="props">More</button>
              </template>
              <div role="menu">
                <button
                  class="menu-item"
                  type="button"
                  role="menuitem"
                  @click="menu = false; dialog = true"
                >New project</button>
              </div>
            </v-menu>
            <AppDialog :open="dialog" title="Menu" @close="dialog = false" />
          </div>`,
      },
      {
        attachTo: document.body,
        global: { plugins: [vuetify], stubs: { transition: false } },
      },
    );
    mounted.push(wrapper);
    const trigger = document.querySelector(".menu-trigger");
    trigger.focus();
    trigger.click();
    await until(() => document.querySelector(".menu-item"), "the menu to open");
    const item = document.querySelector(".menu-item");
    item.focus();
    item.click();
    await until(() => focusIsIn("Menu"), "the dialog to take focus");
    await until(() => !item.isConnected, "the menu item to go with its menu");

    wrapper.vm.dialog = false;
    await nextTick();
    await nextTick();

    expect(document.activeElement).toBe(trigger);
  });

  // Controls: the key contract inside a real dialog, unchanged by the above.
  it("still closes on Escape and accepts Enter from a field", async () => {
    const wrapper = mountPage();
    await openOuter();
    document.querySelector(".outer-field").focus();

    press("Enter");
    expect(wrapper.vm.accepted).toBe(1);

    press("Escape");
    await nextTick();
    expect(wrapper.vm.outer).toBe(false);
  });
});

// Tab and Shift+Tab never leave an open dialog. Vuetify's retain-focus wraps a
// focus that has already left to the first or last focusable element without
// asking whether that element is drawn, so a pane hidden with v-show (the
// Settings dialog's inactive panes) held the "last" one and Shift+Tab from the
// first control escaped to the page behind.
//
// jsdom moves no focus on a key press. `pressTab` stands in for the browser:
// when nothing took the key, focus goes where the browser would send it from
// either end of the dialog, the button behind the overlay.
describe("AppDialog keeps Tab inside", () => {
  // A control behind the dialog (the "?" shortcuts button), and a two-pane body
  // whose second pane is hidden with v-show and ends in a button, as the
  // Settings dialog's Account pane ends in "New token".
  async function mountSettingsLike() {
    const wrapper = mount(
      {
        components: { AppDialog },
        template: `
          <div>
            <button type="button" class="behind">?</button>
            <AppDialog :open="true" title="Settings" :pad-body="false">
              <template #subtitle>
                <button type="button" class="first">v2.1.0</button>
              </template>
              <div class="pane">
                <input class="field" type="text" />
                <button type="button" class="last-drawn">Add folder</button>
              </div>
              <div v-show="false" class="pane">
                <button type="button" class="hidden-last">New token</button>
              </div>
            </AppDialog>
          </div>`,
      },
      {
        attachTo: document.body,
        global: { plugins: [vuetify], stubs: { Tooltip: true } },
      },
    );
    mounted.push(wrapper);
    await flushPromises();
    await nextTick();
    return wrapper;
  }

  const el = (selector) => document.querySelector(selector);

  function pressTab({ shift = false } = {}) {
    const e = new KeyboardEvent("keydown", {
      key: "Tab",
      shiftKey: shift,
      bubbles: true,
      cancelable: true,
    });
    document.activeElement.dispatchEvent(e);
    if (!e.defaultPrevented) el(".behind").focus();
  }

  // The focused element's class, so a failure names where focus went.
  const focused = () => document.activeElement?.className;

  it("Shift+Tab from the first control goes to the last drawn one, not a hidden pane's", async () => {
    await mountSettingsLike();
    el(".first").focus();
    pressTab({ shift: true });
    expect(focused()).toBe("last-drawn");
  });

  it("Tab from the last drawn control goes back to the first", async () => {
    await mountSettingsLike();
    el(".last-drawn").focus();
    pressTab();
    expect(focused()).toBe("first");
  });

  it("Shift+Tab from the dialog box itself, where focus sits on open, goes to the last drawn control", async () => {
    await mountSettingsLike();
    el(".v-overlay__content").focus();
    pressTab({ shift: true });
    expect(focused()).toBe("last-drawn");
  });

  // The training sample dialog: a header close button, then a clip that plays
  // with its own controls.
  async function mountClip() {
    const wrapper = mount(
      {
        components: { AppDialog },
        template: `
          <div>
            <button type="button" class="behind">?</button>
            <AppDialog :open="true" title="Sample">
              <video class="clip" controls muted loop></video>
            </AppDialog>
          </div>`,
      },
      {
        attachTo: document.body,
        global: { plugins: [vuetify], stubs: { Tooltip: true } },
      },
    );
    mounted.push(wrapper);
    await flushPromises();
    await nextTick();
    return wrapper;
  }

  const closeButton = () => el(".app-dialog__actions button");

  it("Tab from the close button goes on to a clip's controls, not back to itself", async () => {
    await mountClip();
    closeButton().focus();
    const e = new KeyboardEvent("keydown", {
      key: "Tab",
      bubbles: true,
      cancelable: true,
    });
    closeButton().dispatchEvent(e);
    expect(e.defaultPrevented).toBe(false);
  });

  // jsdom cannot focus a <video> without tabindex, Chromium can when it has
  // controls, so this checks the key is taken and focus is sent to the clip.
  it("Shift+Tab from the close button goes to the clip", async () => {
    await mountClip();
    const clipFocus = vi.spyOn(el(".clip"), "focus");
    try {
      closeButton().focus();
      const e = new KeyboardEvent("keydown", {
        key: "Tab",
        shiftKey: true,
        bubbles: true,
        cancelable: true,
      });
      closeButton().dispatchEvent(e);
      expect(e.defaultPrevented).toBe(true);
      expect(clipFocus).toHaveBeenCalled();
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("leaves Tab and Shift+Tab inside a clip's own controls to the browser", async () => {
    await mountClip();
    const clip = el(".clip");
    // Focus on one of a player's controls reports as the player itself.
    vi.spyOn(document, "activeElement", "get").mockReturnValue(clip);
    try {
      for (const shiftKey of [false, true]) {
        const e = new KeyboardEvent("keydown", {
          key: "Tab",
          shiftKey,
          bubbles: true,
          cancelable: true,
        });
        clip.dispatchEvent(e);
        expect(e.defaultPrevented).toBe(false);
      }
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("leaves Tab between two inner controls to the browser", async () => {
    await mountSettingsLike();
    el(".field").focus();
    const e = new KeyboardEvent("keydown", {
      key: "Tab",
      bubbles: true,
      cancelable: true,
    });
    el(".field").dispatchEvent(e);
    expect(e.defaultPrevented).toBe(false);
  });
});
