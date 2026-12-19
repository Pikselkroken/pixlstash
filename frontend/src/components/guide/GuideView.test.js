// The Guide's own links (the crumb, a concept card, a New in 2.x headline)
// keep the sidebar row but not the view or task of the concept they leave, so
// the next concept opens on its tasks.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const nav = vi.hoisted(() => ({
  route: { path: "/guide", params: {}, query: {} },
  push: null,
}));

vi.mock("vue-router", () => ({
  useRoute: () => nav.route,
  useRouter: () => ({ push: nav.push, replace: vi.fn() }),
}));
vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return { isReadOnly: ref(false), onSessionReset: () => () => {} };
});
vi.mock("../../guide/needs", async (importOriginal) => ({
  ...(await importOriginal()),
  readNeeds: () => Promise.resolve({}),
}));

import GuideView from "./GuideView.vue";
import { CONCEPT_BY_ID } from "../../stores/useGuideStore";
import { HEADLINES } from "../../guide/catalogue";

enableAutoUnmount(afterEach);

beforeEach(() => {
  setActivePinia(createPinia());
  nav.push = vi.fn();
});

function mountAt(path, params, query) {
  nav.route = { path, params, query };
  return mount(GuideView, {
    global: {
      stubs: {
        VIcon: true,
        NameFilterField: true,
        GuideConcept: true,
        GuideConceptCard: {
          props: ["concept"],
          emits: ["open"],
          template: `<button class="card" :data-id="concept.id" @click="$emit('open', concept)"></button>`,
        },
      },
    },
  });
}

describe("GuideView - links keep the sidebar row, not the view or task", () => {
  it("the crumb back to the Guide drops view and task", async () => {
    const wrapper = mountAt(
      "/guide/people",
      { concept: "people" },
      { in: "goal:organise", view: "docs", task: "create-person" },
    );
    await wrapper.find(".gv-crumb-link").trigger("click");
    expect(nav.push).toHaveBeenCalledWith({
      path: "/guide",
      query: { in: "goal:organise" },
    });
  });

  it("a concept card drops view and task", async () => {
    const wrapper = mountAt("/guide", {}, { view: "docs", task: "create-person" });
    await wrapper.find('.card[data-id="people"]').trigger("click");
    expect(nav.push).toHaveBeenCalledWith({
      path: "/guide/people",
      query: { in: undefined },
    });
  });

  it("a headline drops view and keeps only its own task", async () => {
    const h = HEADLINES[0];
    expect(CONCEPT_BY_ID[h.concept]).toBeTruthy();
    const wrapper = mountAt("/guide", {}, { in: "new", view: "docs", task: "other" });
    await wrapper.find(`[data-testid="guide-headline-${h.id}"]`).trigger("click");
    expect(nav.push).toHaveBeenCalledWith({
      path: `/guide/${h.concept}`,
      query: { in: "new", task: h.task },
    });
  });
});
