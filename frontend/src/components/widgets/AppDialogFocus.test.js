// AppDialog - where keyboard focus goes when a dialog opens and closes.
//
// AppDialog.test.js mocks `vuetify/components` for the whole file, which is
// fine for the key contract but useless here: the question is how AppDialog
// works with Vuetify's real VDialog, which moves focus into its content box
// once the dialog has entered and traps it there while the dialog is the top
// layer. `vi.mock` is file-scoped, so this needs its own file.
//
// Found on the Windows desktop app: plain Enter did nothing in a dialog that
// had just opened, and closing any dialog left focus on <body>.

import { afterEach, describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { createVuetify } from "vuetify";
import * as components from "vuetify/components";
import * as directives from "vuetify/directives";

import AppDialog from "./AppDialog.vue";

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
