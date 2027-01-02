// AppDialog - the Back button (or mouse Back, or Alt+Left) with a dialog open.
//
// Back closes the top dialog and leaves the page under it alone; a persistent
// dialog keeps the page and stays open. Vuetify's own close-on-back skips any
// history entry the router wrote with `replace` (the entry the app started on
// is one), so on those Back changed the page behind an open Settings. This
// needs the real VDialog and a real web-history router, so it has its own file.

import { afterEach, describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { createRouter, createWebHistory } from "vue-router";
import { createVuetify } from "vuetify";
import * as components from "vuetify/components";
import * as directives from "vuetify/directives";

import AppDialog from "./AppDialog.vue";

const vuetify = createVuetify({ components, directives });
const Page = { template: "<div />" };

const mounted = [];
afterEach(() => {
  while (mounted.length) mounted.pop().unmount();
  document.body.innerHTML = "";
});

/** Wait for a condition the router or the dialog reaches asynchronously. */
async function until(condition, what) {
  for (let i = 0; i < 100; i += 1) {
    if (condition()) return;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  throw new Error(`timed out waiting for ${what}`);
}

/** Settings over a page, with a menu and a second dialog it can open on top. */
async function mountPage({ persistent = false } = {}) {
  const router = createRouter({
    history: createWebHistory(),
    routes: [
      { path: "/", component: Page },
      { path: "/scrapheap", component: Page },
      { path: "/guide", component: Page },
      { path: "/models/runs", component: Page },
      { path: "/training-runs", redirect: "/models/runs" },
    ],
  });
  router.push("/");
  await router.isReady();
  const wrapper = mount(
    {
      components: { AppDialog },
      data: () => ({ outer: false, inner: false, menu: false, persistent }),
      template: `
        <div>
          <AppDialog
            :open="outer"
            :persistent="persistent"
            title="Settings"
            @close="outer = false"
          >
            <v-menu v-model="menu">
              <template #activator="{ props: menuProps }">
                <button v-bind="menuProps">Folder</button>
              </template>
              <div class="folder-menu">Rescan</div>
            </v-menu>
            <AppDialog :open="inner" title="What's new" @close="inner = false">
              <p>Notes</p>
            </AppDialog>
          </AppDialog>
        </div>`,
    },
    {
      attachTo: document.body,
      global: { plugins: [vuetify, router], stubs: { transition: false } },
    },
  );
  mounted.push(wrapper);
  return { wrapper, router };
}

/** Go back one entry and wait until the router has settled on an answer. */
async function back(router) {
  const before = window.location.href;
  let settled = false;
  const stop = router.afterEach(() => {
    settled = true;
  });
  window.history.back();
  await until(
    () => settled && window.location.href === before,
    "Back to be refused and the address put back",
  ).catch(async () => {
    await until(() => settled, "the router to take Back");
  });
  stop();
  await nextTick();
}

describe("Back with a dialog open", () => {
  it.each([
    ["an entry the router pushed", false],
    ["an entry the router replaced, like the one the app opened on", true],
  ])(
    "closes the dialog and keeps the page, back to %s",
    async (_, replaced) => {
      const { wrapper, router } = await mountPage();
      await router.push("/guide");
      if (replaced) await router.replace("/guide?from=start");
      await router.push("/scrapheap");
      wrapper.vm.outer = true;
      await until(
        () => document.querySelector(".v-overlay--active"),
        "Settings",
      );

      await back(router);

      expect(router.currentRoute.value.fullPath).toBe("/scrapheap");
      expect(window.location.pathname).toBe("/scrapheap");
      expect(wrapper.vm.outer).toBe(false);
    },
  );

  it("closes only the top dialog", async () => {
    const { wrapper, router } = await mountPage();
    await router.replace("/guide");
    await router.push("/scrapheap");
    wrapper.vm.outer = true;
    await nextTick();
    wrapper.vm.inner = true;
    await until(
      () => document.querySelectorAll(".v-overlay--active").length === 2,
      "both dialogs",
    );

    await back(router);

    expect(router.currentRoute.value.fullPath).toBe("/scrapheap");
    expect([wrapper.vm.outer, wrapper.vm.inner]).toEqual([true, false]);
  });

  // A menu over the dialog is the top overlay: Back is the menu's, and closes
  // the dialog only on the next press. The menu's own close-on-back closes it
  // in a browser, on an entry the router pushed; jsdom fires the popstate
  // before the router's guards, where Vuetify's guard never sees its Back, so
  // this checks the part that is the dialog's: it stays, and so does the page.
  it.each([
    ["an entry the router pushed", false],
    ["an entry the router replaced", true],
  ])(
    "leaves the dialog and the page alone under a menu, back to %s",
    async (_, replaced) => {
      const { wrapper, router } = await mountPage();
      await router.push("/guide");
      if (replaced) await router.replace("/guide?from=start");
      await router.push("/scrapheap");
      wrapper.vm.outer = true;
      await until(
        () => document.querySelector(".v-overlay--active"),
        "Settings",
      );
      // The menu mounts with the dialog's content, after the dialog's guard.
      wrapper.vm.menu = true;
      await until(
        () => document.querySelectorAll(".v-overlay--active").length === 2,
        "the menu",
      );
      // Vuetify moves the top of its stack on a timer.
      await new Promise((resolve) => setTimeout(resolve, 20));

      await back(router);

      expect(router.currentRoute.value.fullPath).toBe("/scrapheap");
      expect(wrapper.vm.outer).toBe(true);
    },
  );

  // The router follows an entry whose path redirects as a new navigation, and
  // puts no address back when that is refused. An older build wrote such an
  // entry when the path was still a page: its state names that path, as it does
  // after the tab reloads across the upgrade.
  it("puts the address back when the entry Back lands on now redirects", async () => {
    const { wrapper, router } = await mountPage();
    await router.push("/guide");
    window.history.replaceState(
      { ...window.history.state, current: "/training-runs" },
      "",
      "/training-runs",
    );
    await router.push("/scrapheap");
    wrapper.vm.outer = true;
    await until(() => document.querySelector(".v-overlay--active"), "Settings");

    await back(router);

    expect(router.currentRoute.value.fullPath).toBe("/scrapheap");
    expect(window.location.pathname).toBe("/scrapheap");
    expect(wrapper.vm.outer).toBe(false);
  });

  it("keeps the page and a persistent dialog open", async () => {
    const { wrapper, router } = await mountPage({ persistent: true });
    await router.replace("/guide");
    await router.push("/scrapheap");
    wrapper.vm.outer = true;
    await until(() => document.querySelector(".v-overlay--active"), "Settings");

    await back(router);

    expect(router.currentRoute.value.fullPath).toBe("/scrapheap");
    expect(wrapper.vm.outer).toBe(true);
  });

  it("goes back as usual with no dialog open", async () => {
    const { router } = await mountPage();
    await router.replace("/guide");
    await router.push("/scrapheap");

    await back(router);

    expect(router.currentRoute.value.fullPath).toBe("/guide");
  });
});
