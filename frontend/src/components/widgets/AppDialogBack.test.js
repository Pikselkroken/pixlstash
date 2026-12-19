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

/** Settings over a page, with a second dialog it can open on top. */
async function mountPage({ persistent = false } = {}) {
  const router = createRouter({
    history: createWebHistory(),
    routes: [
      { path: "/", component: Page },
      { path: "/scrapheap", component: Page },
      { path: "/guide", component: Page },
    ],
  });
  router.push("/");
  await router.isReady();
  const wrapper = mount(
    {
      components: { AppDialog },
      data: () => ({ outer: false, inner: false, persistent }),
      template: `
        <div>
          <AppDialog
            :open="outer"
            :persistent="persistent"
            title="Settings"
            @close="outer = false"
          >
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
