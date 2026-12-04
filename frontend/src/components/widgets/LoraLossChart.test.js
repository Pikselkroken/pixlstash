import { describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import LoraLossChart from "./LoraLossChart.vue";

const flagged = (step) => ({ step, loss: null, non_finite: true });

// Each marker's tooltip text, rendered in place.
const stubs = {
  Tooltip: { props: ["text"], template: "<span>{{ text }}</span>" },
  "v-icon": true,
};

describe("the loss chart", () => {
  it("marks a step whose loss was not finite instead of plotting it", () => {
    const wrapper = mount(LoraLossChart, {
      props: {
        compact: true,
        curve: [
          { step: 1, loss: 0.9 },
          flagged(2),
          { step: 3, loss: 0.6 },
          flagged(4),
          flagged(5),
        ],
      },
      global: { stubs },
    });
    const markers = wrapper.findAll(".lora-loss-nonfinite");
    expect(markers.map((m) => m.text())).toEqual([
      "Loss not finite at step 2",
      "Loss not finite at steps 4 to 5",
    ]);
    // Step 2 of steps 1 to 5 sits a quarter of the way across.
    expect(markers[0].element.style.left).toContain("0.25");
    // Two points are plotted, not five: a missing loss is not drawn as 0.
    expect(wrapper.find("figcaption").text()).toBe(
      "Training loss from 0.900 at step 1 to 0.600 at step 3 over 2 recorded points. " +
        "Loss not finite at 3 steps, the first at step 2.",
    );
  });

  it("tells its caller since which step the newest loss has not been finite", () => {
    const since = (curve) =>
      mount(LoraLossChart, { props: { curve }, global: { stubs } }).vm
        .nonFiniteSince;
    expect(since([{ step: 1, loss: 0.9 }, flagged(2), flagged(3)])).toBe(2);
    // Of two stretches, the newest is the one still going.
    expect(since([flagged(1), { step: 2, loss: 0.6 }, flagged(3)])).toBe(3);
    // A run that came back to a finite loss has not diverged.
    expect(
      since([{ step: 1, loss: 0.9 }, flagged(2), { step: 3, loss: 0.6 }]),
    ).toBe(null);
  });

  it("lets a keyboard or screen reader reach a step whose loss was not finite", async () => {
    const wrapper = mount(LoraLossChart, {
      props: {
        curve: [{ step: 1, loss: 0.9 }, flagged(2), { step: 3, loss: 0.6 }],
      },
      // The real tip, unopened, so the attributes it sets on the marker show.
      global: { stubs: { "v-icon": true, "v-tooltip": true } },
    });
    const marker = wrapper.find(".lora-loss-nonfinite");
    expect(marker.attributes("tabindex")).toBe("0");
    expect(marker.attributes("role")).toBe("img");
    expect(marker.attributes("aria-label")).toBe("Loss not finite at step 2");
    await wrapper.find(".lora-loss-table-toggle").trigger("click");
    // The tip says what the label says; described as well, it is read twice.
    expect(marker.attributes("aria-describedby")).toBeUndefined();
    const rows = wrapper
      .findAll(".lora-loss-table tbody tr")
      .map((r) => r.findAll("td").map((c) => c.text()));
    expect(rows).toEqual([
      ["1", "0.900"],
      ["2", "Not finite"],
      ["3", "0.600"],
    ]);
  });

  it("says the loss was not finite when too few points are left to chart", () => {
    const wrapper = mount(LoraLossChart, {
      props: { compact: true, curve: [{ step: 1, loss: 0.9 }, flagged(2)] },
      global: { stubs },
    });
    expect(wrapper.find(".lora-loss-empty").text()).toBe(
      "Not enough loss data to chart. Loss not finite at step 2.",
    );
  });

  it("leaves out a missing loss rather than charting it as 0", () => {
    const wrapper = mount(LoraLossChart, {
      props: {
        curve: [
          { step: 1, loss: 0.9 },
          { step: 2, loss: null },
          { step: 3, loss: 0.6 },
        ],
      },
      global: { stubs },
    });
    expect(wrapper.find("figcaption").text()).toBe(
      "Training loss from 0.900 at step 1 to 0.600 at step 3 over 2 recorded points.",
    );
  });
});
