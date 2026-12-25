import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { defineComponent, nextTick, ref } from "vue";
import { mount } from "@vue/test-utils";
import { createVuetify } from "vuetify";
import * as vuetifyComponents from "vuetify/components";
import * as vuetifyDirectives from "vuetify/directives";
import { VMENU_DEFAULTS, onMenuKeydown } from "./menuKeyboard.js";

function buildMenu(html) {
  document.body.innerHTML = `<div class="ctx-menu">${html}</div>`;
  const menu = document.querySelector(".ctx-menu");
  menu.addEventListener("keydown", onMenuKeydown);
  return menu;
}

function press(menu, key) {
  const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true });
  menu.dispatchEvent(event);
  return event;
}

const ROWS = `
  <button class="ctx-item" id="a">A</button>
  <div class="ctx-sep"></div>
  <button class="ctx-item" id="b">B</button>
  <button class="ctx-item" id="c">C</button>
`;

describe("onMenuKeydown", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("takes focus into the menu and wraps in both directions", () => {
    const menu = buildMenu(ROWS);
    press(menu, "ArrowDown");
    expect(document.activeElement.id).toBe("a");
    press(menu, "ArrowDown");
    press(menu, "ArrowDown");
    expect(document.activeElement.id).toBe("c");
    press(menu, "ArrowDown");
    expect(document.activeElement.id).toBe("a");
    press(menu, "ArrowUp");
    expect(document.activeElement.id).toBe("c");
  });

  it("jumps to the ends on Home and End", () => {
    const menu = buildMenu(ROWS);
    press(menu, "End");
    expect(document.activeElement.id).toBe("c");
    press(menu, "Home");
    expect(document.activeElement.id).toBe("a");
  });

  it("skips disabled rows by either spelling", () => {
    const menu = buildMenu(`
      <button class="ctx-item" id="a">A</button>
      <button class="ctx-item" id="b" disabled>B</button>
      <button class="ctx-item ctx-item--disabled" id="c">C</button>
      <button class="ctx-item" id="d">D</button>
    `);
    press(menu, "ArrowDown");
    press(menu, "ArrowDown");
    expect(document.activeElement.id).toBe("d");
  });

  it("leaves a submenu's rows to the submenu", () => {
    const menu = buildMenu(`
      <button class="ctx-item" id="a">A</button>
      <div class="ctx-submenu">
        <button class="ctx-item" id="sub">Sub</button>
      </div>
      <button class="ctx-item" id="b">B</button>
    `);
    press(menu, "ArrowDown");
    expect(document.activeElement.id).toBe("a");
    // Steps over the submenu's row, not into it.
    press(menu, "ArrowDown");
    expect(document.activeElement.id).toBe("b");
  });

  it("claims the navigation keys and nothing else", () => {
    const menu = buildMenu(ROWS);
    expect(press(menu, "ArrowDown").defaultPrevented).toBe(true);
    expect(press(menu, "Escape").defaultPrevented).toBe(false);
    expect(press(menu, "Enter").defaultPrevented).toBe(false);
  });

  // A find field in the menu (the Studio scene's picker) sends its arrows
  // here. Firefox flags a composition's keys `isComposing`; others send
  // keyCode 229. Either way the key is the input method's.
  it("leaves a find field's composition keys to the input method", () => {
    buildMenu(`<input id="find" />${ROWS}`);
    const find = document.getElementById("find");
    find.focus();
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      for (const key of ["ArrowDown", "ArrowUp", "Home", "End"]) {
        const event = new KeyboardEvent("keydown", {
          key,
          bubbles: true,
          cancelable: true,
          ...init,
        });
        find.dispatchEvent(event);
        expect(event.defaultPrevented).toBe(false);
        expect(document.activeElement).toBe(find);
      }
    }
    find.dispatchEvent(
      new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }),
    );
    expect(document.activeElement.id).toBe("a");
  });

  // Home and End in a text field move the caret, so the menu leaves them to
  // it; the arrows still leave the field for the rows.
  it("leaves Home and End to a find field's caret", () => {
    buildMenu(`<input id="find" />${ROWS}`);
    const find = document.getElementById("find");
    find.focus();
    for (const key of ["Home", "End"]) {
      const event = new KeyboardEvent("keydown", {
        key,
        bubbles: true,
        cancelable: true,
      });
      find.dispatchEvent(event);
      expect(event.defaultPrevented).toBe(false);
      expect(document.activeElement).toBe(find);
    }
    find.dispatchEvent(
      new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }),
    );
    expect(document.activeElement.id).toBe("a");
  });

  it("does nothing when the menu holds no enabled row", () => {
    const menu = buildMenu(`<button class="ctx-item" id="a" disabled>A</button>`);
    expect(press(menu, "ArrowDown").defaultPrevented).toBe(false);
    expect(document.activeElement.id).not.toBe("a");
  });
});

// The real `VMenu`, because the bug is in its keydown: with
// `close-on-content-click` off it cancels Enter on a focused button, so the
// browser never clicks it, and on the last control it closes the menu. jsdom
// does not turn an uncancelled Enter into a click, so "the browser will press
// it" is read as `defaultPrevented` staying false.
describe("Enter in a v-menu", () => {
  let wrapper = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  // The export panel's shape: buttons only, the last one opening a dialog.
  function mountMenu(content) {
    const vuetify = createVuetify({
      defaults: { VMenu: VMENU_DEFAULTS },
      components: vuetifyComponents,
      directives: vuetifyDirectives,
    });
    const open = ref(true);
    const Host = defineComponent({
      setup: () => ({ open }),
      template: `
        <v-menu v-model="open" :close-on-content-click="false">
          <template #activator="{ props }">
            <button v-bind="props" type="button" id="opener">Export</button>
          </template>
          <div class="panel">${content}</div>
        </v-menu>`,
    });
    wrapper = mount(Host, { attachTo: document.body, global: { plugins: [vuetify] } });
    return open;
  }

  async function press(id, key) {
    const el = document.getElementById(id);
    el.focus();
    const event = new KeyboardEvent("keydown", {
      key,
      bubbles: true,
      cancelable: true,
    });
    el.dispatchEvent(event);
    await nextTick();
    return event;
  }

  const BUTTONS = `
    <button type="button" id="export">Export</button>
    <button type="button" id="to-folder">Export to Folder…</button>`;

  it("leaves Enter to a focused button, the last one included", async () => {
    const open = mountMenu(BUTTONS);
    await nextTick();
    for (const id of ["export", "to-folder"]) {
      const event = await press(id, "Enter");
      expect(event.defaultPrevented, id).toBe(false);
      expect(open.value, id).toBe(true);
    }
  });

  // What Vuetify's keys are for stays with it: Enter in a text field moves on
  // (jsdom has no layout, so Vuetify finds no next field and closes the menu),
  // and Tab still leaves the menu from its last control.
  it("keeps Vuetify's Enter in a text field", async () => {
    mountMenu(`<input id="name" />${BUTTONS}`);
    await nextTick();
    expect((await press("name", "Enter")).defaultPrevented).toBe(true);
  });

  it("keeps Vuetify's Tab on a button", async () => {
    const open = mountMenu(BUTTONS);
    await nextTick();
    await press("to-folder", "Tab");
    expect(open.value).toBe(false);
  });

  // A menu with `close-on-content-click` left on closes from its content's
  // click, which Vuetify binds on the content. Its keydown used to close it on
  // Enter as well; the Enter now stops before that keydown, so the browser's
  // click is what closes it. jsdom does not click on Enter, so these tests
  // click the button themselves unless the key was cancelled, as the browser
  // does.
  async function pressAsBrowser(id) {
    const event = await press(id, "Enter");
    if (!event.defaultPrevented) document.getElementById(id).click();
    await nextTick();
  }

  function mountClickToClose(template, refs) {
    const vuetify = createVuetify({
      defaults: { VMenu: VMENU_DEFAULTS },
      components: vuetifyComponents,
      directives: vuetifyDirectives,
    });
    const clicks = ref(0);
    const Host = defineComponent({
      setup: () => ({ ...refs, clicks }),
      template,
    });
    wrapper = mount(Host, { attachTo: document.body, global: { plugins: [vuetify] } });
    return clicks;
  }

  it("still closes a click-to-close menu, through the button's click", async () => {
    const open = ref(true);
    const clicks = mountClickToClose(
      `<v-menu v-model="open">
        <template #activator="{ props }">
          <button v-bind="props" type="button" id="opener">Sort</button>
        </template>
        <div class="panel">
          <button type="button" id="newest" @click="clicks++">Newest</button>
        </div>
      </v-menu>`,
      { open },
    );
    await nextTick();
    const event = await press("newest", "Enter");
    // The key alone closes nothing now: the click has to.
    expect(event.defaultPrevented).toBe(false);
    expect(open.value).toBe(true);
    document.getElementById("newest").click();
    await nextTick();
    expect(clicks.value).toBe(1);
    expect(open.value).toBe(false);
  });

  it("closes a click-to-close submenu and its parent", async () => {
    const outer = ref(true);
    // Opened after mount, as a person opens it: Vuetify counts a parent's open
    // children only when one opens, so one mounted open is never counted.
    const inner = ref(false);
    const clicks = mountClickToClose(
      `<v-menu v-model="outer" :close-on-content-click="false">
        <template #activator="{ props }">
          <button v-bind="props" type="button" id="opener">More</button>
        </template>
        <div class="panel">
          <v-menu v-model="inner" location="end">
            <template #activator="{ props }">
              <button v-bind="props" type="button" id="sub">Sort</button>
            </template>
            <div class="panel">
              <button type="button" id="oldest" @click="clicks++">Oldest</button>
            </div>
          </v-menu>
        </div>
      </v-menu>`,
      { outer, inner },
    );
    await nextTick();
    inner.value = true;
    await vi.waitFor(() => expect(document.getElementById("oldest")).toBeTruthy());
    await pressAsBrowser("oldest");
    expect(clicks.value).toBe(1);
    expect(inner.value).toBe(false);
    // Vuetify closes each parent 40 ms after its child (`closeParents`).
    await vi.waitFor(() => expect(outer.value).toBe(false), { timeout: 1000 });
  });
});
