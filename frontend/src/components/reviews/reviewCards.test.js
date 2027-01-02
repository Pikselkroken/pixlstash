// Component mount/update coverage for the review-session decision UI.
//
// These were absent (only the store was unit-tested), which is how BUG-RS-1 - a
// render crash on the Loading -> card transition - shipped past 189 unit + 61
// API tests. Each test MOUNTS a review component with representative props and
// asserts it renders AND survives an update without throwing.
//
// NOTE on BUG-RS-1 specifically: the crash was a v-if branch-key collision that
// only manifests with the PRODUCTION Vue compiler (a dev build wraps the later
// v-if branches in DEV_ROOT_FRAGMENTs with distinct auto-keys, so the explicit
// card key never collides). Vitest compiles SFCs in dev mode, so these mounts
// cannot reproduce that exact prod-only crash; they guard general render health
// and the null -> binary -> pair transition. The authoritative BUG-RS-1 guard
// is the production-build e2e spec (e2e/specs/review-session.spec.js).

import { describe, it, expect, beforeEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";
import { nextTick, h } from "vue";

vi.mock("../../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  appendShareToken: vi.fn((url) => url),
  onSessionReset: () => () => {},
  sessionContext: { value: null },
  apiClient: {
    get: vi.fn().mockResolvedValue({ data: [] }),
    post: vi.fn().mockResolvedValue({ data: {} }),
  },
  isReadOnly: { value: false },
}));

import { apiClient, appendShareToken } from "../../utils/apiClient";
import ReviewBinaryCard from "./ReviewBinaryCard.vue";
import ReviewPairCard from "./ReviewPairCard.vue";
import ReviewDecisionBar from "./ReviewDecisionBar.vue";
import ReviewSessionView from "./ReviewSessionView.vue";
import { useReviewSessionsStore } from "../../stores/useReviewSessionsStore";
import { useLockedSetsStore } from "../../stores/useLockedSetsStore";

// Mark the given picture ids as locked by a set (drives lockedSetsStore lookups
// the review cards use for their lock markers / decision gating).
function lockPictures(name, pictureIds) {
  const s = useLockedSetsStore();
  s.sets = [{ id: 99, name, picture_ids: pictureIds }];
}

// jsdom has no ResizeObserver; ReviewBinaryCard observes its <img>.

// Stub Vuetify's <v-icon> so we can mount in isolation without registering
// Vuetify (it just renders its glyph text into an <i>).
const VIcon = {
  name: "v-icon",
  setup: (_props, { slots }) => () => h("i", { class: "v-icon" }, slots.default?.()),
};

// The one tooltip surface, reduced to what a test can read: the tip's text as
// `data-tip`, on the activator element or on a marker inside the parent. A
// describing tip claims its activator's `aria-describedby`, as the real one does.
const TooltipStub = {
  name: "Tooltip",
  props: ["text", "shortcut", "location", "disabled", "describe", "activator"],
  template: `<slot
      v-if="$slots.activator"
      name="activator"
      :props="{
        'data-tip': text || undefined,
        'aria-describedby': describe === false ? undefined : 'tooltip-stub',
      }"
    /><span v-else-if="text" class="tip" :data-tip="text" />`,
};

const globalOpts = {
  stubs: { Tooltip: TooltipStub, "v-icon": VIcon },
  provide: {
    "rs-backend-url": "http://backend.test",
    "rs-open-zoom": () => {},
    "rs-open-tag-apply": () => {},
  },
};

function binaryItem(overrides = {}) {
  return {
    id: 1, // deliberately 1: the value that collided with the Loading branch
    kind: "binary",
    direction: "remove",
    tag: "shirt",
    picture_id: 10,
    picture_ext: "jpg",
    confidence: 0.82,
    neighbors: [
      { picture_id: 11, has: true },
      { picture_id: 12, has: false },
      { picture_id: 13, has: true },
    ],
    ...overrides,
  };
}

function pairItem(overrides = {}) {
  return {
    id: 2,
    kind: "pair",
    direction: "remove",
    tag: "shirt",
    picture_id: 20,
    picture_ext: "jpg",
    confidence: 0.9,
    twin_picture_id: 21,
    twin_ext: "jpg",
    twin_confidence: 0.15,
    twin_sim: 0.98,
    ...overrides,
  };
}

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  vi.clearAllMocks();
  appendShareToken.mockImplementation((url) => url);
  apiClient.get.mockResolvedValue({ data: [] });
  apiClient.post.mockResolvedValue({ data: {} });
  appendShareToken.mockImplementation((url) => url);
});

// Stands in for an active share token, so a test can see which URLs carry it.
const withToken = (url) => `${url}${url.includes("?") ? "&" : "?"}token=t`;

describe("ReviewBinaryCard", () => {
  it("mounts a remove suggestion with neighbours and the tagger line", () => {
    const w = mount(ReviewBinaryCard, { props: { item: binaryItem() }, global: globalOpts });
    expect(w.find(".rs-bin").exists()).toBe(true);
    expect(w.find(".rs-bin-banner--remove").exists()).toBe(true);
    expect(w.text()).toContain("shirt");
    // 2 of 3 neighbours carry the tag.
    expect(w.text()).toContain("2 of 3");
  });

  it("mounts an add suggestion (opposite banner)", () => {
    const w = mount(ReviewBinaryCard, {
      props: { item: binaryItem({ direction: "add" }) },
      global: globalOpts,
    });
    expect(w.find(".rs-bin-banner--add").exists()).toBe(true);
  });

  it("shows the reason (not a 0/0 vote) for a zero-ground-truth fallback card", () => {
    const w = mount(ReviewBinaryCard, {
      props: {
        item: binaryItem({
          neighbors: [],
          reason: "model is confident (91%) and there is nothing to compare to",
        }),
      },
      global: globalOpts,
    });
    // The free-text reason renders...
    expect(w.text()).toContain("model is confident (91%)");
    // ...and no fabricated "0 of 0" neighbour vote or Similar column.
    expect(w.text()).not.toContain("0 of 0");
    expect(w.text()).not.toContain("similar images have it");
    expect(w.find(".rs-similar-closed").exists()).toBe(false);
    expect(w.find(".rs-similar").exists()).toBe(false);
  });

  it("still shows the neighbour vote when neighbours are present", () => {
    const w = mount(ReviewBinaryCard, {
      props: { item: binaryItem({ reason: "ignored when neighbours exist" }) },
      global: globalOpts,
    });
    expect(w.text()).toContain("2 of 3");
    expect(w.text()).not.toContain("ignored when neighbours exist");
  });

  it("marks a locked neighbour thumb with a reference-only lock", () => {
    // Neighbour 12 is in a locked set; the suspect (10) and other neighbours
    // are not - exactly one thumb lock should appear.
    lockPictures("Frozen eval", [12]);
    const w = mount(ReviewBinaryCard, { props: { item: binaryItem() }, global: globalOpts });
    const locks = w.findAll(".rs-thumb-lock");
    expect(locks).toHaveLength(1);
    // The reason rides the thumb's own tip: a second tip on the chip inside it
    // would open on top of the first.
    const thumb = w
      .findAll(".rs-thumb")
      .find((t) => t.find(".rs-thumb-lock").exists());
    const tip = thumb.find(".tip").attributes("data-tip");
    expect(tip).toContain("Reference only");
    expect(tip).toContain("Frozen eval");
  });

  it("shows no thumb lock when no neighbour is locked", () => {
    const w = mount(ReviewBinaryCard, { props: { item: binaryItem() }, global: globalOpts });
    expect(w.find(".rs-thumb-lock").exists()).toBe(false);
  });

  it("survives an item update and a heatmap toggle without throwing", async () => {
    const store = useReviewSessionsStore();
    const w = mount(ReviewBinaryCard, { props: { item: binaryItem() }, global: globalOpts });
    store.setHeatmapEnabled(true);
    await w.setProps({ item: binaryItem({ confidence: 0.2 }) });
    await flushPromises();
    await nextTick();
    expect(w.find(".rs-bin").exists()).toBe(true);
  });

  // The batch read's `?v=` changes when a picture is turned; the plain URL
  // lets the browser keep showing the thumbnail from before the turn.
  it("takes the neighbour and extension-less thumbnails from the batch read", () => {
    const thumbs = {
      10: { thumbnail: "/pictures/thumbnails/10.webp?v=a" },
      11: { thumbnail: "/pictures/thumbnails/11.webp?v=b" },
      12: { thumbnail: null },
      13: { thumbnail: "/pictures/thumbnails/13.webp?v=c" },
    };
    const w = mount(ReviewBinaryCard, {
      props: { item: binaryItem({ picture_ext: null }), thumbs },
      global: globalOpts,
    });
    expect(w.find(".rs-bin-img").attributes("src")).toBe(
      "http://backend.test/pictures/thumbnails/10.webp?v=a",
    );
    expect(w.findAll(".rs-thumb-img").map((img) => img.attributes("src"))).toEqual([
      "http://backend.test/pictures/thumbnails/11.webp?v=b",
      "http://backend.test/pictures/thumbnails/12.webp",
      "http://backend.test/pictures/thumbnails/13.webp?v=c",
    ]);
  });

  it("falls back to the batch read's thumbnail when the full image fails before the read lands", async () => {
    const w = mount(ReviewBinaryCard, { props: { item: binaryItem() }, global: globalOpts });
    expect(w.find(".rs-bin-img").attributes("src")).toBe("/api/v1/pictures/10.jpg");
    await w.find(".rs-bin-img").trigger("error");
    await w.setProps({ thumbs: { 10: { thumbnail: "/pictures/thumbnails/10.webp?v=a" } } });
    expect(w.find(".rs-bin-img").attributes("src")).toBe(
      "http://backend.test/pictures/thumbnails/10.webp?v=a",
    );
  });

  it("shows the plain thumbnail for a failed read and none before its answer", () => {
    // 11's read failed (null); 12 and 13 have no answer yet.
    const w = mount(ReviewBinaryCard, {
      props: { item: binaryItem(), thumbs: { 11: null } },
      global: globalOpts,
    });
    expect(w.findAll(".rs-thumb-img").map((img) => img.attributes("src"))).toEqual([
      "http://backend.test/pictures/thumbnails/11.webp",
      "",
      "",
    ]);
  });

  it("puts the share token on the card's image and thumbnail URLs", async () => {
    appendShareToken.mockImplementation((url) =>
      url.includes("?") ? `${url}&token=t` : `${url}?token=t`,
    );
    const w = mount(ReviewBinaryCard, {
      props: {
        item: binaryItem(),
        thumbs: { 10: { thumbnail: "/pictures/thumbnails/10.webp?v=a" }, 11: null },
      },
      global: globalOpts,
    });
    expect(w.find(".rs-bin-img").attributes("src")).toBe(
      "/api/v1/pictures/10.jpg?token=t",
    );
    expect(w.findAll(".rs-thumb-img")[0].attributes("src")).toBe(
      "http://backend.test/pictures/thumbnails/11.webp?token=t",
    );
  });

  it("puts the share token on the picture and thumbnail URLs", async () => {
    appendShareToken.mockImplementation(withToken);
    const thumbs = { 11: { thumbnail: "/pictures/thumbnails/11.webp?v=b" }, 12: null, 13: null };
    const w = mount(ReviewBinaryCard, {
      props: { item: binaryItem(), thumbs },
      global: globalOpts,
    });
    expect(w.find(".rs-bin-img").attributes("src")).toBe(
      "/api/v1/pictures/10.jpg?token=t",
    );
    expect(w.findAll(".rs-thumb-img").map((img) => img.attributes("src"))).toEqual([
      "http://backend.test/pictures/thumbnails/11.webp?v=b&token=t",
      "http://backend.test/pictures/thumbnails/12.webp?token=t",
      "http://backend.test/pictures/thumbnails/13.webp?token=t",
    ]);
  });
});

describe("ReviewPairCard", () => {
  it("mounts a pair suggestion with both panes", () => {
    const w = mount(ReviewPairCard, { props: { item: pairItem() }, global: globalOpts });
    expect(w.find(".rs-pair").exists()).toBe(true);
    expect(w.findAll(".rs-pair-pane")).toHaveLength(2);
    expect(w.text()).toContain("shirt");
  });

  it("survives a direction flip without throwing", async () => {
    const w = mount(ReviewPairCard, { props: { item: pairItem() }, global: globalOpts });
    await w.setProps({ item: pairItem({ direction: "add" }) });
    await nextTick();
    expect(w.findAll(".rs-pair-pane")).toHaveLength(2);
  });

  // On a PAIR card both pictures are written by some corner, so a locked pane
  // BLOCKS decisions - it is not an inert reference. The badge must say so
  // rather than reuse the reference-only wording (which belongs to the binary
  // card's neighbour thumbs).
  it("marks a locked twin pane as blocking, not reference-only", () => {
    // twin_picture_id 21 lives in a locked set; the suspect (20) does not.
    lockPictures("Frozen eval", [21]);
    const w = mount(ReviewPairCard, { props: { item: pairItem() }, global: globalOpts });
    const badges = w.findAll(".rs-lock-badge");
    expect(badges).toHaveLength(1);
    const title = badges[0].attributes("data-tip");
    expect(title).toContain("Frozen eval");
    expect(title).toContain("unavailable");
    expect(title).not.toContain("Reference only");
  });

  it("reads the locking set name from the payload without the lock store", () => {
    // No lockedSetsStore entry at all - the suggestion payload ships the names.
    const w = mount(ReviewPairCard, {
      props: {
        item: pairItem({
          twin_locked: true,
          twin_locked_sets: [{ id: 3, name: "Holiday 2019" }],
        }),
      },
      global: globalOpts,
    });
    const badges = w.findAll(".rs-lock-badge");
    expect(badges).toHaveLength(1);
    expect(badges[0].attributes("data-tip")).toContain("Holiday 2019");
  });

  it("shows no lock badge when neither pane is locked", () => {
    const w = mount(ReviewPairCard, { props: { item: pairItem() }, global: globalOpts });
    expect(w.find(".rs-lock-badge").exists()).toBe(false);
  });

  it("takes a pane's thumbnail from the batch read", async () => {
    const thumbs = {
      20: { thumbnail: "/pictures/thumbnails/20.webp?v=a" },
      21: { thumbnail: "/pictures/thumbnails/21.webp?v=b" },
    };
    const w = mount(ReviewPairCard, {
      props: { item: pairItem({ twin_ext: null }), thumbs },
      global: globalOpts,
    });
    // A remove suggestion puts the suspect (20) left and the twin (21) right.
    const [suspect, twin] = w.findAll(".rs-pair-img");
    expect(twin.attributes("src")).toBe("http://backend.test/pictures/thumbnails/21.webp?v=b");
    await suspect.trigger("error");
    expect(suspect.attributes("src")).toBe(
      "http://backend.test/pictures/thumbnails/20.webp?v=a",
    );
  });

  it("puts the share token on both panes' URLs", () => {
    appendShareToken.mockImplementation(withToken);
    const w = mount(ReviewPairCard, {
      props: {
        item: pairItem({ twin_ext: null }),
        thumbs: { 21: { thumbnail: "/pictures/thumbnails/21.webp?v=b" } },
      },
      global: globalOpts,
    });
    const [suspect, twin] = w.findAll(".rs-pair-img");
    expect(suspect.attributes("src")).toBe("/api/v1/pictures/20.jpg?token=t");
    expect(twin.attributes("src")).toBe(
      "http://backend.test/pictures/thumbnails/21.webp?v=b&token=t",
    );
  });
});

describe("ReviewDecisionBar", () => {
  it("renders the binary buttons for a binary card", () => {
    const w = mount(ReviewDecisionBar, {
      props: { kind: "binary", direction: "remove", canUndo: false, gamify: false, hold: false },
      global: globalOpts,
    });
    expect(w.find(".rs-decide-btn--yes").exists()).toBe(true);
    expect(w.find(".rs-decide-btn--no").exists()).toBe(true);
  });

  it("survives a kind flip binary -> pair (Both/Neither/Left/Right appear)", async () => {
    const w = mount(ReviewDecisionBar, {
      props: { kind: "binary", direction: "remove", canUndo: false, gamify: false, hold: false },
      global: globalOpts,
    });
    await w.setProps({ kind: "pair" });
    await nextTick();
    expect(w.text()).toContain("Both");
    expect(w.text()).toContain("Neither");
    expect(w.text()).toContain("Left only");
    expect(w.text()).toContain("Right only");
  });

  it("emits answer on Yes/No click", async () => {
    const w = mount(ReviewDecisionBar, {
      props: { kind: "binary", direction: "remove", canUndo: false, gamify: false, hold: false },
      global: globalOpts,
    });
    await w.find(".rs-decide-btn--yes").trigger("click");
    expect(w.emitted("answer")?.[0]).toEqual(["yes"]);
  });

  // A blocked control must stay in the tab order. `disabled` removes it, so a
  // keyboard user could never reach it to discover why it does nothing - the
  // same silence the whole change exists to remove.
  it("marks blocked decisions aria-disabled (focusable), never disabled", () => {
    const reason = "Can't decide - this picture is in the locked set 'Frozen eval'.";
    const w = mount(ReviewDecisionBar, {
      props: {
        kind: "binary",
        direction: "remove",
        canUndo: false,
        gamify: false,
        hold: false,
        blocked: { yes: reason, no: reason },
        lockNote: "Locked by 'Frozen eval' - Skip to move on",
        lockDetail: reason,
      },
      global: globalOpts,
    });
    const yes = w.find(".rs-decide-btn--yes");
    const no = w.find(".rs-decide-btn--no");
    expect(yes.attributes("aria-disabled")).toBe("true");
    expect(no.attributes("aria-disabled")).toBe("true");
    expect(yes.attributes("disabled")).toBeUndefined();
    expect(no.attributes("disabled")).toBeUndefined();
    expect(yes.attributes("data-tip")).toBe(reason);

    // The reason is co-located and pointed at, so it is heard on focus.
    const chip = w.find(".rs-decide-lock");
    expect(chip.exists()).toBe(true);
    expect(chip.attributes("id")).toBeTruthy();
    expect(yes.attributes("aria-describedby")).toBe(chip.attributes("id"));

    // Skip must stay fully enabled - it makes no backend change and is the only
    // way past a locked card.
    const skip = w.findAll(".rs-decide-btn").find((b) => b.text().includes("Skip"));
    expect(skip.attributes("disabled")).toBeUndefined();
    expect(skip.attributes("aria-disabled")).toBeUndefined();
  });

  it("keeps the key-slip hold on real `disabled` (nothing to explain)", () => {
    const w = mount(ReviewDecisionBar, {
      props: { kind: "binary", direction: "remove", canUndo: false, gamify: false, hold: true },
      global: globalOpts,
    });
    expect(w.find(".rs-decide-btn--yes").attributes("disabled")).toBeDefined();
  });

  it("still emits on a blocked click so the parent's single guard decides", async () => {
    const w = mount(ReviewDecisionBar, {
      props: {
        kind: "binary",
        direction: "remove",
        canUndo: false,
        gamify: false,
        hold: false,
        blocked: { yes: "nope" },
      },
      global: globalOpts,
    });
    await w.find(".rs-decide-btn--yes").trigger("click");
    expect(w.emitted("answer")?.[0]).toEqual(["yes"]);
  });

  it("leaves Undo `disabled` when there is nothing to undo", () => {
    const w = mount(ReviewDecisionBar, {
      props: { kind: "binary", direction: "remove", canUndo: false, gamify: false, hold: false },
      global: globalOpts,
    });
    const undo = w.findAll(".rs-decide-btn").find((b) => b.text().includes("Undo"));
    expect(undo.attributes("disabled")).toBeDefined();
    expect(undo.attributes("aria-disabled")).toBeUndefined();
  });
});

describe("ReviewSessionView", () => {
  const session = {
    id: "sess1",
    tag: "shirt",
    stats: { found: 3, scanned: 100, prev_reviewed: 0 },
    created_at: null,
    stale: false,
  };

  function seed(store, queue) {
    store.sessions = [session];
    store.view = { type: "session", id: "sess1" };
    store.queues = { sess1: queue };
  }

  it("shows Loading while the queue is loading and empty", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [], loading: true, error: null });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    expect(w.text()).toContain("Loading");
    expect(w.find(".rs-card").exists()).toBe(false);
  });

  // The direct BUG-RS-1 scenario: Loading -> a binary card whose id is 1 (the
  // value that used to collide with the Loading branch's key). Asserts the card
  // renders and the decision bar appears.
  it("transitions Loading -> binary card (id=1) and renders the card + decision bar", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [], loading: true, error: null });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();

    store.queues = { sess1: { items: [binaryItem({ id: 1 })], loading: false, error: null } };
    await flushPromises();
    await nextTick();

    expect(w.find(".rs-card").exists()).toBe(true);
    expect(w.find(".rs-bin").exists()).toBe(true);
    expect(w.find(".rs-decide").exists()).toBe(true);
    expect(w.text()).not.toContain("Loading");
  });

  it("advances binary -> pair card without throwing", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1 })], loading: false, error: null });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    expect(w.find(".rs-bin").exists()).toBe(true);

    store.queues = { sess1: { items: [pairItem({ id: 2 })], loading: false, error: null } };
    await flushPromises();
    await nextTick();

    expect(w.find(".rs-pair").exists()).toBe(true);
    expect(w.findAll(".rs-pair-pane")).toHaveLength(2);
  });

  // A review of a supplied list (#2676): at the end it reads the SERVER receipt,
  // which keeps the control answers out of removed/added/kept and scores them.
  it("ends a list review on the server receipt and the control scores", async () => {
    const store = useReviewSessionsStore();
    const list = { ...session, source: "supplied_list", stats: { found: 6, scanned: 4 } };
    store.sessions = [list];
    store.view = { type: "session", id: "sess1" };
    store.queues = { sess1: { items: [], loading: false, error: null } };
    // The blind local tally counted a contradicted control as a removal.
    store.tallies = { sess1: { removed: 2, added: 0, kept: 4, skipped: 0 } };
    store.fetchDetail = async (id) => {
      store.details = {
        [id]: {
          receipt: {
            removed: 1,
            added: 0,
            kept: 3,
            skipped: 0,
            controls: {
              pos_confirmed: 0,
              pos_overturned: 1,
              neg_confirmed: 1,
              neg_overturned: 0,
              skipped: 0,
              pending: 0,
            },
          },
        },
      };
    };
    const w = mount(ReviewSessionView, { props: { session: list }, global: globalOpts });
    await flushPromises();
    await nextTick();

    const text = w.text().replace(/\s+/g, " ");
    expect(text).toContain("Your list · 6 pictures to judge");
    expect(text).toContain("6 pictures judged");
    expect(text).toContain("✗ 1 removed");
    expect(text).toContain("✓ 3 kept");
    expect(text).toContain(
      "Controls: 0 of 1 earlier “yes” repeated · 1 of 1 earlier “no” repeated.",
    );
    // No scan behind a list, so nothing to refresh.
    expect(text).not.toContain("Refresh");
  });

  it("blocks decisions when the current suspect is in a locked set", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1, picture_id: 10 })], loading: false, error: null });
    // Lock the suspect picture (10) after the session materialised.
    lockPictures("Frozen eval", [10]);
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    expect(w.find(".rs-bin").exists()).toBe(true);
    expect(w.find(".rs-decide-btn--yes").attributes("aria-disabled")).toBe("true");
    expect(w.find(".rs-decide-btn--no").attributes("aria-disabled")).toBe("true");
    expect(w.find(".rs-decide-lock").text()).toContain("Frozen eval");
  });

  // THE reported bug: on a pair card the locked picture is almost always the
  // TWIN, and the fix-twin / swap corners write it. The old gate tested only the
  // suspect, so every button stayed live and the request 423'd.
  it("blocks the twin-writing corners when the TWIN is locked", async () => {
    const store = useReviewSessionsStore();
    // direction 'remove': both -> fix-twin (twin), right -> swap (both sides);
    // neither -> accept and left -> dismiss touch only the free suspect.
    seed(store, {
      items: [
        pairItem({
          id: 2,
          picture_id: 20,
          twin_picture_id: 21,
          twin_locked: true,
          twin_locked_sets: [{ id: 3, name: "Holiday 2019" }],
        }),
      ],
      loading: false,
      error: null,
    });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    const btn = (verb) =>
      w.findAll(".rs-decide-btn").find((b) => b.text().includes(verb));
    expect(btn("Both").attributes("aria-disabled")).toBe("true");
    expect(btn("Right only").attributes("aria-disabled")).toBe("true");
    // Over-blocking is its own regression: the suspect-only corners stay live.
    expect(btn("Neither").attributes("aria-disabled")).toBeUndefined();
    expect(btn("Left only").attributes("aria-disabled")).toBeUndefined();
    expect(w.find(".rs-decide-lock").text()).toContain("Holiday 2019");
  });

  it("issues no request, announces, and never flickers the tally on a blocked click", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1, picture_id: 10 })], loading: false, error: null });
    lockPictures("Frozen eval", [10]);
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    // The view reads the cards' thumbnails on mount; only the click's requests count.
    apiClient.post.mockClear();
    const tallyBefore = JSON.stringify(store.activeTally);

    await w.find(".rs-decide-btn--yes").trigger("click");
    await flushPromises();

    // No network write at all - the card is refused client-side, not by a 423.
    expect(apiClient.post).not.toHaveBeenCalled();
    // The reason is announced assertively, in a clipped (not display:none) node.
    const live = w.find('[aria-live="assertive"]');
    expect(live.classes()).toContain("visually-hidden");
    expect(live.text()).toContain("Frozen eval");
    expect(live.text()).toContain("Skip to move on");
    // No optimistic pop / rollback: the tally and the queue never move.
    expect(JSON.stringify(store.activeTally)).toBe(tallyBefore);
    expect(store.queues.sess1.items).toHaveLength(1);
  });

  // The keyboard path used the `return attempt(x), true` comma operator, which
  // reported the key consumed even when attempt() bailed - the overlay then
  // called preventDefault() and the user got nothing at all.
  it("announces on a blocked keyboard shortcut instead of swallowing it", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1, picture_id: 10 })], loading: false, error: null });
    lockPictures("Frozen eval", [10]);
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    apiClient.post.mockClear();

    expect(w.vm.handleKey("y")).toBe(true);
    await nextTick();

    expect(apiClient.post).not.toHaveBeenCalled();
    expect(w.find('[aria-live="assertive"]').text()).toContain("Frozen eval");
    expect(store.queues.sess1.items).toHaveLength(1);
  });

  it("clears the announcement when the card changes", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1, picture_id: 10 })], loading: false, error: null });
    lockPictures("Frozen eval", [10]);
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    w.vm.handleKey("y");
    await nextTick();
    expect(w.find('[aria-live="assertive"]').text()).not.toBe("");

    store.queues = { sess1: { items: [binaryItem({ id: 7, picture_id: 77 })], loading: false, error: null } };
    await flushPromises();
    await nextTick();
    expect(w.find('[aria-live="assertive"]').text()).toBe("");
  });

  // Over-blocking regression guard: an unlocked card must behave exactly as
  // before - no chip, no aria-disabled, and a real decision dispatched.
  it("leaves an unlocked card completely unaffected", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1, picture_id: 10 })], loading: false, error: null });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();

    expect(w.find(".rs-decide-lock").exists()).toBe(false);
    const yes = w.find(".rs-decide-btn--yes");
    expect(yes.attributes("aria-disabled")).toBeUndefined();
    expect(yes.attributes("aria-describedby")).toBeUndefined();

    await yes.trigger("click");
    await flushPromises();
    // 'remove' + yes -> dismiss.
    expect(apiClient.post).toHaveBeenCalledWith("/tag_suggestions/1/dismiss");
    expect(w.find('[aria-live="assertive"]').text()).toBe("");
  });

  // Undo is one-way on a locked card: reopen guards both sides unconditionally.
  // Letting it fail silently would reproduce the bug being fixed.
  it("explains, rather than silently fails, Undo on a locked-twin decision", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 5, picture_id: 50 })], loading: false, error: null });
    store.undoStacks = {
      sess1: [
        {
          item: pairItem({
            id: 2,
            twin_locked: true,
            twin_locked_sets: [{ id: 3, name: "Holiday 2019" }],
          }),
          action: "accept",
          delta: { removed: 1 },
          votes: [],
        },
      ],
    };
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    apiClient.post.mockClear();

    const undo = w.findAll(".rs-decide-btn").find((b) => b.text().includes("Undo"));
    // Focusable, marked, and explained - not a dead `disabled` control.
    expect(undo.attributes("aria-disabled")).toBe("true");
    expect(undo.attributes("disabled")).toBeUndefined();
    expect(undo.attributes("data-tip")).toContain("Holiday 2019");

    await undo.trigger("click");
    await flushPromises();
    expect(apiClient.post).not.toHaveBeenCalled();
    expect(w.find('[aria-live="assertive"]').text()).toContain("Can't undo");
    // The undo stack is untouched - nothing was optimistically reversed.
    expect(store.undoStacks.sess1).toHaveLength(1);
  });

  it("shows the next card's thumbnails at once after a decision", async () => {
    let thumbnailReads = 0;
    apiClient.post.mockImplementation((url, body) => {
      if (url !== "/pictures/thumbnails") return Promise.resolve({ data: {} });
      thumbnailReads += 1;
      // Only the first read ever answers.
      if (thumbnailReads > 1) return new Promise(() => {});
      return Promise.resolve({
        data: Object.fromEntries(
          body.ids.map((id) => [id, { thumbnail: `/pictures/thumbnails/${id}.webp?v=r` }]),
        ),
      });
    });
    const store = useReviewSessionsStore();
    seed(store, {
      items: [
        binaryItem({ id: 1, picture_id: 10 }),
        binaryItem({
          id: 2,
          picture_id: 20,
          neighbors: [
            { picture_id: 21, has: true },
            { picture_id: 22, has: false },
          ],
        }),
        binaryItem({ id: 3, picture_id: 30, neighbors: [{ picture_id: 31, has: true }] }),
      ],
      loading: false,
      error: null,
    });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await flushPromises();

    await w.find(".rs-decide-btn--yes").trigger("click");
    await nextTick();

    expect(w.findAll(".rs-thumb-img").map((img) => img.attributes("src"))).toEqual([
      "http://backend.test/pictures/thumbnails/21.webp?v=r",
      "http://backend.test/pictures/thumbnails/22.webp?v=r",
    ]);
  });

  it("keeps the plain thumbnail URLs when the batch read fails", async () => {
    apiClient.post.mockRejectedValue(new Error("thumbnail batch failed"));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1 })], loading: false, error: null });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await flushPromises();
    expect(w.findAll(".rs-thumb-img").map((img) => img.attributes("src"))).toEqual([
      "http://backend.test/pictures/thumbnails/11.webp",
      "http://backend.test/pictures/thumbnails/12.webp",
      "http://backend.test/pictures/thumbnails/13.webp",
    ]);
    warn.mockRestore();
  });

  it("asks for no thumbnail of a missing twin", async () => {
    const store = useReviewSessionsStore();
    seed(store, {
      items: [pairItem({ id: 2, twin_picture_id: null, twin_ext: null })],
      loading: false,
      error: null,
    });
    mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await flushPromises();
    expect(apiClient.post).toHaveBeenCalledTimes(1);
    expect(apiClient.post.mock.calls[0][1]).toEqual({ ids: [20] });
  });

  it("renders store.error (the 423 that previously had no renderer)", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1 })], loading: false, error: null });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    expect(w.find(".rs-error-bar").exists()).toBe(false);

    store.error = "Request failed with status code 423";
    await nextTick();
    const bar = w.find(".rs-error-bar");
    expect(bar.exists()).toBe(true);
    expect(bar.text()).toContain("423");

    await bar.find(".rs-error-dismiss").trigger("click");
    await nextTick();
    expect(w.find(".rs-error-bar").exists()).toBe(false);
  });

  it("surfaces progress.locked so a shrinking review explains itself", async () => {
    const store = useReviewSessionsStore();
    const lockedSession = {
      ...session,
      progress: { done: 1, pending: 2, locked: 4 },
    };
    store.sessions = [lockedSession];
    store.view = { type: "session", id: "sess1" };
    store.queues = { sess1: { items: [binaryItem({ id: 1 })], loading: false, error: null } };
    const w = mount(ReviewSessionView, {
      props: { session: lockedSession },
      global: globalOpts,
    });
    await nextTick();
    const chip = w.find(".rs-session-locked");
    expect(chip.exists()).toBe(true);
    expect(chip.text()).toContain("4 frozen");
    expect(chip.attributes("data-tip")).toContain("held out of this review");
  });

  it("shows no locked chip when progress.locked is 0", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1 })], loading: false, error: null });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();
    expect(w.find(".rs-session-locked").exists()).toBe(false);
  });

  it("shows the completion state when the queue empties", async () => {
    const store = useReviewSessionsStore();
    seed(store, { items: [binaryItem({ id: 1 })], loading: false, error: null });
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await nextTick();

    store.queues = { sess1: { items: [], loading: false, error: null } };
    await flushPromises();
    await nextTick();

    expect(w.find(".rs-card").exists()).toBe(false);
    expect(w.find(".rs-state--done").exists()).toBe(true);
  });

  // The finish button is "End review…" with the question skipped: decisions
  // were made, so it keeps them and files the receipt; with none (all
  // skipped, an empty scan) it ends with no receipt, as the menus do.
  async function finishWith(done) {
    const store = useReviewSessionsStore();
    seed(store, { items: [], loading: false, error: null });
    store.sessions = [{ ...session, progress: { done } }];
    const archive = vi.spyOn(store, "archiveSession").mockResolvedValue();
    const abort = vi.spyOn(store, "abortSession").mockResolvedValue();
    const w = mount(ReviewSessionView, { props: { session }, global: globalOpts });
    await flushPromises();
    const btn = w.find(".rs-state-btn--archive");
    expect(btn.text()).toContain("End review");
    await btn.trigger("click");
    return { archive, abort };
  }

  it("End review on the finished queue keeps the decisions and files the receipt", async () => {
    const { archive, abort } = await finishWith(2);
    expect(archive).toHaveBeenCalledWith("sess1");
    expect(abort).not.toHaveBeenCalled();
  });

  it("End review with nothing decided ends the review with no receipt", async () => {
    const { archive, abort } = await finishWith(0);
    expect(abort).toHaveBeenCalledWith("sess1");
    expect(archive).not.toHaveBeenCalled();
  });
});
