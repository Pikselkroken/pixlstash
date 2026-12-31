// The Train dialog's Vast.ai quote (#4581): one machine, its time, the whole
// run's cost and the limit; or what stands in the way.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const { quoteVast } = vi.hoisted(() => ({ quoteVast: vi.fn() }));
vi.mock("../../api/trainingComputers", async (importOriginal) => ({
  ...(await importOriginal()),
  quoteVast,
}));

import RentedQuote from "./RentedQuote.vue";
import { useTrainingComputerStore } from "../../stores/useTrainingComputerStore";

const RUN = { subject: "person", effort: "standard", picture_count: 30 };

const PICK = {
  offer_id: 2,
  gpu_name: "RTX 4090",
  country: "DE",
  place: "Somewhere, DE",
  vram_mb: 24564,
  seconds: 3900,
  cost_usd: 0.7412,
  storage_usd_per_day: 0.02,
  retrieval_days: 7,
  reliability: 0.996,
  dph_total: 0.6,
  basis: "rough",
  profile_label: "8-bit model",
  parts: { start: 600, download: 50, train: 3200, collect: 4 },
};

function setVast(vast) {
  useTrainingComputerStore().listing = { default: "vastai", this: {}, vast };
}

async function mountQuote() {
  const wrapper = mount(RentedQuote, {
    props: { run: RUN },
    global: { stubs: { "v-icon": true } },
  });
  await vi.advanceTimersByTimeAsync(700);
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.useFakeTimers();
  setActivePinia(createPinia());
  quoteVast.mockReset();
});

afterEach(() => vi.useRealTimers());

describe("RentedQuote", () => {
  it("shows the one machine, its time, its whole-run cost and the limit", async () => {
    setVast({ connected: true, countries: ["DE"], limit_usd: 5 });
    quoteVast.mockResolvedValue({
      recommendation: PICK,
      reason: null,
      preference: "balanced",
      limit_usd: 5,
      offers_found: 12,
    });
    const wrapper = await mountQuote();
    expect(quoteVast).toHaveBeenCalledWith(RUN);
    const card = wrapper.find("[data-testid='tld-rented-pick']");
    expect(card.text()).toContain("RTX 4090 in Germany");
    expect(card.text()).toContain("~1 h 5 min");
    expect(wrapper.find("[data-testid='tld-rented-cost']").text()).toBe("~$0.74");
    // The limit, and what it fixes on this machine at $0.60 an hour.
    expect(wrapper.find("[data-testid='tld-rented-limit']").text()).toBe(
      "$5.00 · stops after ~8 h 20 min",
    );
    expect(wrapper.text()).toContain("up to 7 days");
    expect(wrapper.text()).toContain("rough");
    expect(card.text()).toContain("reliability 99.6%");
  });

  it("leaves out a reliability the offer does not carry", async () => {
    setVast({ connected: true, countries: ["DE"], limit_usd: 5 });
    const { reliability, ...bare } = PICK;
    quoteVast.mockResolvedValue({ recommendation: bare, reason: null, limit_usd: 5 });
    const card = (await mountQuote()).find("[data-testid='tld-rented-pick']");
    expect(reliability).toBe(0.996);
    expect(card.text()).not.toContain("NaN");
    expect(card.text()).not.toContain("reliability");
  });

  it("with a time limit, shows the most it can cost on this machine", async () => {
    setVast({ connected: true, countries: ["DE"], limit_usd: 5 });
    quoteVast.mockResolvedValue({
      recommendation: PICK,
      reason: null,
      limit_usd: 5,
      limit_kind: "time",
      max_run_hours: 8,
    });
    const wrapper = await mountQuote();
    expect(wrapper.find("[data-testid='tld-rented-limit']").text()).toBe(
      "8 h · at most ~$4.80",
    );
  });

  it("says why nothing fits and offers Retry, never a wider search", async () => {
    setVast({ connected: true, countries: ["DE"], limit_usd: 0.5 });
    quoteVast.mockResolvedValue({
      recommendation: null,
      reason: "The cheapest machine would cost about $0.74, over your $0.50 limit.",
      limit_usd: 0.5,
    });
    const wrapper = await mountQuote();
    expect(wrapper.find("[data-testid='tld-rented-reason']").text()).toContain(
      "over your $0.50 limit",
    );
    expect(wrapper.text()).toContain("Retry");
    expect(quoteVast).toHaveBeenCalledTimes(1);
  });

  it("drops the last answer while it asks again on new terms", async () => {
    setVast({ connected: true, countries: ["DE"], limit_usd: 0.5 });
    quoteVast.mockResolvedValueOnce({
      recommendation: null,
      reason: "The cheapest machine would cost about $0.74, over your $0.50 limit.",
      limit_usd: 0.5,
    });
    const wrapper = await mountQuote();
    expect(wrapper.text()).toContain("over your $0.50 limit");
    quoteVast.mockReturnValueOnce(new Promise(() => {}));
    useTrainingComputerStore().listing.vast.limit_usd = 5;
    await vi.advanceTimersByTimeAsync(700);
    await flushPromises();
    expect(wrapper.text()).not.toContain("over your $0.50 limit");
    expect(wrapper.text()).toContain("Asking Vast.ai for a machine");
  });

  it("asks again when the limit turns from cost to time", async () => {
    setVast({
      connected: true,
      countries: ["DE"],
      limit_usd: 5,
      limit_kind: "cost",
      max_run_hours: 4,
    });
    await mountQuote();
    const asked = quoteVast.mock.calls.length;
    useTrainingComputerStore().listing.vast.limit_kind = "time";
    await vi.advanceTimersByTimeAsync(700);
    await flushPromises();
    expect(quoteVast.mock.calls.length).toBe(asked + 1);
  });

  it("asks to connect before quoting, and asks nothing of Vast.ai", async () => {
    setVast({ connected: false, countries: [], limit_usd: 5 });
    const wrapper = await mountQuote();
    expect(wrapper.text()).toContain("Connect Vast.ai");
    expect(quoteVast).not.toHaveBeenCalled();
  });

  it("asks for places before quoting", async () => {
    setVast({ connected: true, countries: [], limit_usd: 5 });
    const wrapper = await mountQuote();
    expect(wrapper.text()).toContain("Choose where the machine may be");
    expect(quoteVast).not.toHaveBeenCalled();
  });
});
