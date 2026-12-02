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
});
