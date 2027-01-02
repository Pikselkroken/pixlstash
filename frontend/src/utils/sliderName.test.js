import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import { createVuetify } from "vuetify";
import * as vuetifyComponents from "vuetify/components";
import { defineComponent, ref } from "vue";
import { vSliderName } from "./sliderName";
import SettingsSliderRow from "../components/settings/SettingsSliderRow.vue";

const SRC = dirname(dirname(fileURLToPath(import.meta.url)));

// The REAL `VSlider`: the question is where Vuetify puts the attributes, and a
// stub would answer it however the stub was written.
const vuetify = createVuetify({ components: vuetifyComponents });

const thumbOf = (wrapper) => wrapper.find('[role="slider"]');

describe("vSliderName", () => {
  it("names the thumb, not the wrapper Vuetify gives the attributes to", async () => {
    const name = ref("Thumbnail size: Small");
    const wrapper = mount(
      defineComponent({
        directives: { sliderName: vSliderName },
        setup: () => ({ name }),
        template: `<v-slider v-slider-name="name" :model-value="1" :max="4" />`,
      }),
      { global: { plugins: [vuetify] } },
    );
    expect(thumbOf(wrapper).attributes("aria-label")).toBe(
      "Thumbnail size: Small",
    );

    // A name that follows a value follows it.
    name.value = "Thumbnail size: Large";
    await wrapper.vm.$nextTick();
    expect(thumbOf(wrapper).attributes("aria-label")).toBe(
      "Thumbnail size: Large",
    );
  });

  it("names the Settings slider row from its aria-label", () => {
    const wrapper = mount(SettingsSliderRow, {
      props: { modelValue: 32, min: 20, max: 64, ariaLabel: "Sidebar thumbnails" },
      global: { plugins: [vuetify] },
    });
    expect(thumbOf(wrapper).attributes("aria-label")).toBe("Sidebar thumbnails");
  });
});

function vueFiles(dir = SRC) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return vueFiles(path);
    return entry.name.endsWith(".vue") ? [path] : [];
  });
}

// An `aria-label` on a `v-slider` lands on the wrapper and names nothing a
// screen reader stops on, so every slider goes through the directive.
it("every v-slider carries v-slider-name", () => {
  const count = (text, re) => (text.match(re) ?? []).length;
  const missing = vueFiles().flatMap((path) => {
    const text = readFileSync(path, "utf8");
    const sliders = count(text, /<v-slider(?=[\s>])/g);
    const named = count(text, /(?<=\s)v-slider-name=/g);
    return sliders === named ? [] : [relative(SRC, path)];
  });
  expect(missing).toEqual([]);
});
