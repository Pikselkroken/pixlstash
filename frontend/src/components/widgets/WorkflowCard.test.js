// The uniform workflow card (v1.12 Workflows & Recipes, F0).
//
// jsdom has no layout, so "the content cannot grow the card" is pinned in two
// halves: the stylesheet's own sum, resolved against the shipped token values,
// and the mounted card's structure, which must not change with what it holds
// (0 or 5 LoRAs, long names). Together they say the meta block is fixed, the
// four rows are fixed, and a row clips.
//
// The CARD's total height is deliberately not fixed any more: the cover is a
// 6:5 box at every column width and at every picture count, so cards still
// line up - that is what the old fixed height was really protecting. What
// changes inside it is the tracks, one arrangement per count, so the cell
// ratios are asserted three times rather than once.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { generatedMark } from "../../utils/modelShelf";
import { createPinia, setActivePinia } from "pinia";

// ⓘ carries *Show all N pictures* (F7), so the card now reaches the filter
// store and the router through it.
const push = vi.fn();
vi.mock("vue-router", () => ({
  useRouter: () => ({ push }),
  useRoute: () => ({ name: "workflows", query: {} }),
}));

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  const stubs = vuetifyComponentStubs();
  const VMenu = {
    name: "VMenu",
    template: `<div><slot name="activator" :props="{}" /><slot /></div>`,
  };
  return new Proxy(stubs, {
    get: (target, prop) => (prop === "VMenu" ? VMenu : target[prop]),
  });
});

import WorkflowCard from "./WorkflowCard.vue";
import { coverCellRatio } from "../../utils/workflowCard";

const read = (rel) =>
  readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");

const LONG = "a-checkpoint-name-that-is-far-too-long-for-any-card-column_v12";

// One `covers` entry, which is an object since #1465: the URL, plus the stored
// face-weighted rectangle where the picture has one. Most cases here are about
// the arrangement rather than the crop, so the rectangle is opt-in and those
// covers exercise the fallback path.
const cover = (url, crop = {}) => ({ url, ...crop });

// A cover WITH a rectangle: an 832×1216 generation's 384×561 bitmap whose
// square sits at y 120, which a top anchor would cut through.
const CROPPED = {
  thumbnail_width: 384,
  thumbnail_height: 561,
  square_crop_x: 0,
  square_crop_y: 120,
  square_crop_side: 384,
};

const BARE = {
  id: "w0",
  name: "Outpaint to 16:9",
  models: [{ name: "flux1-fill-dev", kind: "checkpoint" }],
  loras: [],
  type: "outpaint",
  picture_count: 22,
  rating: 3.4,
  covers: [cover("/a.webp"), cover("/b.webp"), cover("/c.webp")],
};

// A card whose whole content is a stored editor-format workflow file (#1466):
// no variant, so no recipe to read models off, and no pictures to cover it.
const FILE_ONLY = {
  id: "w9",
  name: "z image",
  models: [
    {
      // `title` is deliberately nothing like the filename's derived name:
      // `deriveModelName("z_image_bf16.safetensors")` is "Z Image Bf16", and
      // both would give the same initials, so an initials assertion alone
      // cannot tell which of the two the mark used.
      name: "z_image_bf16.safetensors",
      title: "Borrowed Light",
      icon: null,
      base_model: null,
      base_model_folded: null,
      kind: "unet",
    },
  ],
  loras: [],
  imported: true,
  picture_count: 0,
  covers: [],
  variant_count: 0,
};

// The same card on a model the shelf holds a chosen picture for.
const FILE_ONLY_WITH_ICON = {
  ...FILE_ONLY,
  id: "w11",
  models: [{ ...FILE_ONLY.models[0], icon: "a".repeat(64) }],
};

// The same card on a file the recovery could read nothing out of.
const UNREAD = { ...FILE_ONLY, id: "w10", models: [] };

// And one where the recovery found a LoRA but missed the loader beside it:
// `models` is empty while `loras` is not, so "non-empty" cannot stand in for
// "read".
const HALF_READ = {
  ...FILE_ONLY,
  id: "w12",
  models: [],
  loras: [{ name: "add_detail.safetensors" }],
};

const CROWDED = {
  ...BARE,
  id: "w5",
  name: `${LONG} ${LONG}`,
  models: [{ name: LONG, kind: "checkpoint" }],
  loras: Array.from({ length: 5 }, (_, i) => ({ name: `${LONG}-${i}` })),
  imported: true,
};

beforeEach(() => {
  setActivePinia(createPinia());
  push.mockClear();
});

enableAutoUnmount(afterEach);

function mountCard(card, props = {}) {
  return mount(WorkflowCard, {
    props: { card, ...props },
    global: { stubs: { Tooltip: true } },
  });
}

/**
 * Token name → px, from the shipped token sheet and the card's local ones.
 * A rem token, bare or snapped with `round(Nrem, Mpx)`, is read at Medium,
 * the 16px root, where the snap changes nothing.
 */
function tokens() {
  const values = {};
  const sources =
    read("../../styles/design-tokens.css") + read("./WorkflowCard.vue");
  for (const [, name, n, unit] of sources.matchAll(
    /(--[\w-]+):\s*(?:round\()?(\d*\.?\d+)(px|rem)(?:,\s*\d+px\))?;/g,
  )) {
    values[name] = unit === "rem" ? Number(n) * 16 : Number(n);
  }
  return values;
}

/** The card's stylesheets, the shared one first, comments stripped. */
const styleBlock = () =>
  (
    read("./cardCover.css") +
    read("./WorkflowCard.vue").split("<style scoped>")[1]
  ).replace(/\/\*[\s\S]*?\*\//g, "");

/** A rule's selectors, a selector list split into its members. */
const selectorsOf = (block) =>
  block
    .split("{")[0]
    .split(",")
    .map((s) => s.trim());

/** Every selector in the card's stylesheet that matches `pattern`. */
function selectorsMatching(pattern) {
  return styleBlock()
    .split("}")
    .flatMap(selectorsOf)
    .filter((selector) => pattern.test(selector));
}

/** The declarations of one rule in the card's stylesheet. */
function rule(selector) {
  const css = styleBlock();
  const body = css
    .split("}")
    .find((r) => selectorsOf(r).includes(selector))
    ?.split("{")[1];
  expect(body, selector).toBeTruthy();
  return Object.fromEntries(
    body
      .split(";")
      .map((d) => d.split(":").map((s) => s.trim()))
      .filter(([k, v]) => k && v),
  );
}

/**
 * The cell shapes one cover arrangement produces, as width ÷ height.
 *
 * The cover is a 6:5 box at every count, so a column track worth `c` of the
 * columns' total and `r` of the rows' total is `c·W` wide by `r·(5/6)W` tall.
 * With two rows the first cell spans both of them - the mosaic's big cell - and
 * the second column holds one cell per row.
 */
function cellRatios(count) {
  const cover = rule(".wf-card__cover");
  const tracks = rule(`.wf-card__cover--${count}`);
  const [w, h] = cover["aspect-ratio"].split("/").map(Number);
  const coverH = h / w; // the cover's height as a fraction of its width
  const fr = (key) => tracks[key].split(" ").map((n) => parseFloat(n));
  const cols = fr("grid-template-columns");
  const rows = fr("grid-template-rows");
  const sum = (list) => list.reduce((total, one) => total + one, 0);
  const shape = (col, rowSpan) =>
    cols[col] / sum(cols) / ((rowSpan / sum(rows)) * coverH);

  if (rows.length === 1) return cols.map((_, col) => shape(col, sum(rows)));
  return [shape(0, sum(rows)), ...rows.map((row) => shape(1, row))];
}

/** Resolve `var(--x)`, `calc(var(--a) + var(--b))` or `1px` to a number. */
function px(value, t = tokens()) {
  const expr = value
    .replace(/^calc\((.*)\)$/, "$1")
    .replace(/var\((--[\w-]+)\)/g, (_, name) => {
      expect(t[name], name).toBeDefined();
      return t[name];
    })
    .replace(/(\d+)px/g, "$1");
  expect(expr).toMatch(/^[\d\s+×*]+$/);
  return expr.split("+").reduce((sum, term) => sum + Number(term.trim()), 0);
}

describe("WorkflowCard height", () => {
  it("adds the meta block up to exactly --wf-meta-h", () => {
    const t = tokens();
    const card = rule(".wf-card");
    const cover = rule(".wf-card__cover");
    const meta = rule(".wf-card__meta");

    expect(card["box-sizing"]).toBe("border-box");
    expect(card.overflow).toBe("hidden");
    expect(cover.flex).toBe("none");
    expect(meta.flex).toBe("none");

    const rows = meta["grid-template-rows"].trim().split(/\s+/);
    expect(rows).toHaveLength(4);
    const total =
      2 * px(meta.padding) +
      rows.reduce((sum, track) => sum + px(track, t), 0) +
      3 * px(meta["row-gap"]);
    expect(t["--wf-meta-h"]).toBe(142);
    expect(total).toBe(t["--wf-meta-h"]);
  });

  // The defect this replaces: a flat `height` on the cover against a fluid
  // card width, so the cells stretched from 1.2:1 at the 240px column floor
  // to 1.8:1 by 360px. A ratio holds at every width instead.
  it("sizes the cover by ratio, not by a pixel height", () => {
    const cover = rule(".wf-card__cover");

    expect(cover.height).toBeUndefined();
    expect(cover["aspect-ratio"]).toBe("6 / 5");
  });

  // The cover is 6:5 at every count and only the tracks inside it change, so
  // what each arrangement is worth is the shape of the cells it produces. One
  // assertion per count, because there are three arrangements now: a cell that
  // is never drawn without a picture in it means the tracks follow the strip
  // (#1456).
  it.each([
    ["1", [1.2]],
    ["2", [0.6, 0.6]],
    ["3", [0.8, 0.8, 0.8]],
  ])("gives %s picture(s) cells of %s (width ÷ height)", (count, expected) => {
    expect(cellRatios(count)).toEqual(
      expected.map((r) => expect.closeTo(r, 5)),
    );
  });

  // `coverCellRatio` is what the CROP is computed from (#1465), and it is a
  // hand-copy of the arithmetic above living in a different file. Nothing else
  // ties the two together: change a track here and the cells change shape while
  // the crop goes on framing them as the old one, which renders perfectly and
  // is simply cut in the wrong place. Derived from the stylesheet on one side
  // and read from the map on the other, so only agreement passes.
  it.each(["1", "2", "3"])(
    "crops %s picture(s) to the ratio the tracks actually produce",
    (count) => {
      for (const ratio of cellRatios(count)) {
        expect(coverCellRatio(Number(count))).toBeCloseTo(ratio, 5);
      }
    },
  );

  it("spans the big cell over both rows only where there are two rows", () => {
    // The row span is what makes the three-picture mosaic a mosaic: without it
    // the three cells auto-place as (1,1), (1,2), (2,1) and a whole track row
    // is empty. The ratios above cannot see that - they read the tracks, not
    // the placement - so the declaration itself is asserted here, and the
    // ABSENCE of it anywhere that would reach the other two arrangements.
    expect(
      rule(".wf-card__cover--3 .wf-card__pic:first-child")["grid-row"],
    ).toBe("1 / 3");
    for (const selector of selectorsMatching(/\.wf-card__pic:first-child$/)) {
      expect(selector, "spans a cover that has one row").toBe(
        ".wf-card__cover--3 .wf-card__pic:first-child",
      );
    }
  });

  it("fits the strip's worst case in the narrowest card row", () => {
    // The grid's 240px column floor is the narrowest card: its own 1px border
    // and the meta padding come off it. The worst case is STRIP_SLOTS worth of
    // marks, the hairline and "+N" (~20px, "+12" at --text-2xs) - and
    // `overflow: hidden` clips the LAST item, which is the "+N", so it has to
    // fit outright. A mark with a "×N" (~28px for "×16" in its pill) costs two
    // slots, so every mix of plain and counted marks is checked.
    const t = tokens();
    const slots = Number(
      read("./WorkflowCard.vue").match(/STRIP_SLOTS = (\d+)/)[1],
    );
    const floor = Number(
      read("../views/WorkflowsView.vue").match(/COLUMN_MIN = (\d+)/)[1],
    );
    const row = floor - 2 * 1 - 2 * px(rule(".wf-card__meta").padding, t);
    const gap = px(rule(".wf-card__strip").gap, t);
    const countGap = px(rule(".wf-card__mark").gap, t);
    const hairline = px(rule(".wf-card__rule").width, t);
    for (let counted = 0; 2 * counted <= slots; counted++) {
      // Every mark drawn, counted ones included: each is one `<li>` holding a
      // tile, and a counted one also its pill, inside its own `countGap`. The
      // strip's items are these, the hairline and "+N", so `allMarks + 1`
      // strip gaps.
      const allMarks = slots - counted;
      const worst =
        allMarks * t["--wf-mark"] +
        counted * (countGap + 28) +
        hairline +
        20 +
        (allMarks + 1) * gap;
      expect(worst, `${counted} counted`).toBeLessThanOrEqual(row);
    }
  });

  it("keeps row 4 clear of the ⓘ button", () => {
    // ⓘ is a --control-h-sm square inset --space-3 from the card's bottom-right.
    // Row 4 sits in the same band (meta padding = the inset, row height = the
    // button), so the only thing between them is row 4's right padding.
    const info = rule(".wf-card__info");
    const meta = rule(".wf-card__meta");
    const facts = rule(".wf-card__row--facts");
    const buttonSize = tokens()["--control-h-sm"];

    expect(px(info.bottom)).toBe(px(meta.padding));
    const infoLeftEdge = px(info.right) + buttonSize;
    const rowContentEnd = px(meta.padding) + px(facts["padding-right"]);
    expect(rowContentEnd).toBeGreaterThan(infoLeftEdge);
  });

  it("keeps every row on one line but the name, which gets two", () => {
    // Rows do not clip themselves (that would cut ▸'s focus ring); the name
    // and each ChipRow do.
    expect(rule(".wf-card__row")["white-space"]).toBe("nowrap");
    const nameRow = rule(".wf-card__row--name");
    expect(nameRow["white-space"]).toBe("normal");
    // A one-line name sits on the top line, level with its two-line neighbours.
    expect(nameRow["align-items"]).toBe("flex-start");
    const name = rule(".wf-card__name");
    expect(name.display).toBe("-webkit-box");
    expect(name["-webkit-box-orient"]).toBe("vertical");
    expect(name["-webkit-line-clamp"]).toBe("2");
    expect(name.overflow).toBe("hidden");
    // A name with no spaces breaks rather than running off the card.
    expect(name["overflow-wrap"]).toBe("anywhere");
    // Two lines fill the row exactly, so a one-line name still reserves two.
    expect(name["line-height"]).toBe("calc(var(--wf-name-h) / 2)");
    const tracks = rule(".wf-card__meta")["grid-template-rows"].split(/\s+/);
    expect(tracks[0]).toBe("var(--wf-name-h)");
  });

  it("gives the cover a fixed box its content cannot grow", () => {
    const cover = rule(".wf-card__cover");
    expect(cover["box-sizing"]).toBe("border-box");
    expect(cover.overflow).toBe("hidden");
    expect(rule(".wf-card__cover--empty").height).toBeUndefined();
  });
});

describe("WorkflowCard", () => {
  it.each([
    ["no LoRAs", BARE],
    ["five LoRAs and long names", CROWDED],
  ])("renders the same four rows with %s", (_, card) => {
    const wrapper = mountCard(card);
    const rows = wrapper.findAll(".wf-card__meta > .wf-card__row");
    expect(rows).toHaveLength(4);
    expect(rows[3].classes()).toContain("wf-card__row--facts");
    expect(wrapper.find(".wf-card__meta").element.children).toHaveLength(4);
    // Nothing outside the cover and the meta block takes height: ⓘ is absolute.
    expect(wrapper.findAll(".wf-card > .wf-card__cover")).toHaveLength(1);
  });

  it("draws the base model and every LoRA as marks, base first", () => {
    // Row 2 is the strip (#1485): the base model's mark, the hairline, then
    // one mark per LoRA.
    const strip = mountCard({
      ...CROWDED,
      loras: CROWDED.loras.slice(2),
    }).find(".wf-card__strip");
    const items = strip.findAll("li");
    expect(items.map((li) => li.classes()[0])).toEqual([
      "wf-card__mark",
      "wf-card__rule",
      ...Array(3).fill("wf-card__mark"),
    ]);
    for (const item of items.filter((li) =>
      li.classes().includes("wf-card__mark"),
    )) {
      expect(item.find(".mmark").exists()).toBe(true);
    }
    // A fact is not a model: no glyph, and no fill either.
    const facts = mountCard(CROWDED).find(".wf-card__row--facts");
    for (const chip of facts.findAll(".chip-row > .chip-row__chip")) {
      expect(chip.classes()).toContain("chip-row__chip--fact");
    }
  });

  it("puts each model's file string in its mark's tooltip", () => {
    const tips = mountCard({
      ...BARE,
      loras: [{ name: "add detail xl", quant: "bf16" }],
    })
      .findAll(".wf-card__strip .wf-card__mark > tooltip-stub")
      .map((tip) => tip.attributes("text"));
    expect(tips).toEqual(["flux1-fill-dev", "add detail xl · BF16"]);
  });

  it("puts the hairline after the base model only when LoRAs follow it", () => {
    expect(mountCard(BARE).find(".wf-card__rule").exists()).toBe(false);
    const rule = mountCard({
      ...BARE,
      loras: [{ name: "detail" }],
    }).find(".wf-card__rule");
    // The mark's text is its initials and the version tab's digits.
    const mark = generatedMark({ filename: "flux1-fill-dev" });
    expect(rule.element.previousElementSibling.textContent).toBe(
      mark.initials + mark.version,
    );
  });

  it.each([
    [3, 4, 0],
    [4, 4, 1],
    [12, 4, 9],
  ])(
    "draws a card with %i LoRAs as %i marks and a +%i",
    (count, marks, more) => {
      const wrapper = mountCard({
        ...BARE,
        loras: Array.from({ length: count }, (_, i) => ({
          name: `lora-${i}`,
        })),
      });
      expect(wrapper.findAll(".wf-card__strip .wf-card__mark")).toHaveLength(
        marks,
      );
      const plus = wrapper.find(".wf-card__mark-more");
      expect(plus.exists() ? plus.text() : "+0").toBe(`+${more}`);
      // The count beside the name is the whole list, not what fitted.
      expect(wrapper.find(".wf-card__lora-count").text()).toBe(
        `${count} LoRAs`,
      );
    },
  );

  it("draws one mark and a ×N for a LoRA loaded several times", () => {
    const loras = [
      ...Array(8).fill({ name: "lightning", filename: "lightning.safetensors" }),
      ...Array(8).fill({ name: "angles", filename: "angles.safetensors" }),
      { name: "angles", filename: "angles_fp8.safetensors" },
    ];
    const wrapper = mountCard({ ...BARE, loras });
    const marks = wrapper.findAll(".wf-card__strip .wf-card__mark");
    // The base model, then each LoRA once, as far as the strip goes.
    expect(marks).toHaveLength(2);
    expect(
      marks.map((mark) => mark.find(".wf-card__mark-count").exists()),
    ).toEqual([false, true]);
    expect(marks[1].find(".wf-card__mark-count").text()).toBe("×8");
    // Two slots per counted mark: base 1 + 2 leaves one, too few for the
    // angles' ×8, so the "+9" is its eight loaders and the FP8 build: one
    // name, but a file of its own.
    expect(wrapper.find(".wf-card__mark-more").text()).toBe("+9");
    // Row 3 still counts loaders, which the strip now adds up to.
    expect(wrapper.find(".wf-card__lora-count").text()).toBe("17 LoRAs");
  });

  it("gives look-alike marks a second line of letters", () => {
    // Each set below would draw one tile several times: the initials are the
    // name's first two words, the tab its first number, the colour its base
    // model. The tab stays.
    const tiles = (card) =>
      mountCard(card)
        .findAll(".wf-card__strip .wf-card__mark .mmark")
        .map((mark) => [
          mark.findAll(".mmark-initials > span").map((line) => line.text()),
          mark.find(".mmark-version").exists(),
        ]);
    const qwen = { base_model_folded: "Qwen-Image-Edit", quant: "bf16" };
    expect(
      tiles({
        ...BARE,
        models: [
          {
            ...qwen,
            name: "qwen image edit 2511",
            kind: "unet",
            filename: "qwen_image_edit_2511_bf16.safetensors",
          },
        ],
        loras: [
          ...Array(8).fill({
            ...qwen,
            name: "Qwen Image Edit 2511 Lightning 4steps V1.0",
            filename: "Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.safetensors",
          }),
          {
            ...qwen,
            name: "qwen image edit 2511 multiple angles lora",
            filename: "qwen-image-edit-2511-multiple-angles-lora.safetensors",
          },
        ],
      }),
    ).toEqual([
      [["QI", "ED"], true],
      [["QI", "LI"], true],
      [["QI", "MA"], true],
    ]);
    const sdxl = { base_model_folded: "SDXL 1.0", kind: "checkpoint" };
    expect(
      tiles({
        ...BARE,
        models: [
          {
            ...sdxl,
            name: "sd xl base 1.0",
            title: "Stable Diffusion XL 1.0 Base",
            filename: "sd_xl_base_1.0.safetensors",
          },
          {
            ...sdxl,
            name: "sd xl refiner 1.0",
            title: "Stable Diffusion XL 1.0 Refiner",
            filename: "sd_xl_refiner_1.0.safetensors",
          },
        ],
      }),
    ).toEqual([
      [["SD", "BA"], true],
      [["SD", "RE"], true],
    ]);
    // A mark nothing else looks like keeps one line and its tab.
    expect(
      tiles({
        ...BARE,
        models: [{ ...sdxl, name: "sd xl base 1.0", title: "SDXL Base 1.0" }],
        loras: [{ name: "add detail xl 2" }],
      }),
    ).toEqual([
      [["SB"], true],
      [["AD"], true],
    ]);
  });

  it("draws the server's name for a known model, and letters only the rest", () => {
    // #1951: the SDXL base and refiner are SDXL over 1.0 with a BASE and a
    // REFI tab, sent with the slot. Two look-alikes the server named nothing
    // for still take a second line between themselves.
    const strip = mountCard({
      ...BARE,
      models: [
        {
          name: "sd xl base 1.0",
          kind: "checkpoint",
          base_model_folded: "SDXL 1.0",
          mark: ["SDXL", "1.0"],
          mark_tab: "BASE",
          mark_colors: ["#9d39ff", "#e80000"],
        },
        {
          name: "sd xl refiner 1.0",
          kind: "checkpoint",
          base_model_folded: "SDXL 1.0",
          mark: ["SDXL", "1.0"],
          mark_tab: "REFI",
          mark_colors: ["#9d39ff", "#e80000"],
        },
      ],
      loras: [{ name: "add detail one" }, { name: "add detail two" }],
    }).findAll(".wf-card__strip .wf-card__mark .mmark");
    const lines = (mark, part) =>
      mark.findAll(`${part} > span`).map((line) => line.text());
    expect(strip.map((mark) => lines(mark, ".mmark-name"))).toEqual([
      ["SDXL", "1.0"],
      ["SDXL", "1.0"],
      [],
      [],
    ]);
    expect(strip.slice(0, 2).map((mark) => mark.find(".mmark-version").text())).toEqual([
      "BASE",
      "REFI",
    ]);
    expect(strip.slice(2).map((mark) => lines(mark, ".mmark-initials"))).toEqual([
      ["AD", "ON"],
      ["AD", "TW"],
    ]);
  });

  it("counts every loader of a model the strip left off in its +N", () => {
    const wrapper = mountCard({
      ...BARE,
      loras: [
        ...Array.from({ length: 4 }, (_, i) => ({ name: `lora-${i}` })),
        ...Array(3).fill({ name: "repeated", filename: "repeated.safetensors" }),
      ],
    });
    expect(wrapper.findAll(".wf-card__strip .wf-card__mark")).toHaveLength(4);
    // lora-3, and the repeated file's three loaders.
    expect(wrapper.find(".wf-card__mark-more").text()).toBe("+4");
  });

  it("prints the base model's name once, beside the LoRA count", () => {
    const row = mountCard({
      ...BARE,
      models: [{ name: "juggernautXL v9", kind: "checkpoint", title: null }],
      loras: [{ name: "detail" }],
    }).findAll(".wf-card__meta > .wf-card__row")[2];
    expect(row.find(".wf-card__base").text()).toBe("juggernautXL v9");
    expect(row.find(".wf-card__lora-count").text()).toBe("1 LoRA");
  });

  it("names both base models of a two-loader workflow, once each", () => {
    // A Wan 2.2 high + low pair: a mark each, then the hairline, and row 3
    // reads them joined. Two loaders of one file are one model.
    const wrapper = mountCard({
      ...BARE,
      models: [
        { name: "wan2.2_high", title: "Wan 2.2 High", kind: "unet", quant: "fp8_e4m3" },
        { name: "wan2.2_low", title: "Wan 2.2 Low", kind: "unet", quant: "fp8_e4m3" },
        { name: "wan2.2_low", title: "Wan 2.2 Low", kind: "unet", quant: "fp8_e4m3" },
      ],
      loras: [{ name: "detail" }],
    });
    const items = wrapper.findAll(".wf-card__strip li");
    expect(items.map((li) => li.classes()[0])).toEqual([
      "wf-card__mark",
      "wf-card__mark",
      "wf-card__rule",
      "wf-card__mark",
    ]);
    expect(wrapper.find(".wf-card__base").text()).toBe(
      "Wan 2.2 High + Wan 2.2 Low",
    );
    // One precision, shared, printed once.
    expect(wrapper.find(".wf-card__quant").text()).toBe("FP8");
  });

  it("says No LoRAs rather than leaving the row blank", () => {
    expect(mountCard(BARE).find(".wf-card__lora-count").text()).toBe(
      "No LoRAs",
    );
  });

  it("carries the full chip list in its accessible name", () => {
    const name = mountCard(CROWDED).attributes("aria-label");
    for (let i = 0; i < 5; i++) {
      expect(name).toContain(`${LONG}-${i}, workflow LoRA`);
    }
    expect(name).toContain("rated 3.4 of 5");
  });

  it("does not claim no pictures while covers are still missing", () => {
    const wrapper = mountCard({ ...BARE, covers: [] });
    expect(wrapper.find(".wf-card__cover--empty").exists()).toBe(false);
  });

  // The defect this replaces: three cells were drawn whatever the card had and
  // only the <img> was conditional, so one picture sat beside two painted
  // `input-background` rectangles and the card read as one that had failed to
  // load rather than one showing everything it has (#1456).
  it.each([
    [1, [cover("/a.webp")]],
    [2, [cover("/a.webp"), cover("/b.webp")]],
    [3, [cover("/a.webp"), cover("/b.webp"), cover("/c.webp")]],
    [3, ["a", "b", "c", "d"].map((n) => cover(`/${n}.webp`))],
  ])("draws %i cell(s), each with a picture in it", (cells, covers) => {
    const wrapper = mountCard({ ...BARE, covers });
    const cover = wrapper.find(".wf-card__cover");

    expect(cover.findAll(".wf-card__pic")).toHaveLength(cells);
    // Not one cell more than there are images: an empty one is the bug.
    expect(cover.findAll(".wf-card__pic img")).toHaveLength(cells);
    expect(cover.classes()).toContain(`wf-card__cover--${cells}`);
  });

  // `picture_count` says there are pictures, so this is not the "No pictures
  // yet" cover; it must still be a box of the cover's own size rather than a
  // collapsed nothing, and it should hold the shape the pictures are about to
  // land in. One cell for every count would make a one-picture-wide card's
  // placeholder the whole 6:5 box, which is what the `--empty` cover looks
  // like and reads as "there is nothing here".
  it.each([
    [22, 3],
    [2, 2],
    [1, 1],
  ])(
    "draws a %i-picture card whose covers have not arrived as %i cell(s)",
    (pictureCount, cells) => {
      const cover = mountCard({
        ...BARE,
        covers: [],
        picture_count: pictureCount,
      }).find(".wf-card__cover");

      expect(cover.findAll(".wf-card__pic")).toHaveLength(cells);
      expect(cover.find(".wf-card__pic img").exists()).toBe(false);
      expect(cover.classes()).toContain(`wf-card__cover--${cells}`);
    },
  );

  it("does not count a cover entry it cannot show", () => {
    // An entry with no `url` has no picture behind it, and since the
    // arrangement is counted from this list it would otherwise buy itself a
    // cell — the empty cell #1456 removed.
    const strip = mountCard({
      ...BARE,
      covers: [cover("/a.webp"), null, {}, cover("")],
    }).find(".wf-card__cover");

    expect(strip.findAll(".wf-card__pic")).toHaveLength(1);
    expect(strip.classes()).toContain("wf-card__cover--1");
    expect(strip.find(".wf-card__pic img").attributes("src")).toContain(
      "/a.webp",
    );
  });

  // The server still applies a replacement made before #1850 and still marks
  // the covers made ahead of it; the card shows the model the workflow loads
  // now and says nothing about either (#1846, rule 9).
  it("puts no mark on a cover made before a model was replaced", () => {
    const wrapper = mountCard({
      ...BARE,
      model_fixes: [{ address: "4.ckpt_name", filename: "new.safetensors" }],
      covers: [cover("/new.webp"), { ...cover("/old.webp"), superseded: true }],
    });

    // A cell holds its picture and nothing over it.
    for (const cell of wrapper.findAll(".wf-card__pic")) {
      expect(cell.element.children).toHaveLength(1);
    }
    expect(wrapper.find(".wf-card__cover").text()).not.toMatch(/replaced/i);
    expect(wrapper.attributes("aria-label")).not.toMatch(/replaced/i);
  });

  it("shows no rating for an unrated workflow", () => {
    const wrapper = mountCard({ ...BARE, rating: 0 });
    expect(wrapper.find(".wf-card__badge--bottom").exists()).toBe(false);
    expect(wrapper.attributes("aria-label")).not.toContain("of 5");
  });

  it("puts ⓘ on every card as a real button outside the tab order", () => {
    const info = mountCard(BARE).find(".wf-card__info");
    expect(info.element.tagName).toBe("BUTTON");
    expect(info.attributes("tabindex")).toBe("-1");
    expect(info.attributes("aria-haspopup")).toBe("dialog");
  });

  it("keeps the cover for a card with no pictures and offers Run it…", async () => {
    const wrapper = mountCard({ ...BARE, covers: [], picture_count: 0 });
    const cover = wrapper.find(".wf-card__cover--empty");
    expect(cover.classes()).toContain("wf-card__cover");
    expect(cover.find(".wf-card__type").text()).toBe("outpaint");
    const run = cover.find("button");
    expect(run.text()).toContain("Run it…");
    expect(run.attributes("tabindex")).toBe("-1");
    await run.trigger("click");
    expect(wrapper.emitted("run")).toHaveLength(1);
  });

  // The custom thumbnail: a ComfyUI template's picture until the first run,
  // or the owner's, pinned over the pictures.
  it("shows an unpinned thumbnail only until the workflow has pictures", () => {
    const thumbnail = { url: "/model-icons/abc", pinned: false };
    const before = mountCard({
      ...BARE,
      covers: [],
      picture_count: 0,
      rating: 0,
      thumbnail,
    });
    const cells = before.findAll(".wf-card__pic img");
    expect(cells).toHaveLength(1);
    expect(cells[0].attributes("src")).toContain("/model-icons/abc");
    // No "0" badge on a workflow that has made nothing yet.
    expect(before.find(".wf-card__cover .wf-card__badge--end").exists()).toBe(
      false,
    );

    const after = mountCard({ ...BARE, thumbnail });
    const srcs = after.findAll(".wf-card__pic img").map((img) => img.attributes("src"));
    expect(srcs).toHaveLength(3);
    expect(srcs.join(" ")).not.toContain("/model-icons/");
  });

  it("shows a pinned thumbnail over the pictures, keeping their count", () => {
    const wrapper = mountCard({
      ...BARE,
      thumbnail: { url: "/model-icons/abc", pinned: true },
    });
    const cells = wrapper.findAll(".wf-card__pic");
    expect(cells).toHaveLength(1);
    expect(cells[0].find("img").attributes("src")).toContain("/model-icons/abc");
    // It is no library picture, so a right-click on it offers none.
    expect(cells[0].attributes("data-picture-id")).toBeUndefined();
    expect(wrapper.find(".wf-card__badge--end").text()).toContain("22");
  });

  it("hides every visible row from assistive tech", () => {
    // The card's own label already reads all four rows, including the marks
    // "+N" clipped; leaving them exposed reads the card out twice.
    const wrapper = mountCard(CROWDED);
    const visible = [
      ...wrapper.findAll(".chip-row"),
      ...wrapper.findAll(".wf-card__name"),
      ...wrapper.findAll(".wf-card__strip"),
      ...wrapper.findAll(".wf-card__base"),
      ...wrapper.findAll(".wf-card__none"),
    ];
    expect(visible.length).toBeGreaterThan(4);
    for (const node of visible) {
      expect(node.attributes("aria-hidden"), node.classes().join(" ")).toBe(
        "true",
      );
    }
  });

  // `base_model` and `base_model_folded` travel the wire so a model takes the
  // SAME colour on a card as on the shelf. Both were unobserved by this suite
  // until #1483 - every fixture left them null and nothing asserted a mark's
  // colour, so deleting either line from `markRow` kept it green. These
  // assert identity between renders rather than a literal colour, because the
  // token is `hsl()` and jsdom reports it back as `rgb()`.
  const colourOf = (models) =>
    mountCard({ ...FILE_ONLY, key: `w-${Math.random()}`, models })
      .find(".wf-card__strip .mmark-initials")
      .attributes("style");
  const CHECKPOINT = { kind: "checkpoint", title: "Borrowed Light" };

  it("colours a mark by the base model, not by the file name", () => {
    const one = colourOf([
      { ...CHECKPOINT, name: "a.safetensors", base_model_folded: "flux.1-dev" },
    ]);
    const other = colourOf([
      { ...CHECKPOINT, name: "b.safetensors", base_model_folded: "flux.1-dev" },
    ]);
    const different = colourOf([
      { ...CHECKPOINT, name: "a.safetensors", base_model_folded: "sdxl-1.0" },
    ]);
    // Same base model, different files: one colour.
    expect(one).toBe(other);
    // Same file, different base model: not that colour.
    expect(one).not.toBe(different);
  });

  it("prefers the folded spelling, so one model is one colour everywhere", () => {
    // Why BOTH fields travel rather than one: `baseModelKey` folds to the
    // canonical spelling first, and a card keying on the raw one would colour
    // the same model differently from the shelf.
    const folded = colourOf([
      {
        ...CHECKPOINT,
        name: "a.safetensors",
        base_model: "Flux.1 D",
        base_model_folded: "flux.1-dev",
      },
    ]);
    const rawOnly = colourOf([
      { ...CHECKPOINT, name: "a.safetensors", base_model: "Flux.1 D" },
    ]);
    expect(folded).not.toBe(rawOnly);
  });

  it("still reads the raw spelling when the shelf folded nothing", () => {
    // The `base_model` line of the mapping, on its own: a model the fold
    // table does not know still colours by its base model rather than by its
    // file name.
    const raw = colourOf([
      { ...CHECKPOINT, name: "a.safetensors", base_model: "Flux.1 D" },
    ]);
    const none = colourOf([{ ...CHECKPOINT, name: "a.safetensors" }]);
    expect(raw).not.toBe(none);
  });

  it("falls back to the file name when the shelf has no title for it", () => {
    // `filename` is the third line of the same mapping and had no observer
    // either: a model the shelf cannot name draws its initials off the file.
    const mark = mountCard({
      ...FILE_ONLY,
      key: "w-untitled",
      models: [
        { name: "quiet_river_v2.safetensors", kind: "checkpoint", title: null },
      ],
    }).find(".wf-card__strip .mmark-initials");
    expect(mark.text()).toBe(
      generatedMark({ filename: "quiet_river_v2.safetensors" }).initials,
    );
  });

  it("draws a card with no recipe the way it draws every other card", () => {
    // #1485 retired the cover marks #1466 put on this card: its models are on
    // the strip, and its empty cover holds the type and Run it… and nothing
    // else.
    const wrapper = mountCard(FILE_ONLY);
    const cover = wrapper.find(".wf-card__cover--empty");
    expect(cover.find(".mmark").exists()).toBe(false);
    expect(cover.find(".wf-card__empty-line").exists()).toBe(false);
    expect(cover.text()).toContain("Run it");
    const marks = wrapper.findAll(".wf-card__strip .wf-card__mark");
    expect(marks).toHaveLength(1);
    expect(marks[0].find(".mmark-initials").text()).toBe("BL");
    // The SHELF's name for it, as every other card's model row does (#1454).
    const base = wrapper.find(".wf-card__base");
    expect(base.text()).toBe("Borrowed Light");
    expect(base.text()).not.toContain("z_image_bf16");
  });

  it("leads the strip with the base model, however the file listed them", () => {
    // A real Z-Image graph lists its VAE and its text encoder before its UNET.
    // Accessory slots are named in ⓘ and nowhere on the card.
    const many = {
      ...FILE_ONLY,
      id: "w13",
      models: [
        { name: "ae.safetensors", kind: "vae" },
        { name: "qwen_3_4b.safetensors", kind: "clip" },
        { name: "controlnet.safetensors", kind: "controlnet" },
        {
          name: "z_image_bf16.safetensors",
          title: "Borrowed Light",
          kind: "unet",
        },
      ],
      loras: [{ name: "detail.safetensors" }],
    };
    const marks = mountCard(many).findAll(".wf-card__strip .wf-card__mark");
    expect(marks).toHaveLength(2);
    expect(marks[0].find(".mmark-initials").text()).toBe("BL");
  });

  it("draws the shelf's own picture for a model that has one", () => {
    // The whole point of carrying `icon` on the slot: without it every mark
    // on every card falls to initials and the field is decoration.
    const wrapper = mountCard(FILE_ONLY_WITH_ICON);
    const img = wrapper.find(".wf-card__strip .mmark-img");
    expect(img.exists()).toBe(true);
    expect(img.attributes("src")).toContain("a".repeat(64));
    expect(wrapper.find(".wf-card__strip .mmark-initials").exists()).toBe(
      false,
    );
  });

  it("will not say No checkpoint about a loader it could not read", () => {
    // The recovery found the LoRA and missed the base model beside it, so
    // `models` is empty on a card that plainly loads one.
    const wrapper = mountCard(HALF_READ);
    const rows = wrapper.findAll(".wf-card__meta > .wf-card__row");
    expect(rows[1].findAll(".wf-card__mark")).toHaveLength(1);
    expect(rows[2].text()).toContain("Base model not read");
    expect(rows[2].text()).toContain("1 LoRA");
    expect(wrapper.attributes("aria-label")).toContain("base model not read");
  });

  it("says a checkpoint it has no name for is missing, not absent", () => {
    // The loader is in the graph; its name was never recorded or was
    // forgotten with the shelf's copy. "No checkpoint" said the graph has
    // none, where the Workflow tab says the same state is missing.
    const wrapper = mountCard({
      ...BARE,
      models: [{ name: null, kind: "checkpoint" }],
    });
    expect(wrapper.findAll(".wf-card__row")[1].text()).toBe(
      "Checkpoint missing",
    );
    expect(wrapper.attributes("aria-label")).toContain("checkpoint missing");
  });

  it("says Checkpoint missing beside a strip of other models, too", () => {
    // The strip draws the LoRA, so the base-model half of row 3 is where the
    // missing checkpoint is said - not "No checkpoint", which is for a graph
    // with no base-model loader at all.
    const wrapper = mountCard({
      ...BARE,
      models: [{ name: null, kind: "checkpoint" }],
      loras: [{ name: "detail", kind: "lora" }],
    });
    expect(wrapper.findAll(".wf-card__row")[2].text()).toContain(
      "Checkpoint missing",
    );
  });

  it("still says No checkpoint for a graph that loads none", () => {
    const wrapper = mountCard({ ...BARE, models: [] });
    expect(wrapper.findAll(".wf-card__row")[1].text()).toBe("No checkpoint");
    expect(wrapper.attributes("aria-label")).not.toContain("missing");
  });

  it("keeps No pictures yet on a pictureless card that has a recipe", () => {
    // A card whose pictures were all binned is a different state from one
    // nothing has ever run.
    const wrapper = mountCard({ ...BARE, covers: [], picture_count: 0 });
    expect(wrapper.find(".wf-card__empty-line").text()).toBe("No pictures yet");
  });

  it("counts a video workflow's output in videos", () => {
    const empty = mountCard({ ...BARE, type: "video", covers: [], picture_count: 0 });
    expect(empty.find(".wf-card__empty-line").text()).toBe("No videos yet");
    expect(empty.attributes("aria-label")).toContain("0 videos");
    const one = mountCard({ ...BARE, type: "video", picture_count: 1 });
    expect(one.attributes("aria-label")).toContain("1 video,");
  });

  it("says a card's models were not read rather than that it has none", () => {
    const wrapper = mountCard(UNREAD);
    const rows = wrapper.findAll(".wf-card__meta > .wf-card__row");
    expect(rows[1].text()).toBe("Models not read");
    // Row 2 said it for both, so row 3 does not say it again.
    expect(rows[2].text()).toBe("");
    const label = wrapper.attributes("aria-label");
    expect(label).toContain("base model not read");
    expect(label).toContain("LoRAs not read");
  });

  it("says No checkpoint, not 'not read', on a recipe card with none", () => {
    // Only accessory slots: a VAE is loaded, so "No models" would be false.
    const rows = mountCard({
      ...BARE,
      models: [{ name: "ae", kind: "vae" }],
      loras: [],
    }).findAll(".wf-card__meta > .wf-card__row");
    expect(rows[1].text()).toBe("No checkpoint");
    expect(rows[2].text()).toBe("No LoRAs");
  });

  it("hides the pictureless cover's own words too", () => {
    const wrapper = mountCard({ ...BARE, covers: [], picture_count: 0 });
    expect(wrapper.find(".wf-card__type").attributes("aria-hidden")).toBe(
      "true",
    );
    expect(wrapper.find(".wf-card__empty-line").attributes("aria-hidden")).toBe(
      "true",
    );
  });

  it("puts the SHELF's name on the model chip, not the filename", () => {
    // The card's `name` row is generated from `title` server-side, so a chip
    // built from `name` reads `realvisxl.safetensors` under a row reading
    // `Krea 2` - one model, two names, on one card (#1416, #1454).
    const text = mountCard({
      ...BARE,
      name: "Krea 2: Outpaint",
      models: [
        { name: "realvisxl.safetensors", title: "Krea 2", kind: "checkpoint" },
      ],
    }).text();
    expect(text).toContain("Krea 2");
    expect(text).not.toContain("realvisxl.safetensors");
  });

  it("draws the precision beside the base model's name", () => {
    // The name has had the postfix taken off it server-side, so two quant
    // builds of one model are two cards reading one name - this is the whole
    // of what tells them apart.
    const row = mountCard({
      ...BARE,
      models: [{ name: "t5xxl", kind: "checkpoint", quant: "fp8_e4m3" }],
    }).findAll(".wf-card__meta > .wf-card__row")[2];
    expect(row.find(".wf-card__base").text()).toBe("t5xxl");
    expect(row.find(".wf-card__quant").text()).toBe("FP8");
  });

  it("draws no precision at all when nothing recorded one", () => {
    // Not an empty label and not `UNKNOWN`: a badge that is always there stops
    // meaning anything, and most models record no precision.
    const wrapper = mountCard({
      ...BARE,
      models: [{ name: "t5xxl", kind: "checkpoint", quant: null }],
    });
    expect(wrapper.find(".wf-card__quant").exists()).toBe(false);
  });

  it("speaks structural LoRA precision", () => {
    const card = mountCard({
      ...BARE,
      loras: [{ name: "Foxglove", quant: "fp8_e4m3" }],
    });
    expect(card.find("article").attributes("aria-label")).toContain(
      "LoRAs: Foxglove, FP8 E4M3, workflow LoRA",
    );
  });

  it("says the type short on the facts row", () => {
    const facts = mountCard({
      ...BARE,
      type: "txt2img",
      type_label: "Text to Image",
    }).find(".wf-card__row--facts");
    expect(facts.text()).toContain("T2I");
    expect(facts.text()).not.toContain("Text to Image");
  });

  it("speaks the precision, since every chip on the card is aria-hidden", () => {
    // The accessible name is the whole of what a screen reader gets off this
    // card, so a badge missing from it does not exist for that reader.
    const label = mountCard({
      ...BARE,
      models: [{ name: "t5xxl", kind: "checkpoint", quant: "fp8_e4m3" }],
    })
      .find("article")
      .attributes("aria-label");
    expect(label).toContain("checkpoint t5xxl FP8 E4M3");
  });

  it("puts the precision on every model the ⓘ popover lists", () => {
    const popover = mountCard({
      ...BARE,
      models: [
        { name: "flux1 dev", kind: "unet", quant: "q4_k_m" },
        { name: "ae", kind: "vae", quant: null },
      ],
      loras: [{ name: "detail", quant: "bf16" }],
    }).find('[data-testid="workflow-info-popover"]');
    // Per LINE, not over the whole panel's text: a chip on the wrong row, or
    // an empty chip on the row that records nothing, both satisfy a substring
    // search of the panel and neither is what this asserts.
    const lines = popover.findAll(".info-popover__line");
    expect(
      lines.map((line) => {
        const chip = line.find(".info-popover__chip");
        return chip.exists() ? chip.text() : null;
      }),
    ).toEqual(["Q4_K_M", null, "BF16"]);
  });

  it("lists every model, not just the checkpoint, in the ⓘ popover", () => {
    const text = mountCard({
      ...BARE,
      models: [
        { name: "flux1-dev", kind: "unet" },
        { name: "ae", kind: "vae" },
      ],
    })
      .find('[data-testid="workflow-info-popover"]')
      .text();
    expect(text).toContain("flux1-dev");
    expect(text).toContain("ae");
    expect(text).toContain("vae");
  });

  it("names a manual workflow and its source whole in the ⓘ popover", () => {
    // The facts row clips "from <name>" first, so ⓘ is where it reads whole.
    const manual = mountCard({ ...BARE, manual: true, from_name: "Portrait pass" })
      .find('[data-testid="info-manual"]');
    expect(manual.text()).toBe("Manual workflow, made from Portrait pass");
    expect(
      mountCard({ ...BARE, manual: false }).find('[data-testid="info-manual"]').exists(),
    ).toBe(false);
  });

  it("lists models and defaults in the ⓘ popover", () => {
    const popover = mountCard({
      ...CROWDED,
      defaults: [{ label: "Steps · CFG", value: "8 · 2.0" }],
      saved_recipe_count: 3,
    }).find('[data-testid="workflow-info-popover"]');
    const text = popover.text();
    expect(text).toContain("Found in 22 pictures");
    expect(text).toContain("in the workflow");
    expect(text).toContain("8 · 2.0");
    expect(text).toMatch(/Saved recipes\s*3/);
  });
});

// ── The covers are API-relative and an <img> does not use axios ───────────
//
// `GET /workflows` sends `/pictures/thumbnails/{id}.webp?v=…`, and the
// real route is under `/api/v1`. An `<img src>` never reaches the apiClient
// interceptor that prepends the prefix, so a card that used the payload
// verbatim asked the page origin for a path nothing serves — every cover on
// the Workflows grid broke at once. It shipped that way in F1a because the
// grid was only reachable by typing `/workflows-next`.
describe("cover thumbnail URLs", () => {
  it("prepends the API base, so the src is a route that exists", () => {
    const wrapper = mountCard({
      ...CROWDED,
      covers: [cover("/pictures/thumbnails/12.webp?v=3")],
    });

    const src = wrapper.find(".wf-card__pic img").attributes("src");
    expect(src).toContain("/api/v1/pictures/thumbnails/12.webp?v=3");
    // The bare payload path is what broke it; it must not be the whole src.
    expect(src).not.toMatch(/^\/pictures\//);
  });
});

// ── The cover crop follows the stored rectangle ──────────────────────────
//
// The card crops each cell around the face-weighted rectangle the library
// already computed for that picture (#1465), so a full-length figure keeps its
// face instead of being cut wherever the top anchor happened to land. The
// fallback below is the other half, and the one that would be a regression.
describe("the cover crop", () => {
  const imgStyle = (card) =>
    mountCard(card).find(".wf-card__pic img").attributes("style") ?? "";

  it("crops a single cover's 6:5 cell around the stored rectangle", () => {
    // 6:5 around a 384 square in a 384×561 bitmap is the full width and 320
    // tall, centred on the square at y 312 → the crop starts at 152 rather
    // than at 0. The img is sized and translated in percentages of the cell.
    const style = imgStyle({ ...BARE, covers: [cover("/a.webp", CROPPED)] });

    expect(style).toContain(`height: ${(561 / 320) * 100}%`);
    expect(style).toContain(`top: ${(-152 / 320) * 100}%`);
    expect(style).toContain("object-fit: cover");
  });

  it("crops the mosaic's cells to their own 4:5, not to the 6:5 box", () => {
    // Three pictures put every cell at 4:5, which keeps 480 of the 561 rows
    // and so moves the crop by 72 rather than 152. A card that cropped every
    // arrangement the same way would be wrong in two of the three.
    const style = imgStyle({
      ...BARE,
      covers: [
        cover("/a.webp", CROPPED),
        cover("/b.webp", CROPPED),
        cover("/c.webp", CROPPED),
      ],
    });

    expect(style).toContain(`height: ${(561 / 480) * 100}%`);
    expect(style).toContain(`top: ${(-72 / 480) * 100}%`);
  });

  it("leaves a cover with no rectangle to the stylesheet", () => {
    // `square_crop_x` is null until the picture has been processed, and those
    // covers have to look exactly as they did before this existed. An inline
    // width or top here would be a framing invented from a missing number.
    const style = imgStyle({ ...BARE, covers: [cover("/a.webp")] });

    expect(style).not.toContain("top:");
    expect(style).not.toContain("width:");
  });
});

// ── The fallback crop is top-anchored ────────────────────────────────────
//
// jsdom applies no scoped CSS, so this reads the SFC's own `<style>` text -
// the shape `Toolbar.test.js` uses to pin a bar recipe. Worth pinning because
// the defect is invisible to every other test: a centred crop renders, it
// just takes the heads off, and the two short cells are far wider than tall.
describe("the fallback crop", () => {
  const styleOf = async (path) => {
    const { readFileSync } = await import("node:fs");
    return readFileSync(`${process.cwd()}/${path}`, "utf8");
  };

  it("anchors to the top, as the picture grid's cropped tiles do", async () => {
    const source = await styleOf("src/components/widgets/WorkflowCard.vue");
    const block = source.slice(
      source.indexOf(".wf-card__pic img {"),
      source.indexOf("}", source.indexOf(".wf-card__pic img {")),
    );
    expect(block).toContain("object-fit: cover");
    expect(block).toContain("object-position: top center");
  });

  it("uses the same anchor the shipped grid does", async () => {
    // One convention, not two: if the grid's moves, this should move with it
    // rather than quietly becoming the odd one out.
    const grid = await styleOf("src/components/views/ImageGrid.css");
    expect(grid).toContain("object-position: top center");
  });

  // The CSS half of #1465's crop, which is load-bearing and was invisible to
  // every other test in this file: `coverCellStyle` emits percentages, and a
  // percentage only means the CELL if the cell is the containing block and the
  // img is taken out of flow. Delete `relative` and the img sizes against the
  // whole cover instead, so every cell crops wrongly; delete `absolute` and
  // the inline `left`/`top` are inert and the heads are still cut. Both render
  // perfectly either way, which is why they are pinned here.
  it("makes the cell the box the crop is computed against", () => {
    expect(rule(".wf-card__pic").position).toBe("relative");
    expect(rule(".wf-card__pic").overflow).toBe("hidden");
  });

  it("takes the cropped img out of flow so its offsets apply", () => {
    const img = rule(".wf-card__pic img");

    expect(img.position).toBe("absolute");
    expect(img.top).toBe("0");
    expect(img.left).toBe("0");
  });
});

// ── The selection mark is the card's own ─────────────────────────────────
//
// It used to be on the CELL each host wraps around this component, where it
// could never be seen: `.wf-card` paints an opaque `surface` across the whole
// cell, so the wash and the ring were drawn underneath the card. Nothing
// failed - the rule was valid, applied, and invisible - which is exactly why
// this is pinned on the painted class rather than on the host's markup.
describe("the selection mark", () => {
  it("marks the card itself, not something behind it", () => {
    expect(
      mountCard(BARE, { selected: true }).find(".wf-card").classes(),
    ).toContain("wf-card--selected");
    expect(mountCard(BARE).find(".wf-card").classes()).not.toContain(
      "wf-card--selected",
    );
  });

  it("wears the shell's wash and ring on one overlay", () => {
    const mark = rule(".wf-card--selected::after");

    expect(mark.background).toBe("var(--active-wash)");
    expect(mark["box-shadow"]).toBe("var(--selection-ring)");
  });

  // The whole point: an inset shadow paints over an element's background but
  // UNDER its children, and the cover's <img>s are children. On the card
  // itself the ring ran along the text rows and stopped dead at the
  // thumbnails. Only a layer above the content covers both.
  it("lies above the cover, so the mark crosses the thumbnails", () => {
    const mark = rule(".wf-card--selected::after");

    expect(mark.position).toBe("absolute");
    expect(mark.inset).toBe("0");
    expect(mark["z-index"]).toBe("var(--z-raised)");
    // Above the top-start badges, which share the rung: the mark is the
    // card's ::after, the last thing in it, so it wins on DOM order.
    expect(rule(".wf-card__start")["z-index"]).toBe("var(--z-raised)");
    // And it must not eat the clicks meant for the controls underneath.
    expect(mark["pointer-events"]).toBe("none");
  });

  // The reason the mark cannot live on an ancestor either, stated as a fact
  // about this file so that moving it back up fails here.
  it("paints an opaque background, which is why an ancestor cannot mark it", () => {
    expect(rule(".wf-card").background).toBe("rgb(var(--v-theme-surface))");
  });
});

describe("the ComfyUI badge", () => {
  const base = { id: "w", name: "Flux", picture_count: 2, covers: [] };
  const badge = (w) => w.find('[data-testid="wf-card-comfyui"]');

  it("marks a card that came from ComfyUI, named for assistive tech", () => {
    const wrapper = mountCard({ ...base, origin_category: "comfyui" });
    expect(badge(wrapper).exists()).toBe(true);
    expect(badge(wrapper).attributes("role")).toBe("img");
    expect(badge(wrapper).attributes("aria-label")).toBe("From ComfyUI");
    expect(badge(wrapper).find("svg").exists()).toBe(true);
    // The card's own name says it too, since the rows are aria-hidden.
    expect(wrapper.find("article").attributes("aria-label")).toContain(
      "from ComfyUI",
    );
  });

  it.each(["pictures", "own", undefined])(
    "leaves a %s card unmarked",
    (origin) => {
      const wrapper = mountCard({ ...base, origin_category: origin });
      expect(badge(wrapper).exists()).toBe(false);
      expect(wrapper.find("article").attributes("aria-label")).not.toContain(
        "ComfyUI",
      );
    },
  );

  it("sits top-start, the corner the cover's badges leave free", () => {
    const wrapper = mountCard({ ...base, origin_category: "comfyui" });
    expect(badge(wrapper).element.parentElement.className).toBe(
      "wf-card__start",
    );
    const start = rule(".wf-card__start");
    expect(start.position).toBe("absolute");
    expect(start.top).toBe("var(--space-3)");
    expect(start.left).toBe("var(--space-3)");
  });
});

// #1850: changes wait on a workflow until they are saved or discarded, and
// the card says so. Drawn from the card the grid already holds
// (`unsaved_changes`, a count), so it comes and goes with the grid's re-read.
describe("the Unsaved badge", () => {
  const base = { id: "w", name: "Flux", picture_count: 2, covers: [] };
  const badges = (w) => w.findAll('[data-testid="wf-card-unsaved"]');

  it.each([
    ["nothing waits", { unsaved_changes: 0 }],
    ["the payload predates the field", {}],
    ["the field is null", { unsaved_changes: null }],
  ])("is not drawn when %s", (_, fields) => {
    const wrapper = mountCard({ ...base, ...fields });
    expect(badges(wrapper)).toHaveLength(0);
    expect(wrapper.find("article").attributes("aria-label")).not.toContain(
      "unsaved",
    );
  });

  it.each([1, 3])("is one badge reading Unsaved when %i wait", (count) => {
    const wrapper = mountCard({ ...base, unsaved_changes: count });
    expect(badges(wrapper)).toHaveLength(1);
    const [badge] = badges(wrapper);
    expect(badge.text()).toBe("Unsaved");
    // The shipped cover badge, with the Workflow tab's teal dot before the
    // word: the same mark as the rows and the shelf it points at.
    expect(badge.classes()).toEqual([
      "wf-card__badge",
      "wf-card__badge--unsaved",
    ]);
    // Words a screen reader reaches, unlike the count and the rating.
    expect(badge.attributes("aria-hidden")).toBeUndefined();
  });

  it("is spoken in the card's name, straight after the workflow's", () => {
    const label = mountCard({ ...base, unsaved_changes: 3 })
      .find("article")
      .attributes("aria-label");
    expect(label).toMatch(/^Flux, unsaved changes, /);
  });

  it("is worn by a card with no pictures, too", () => {
    const wrapper = mountCard({ ...base, picture_count: 0, unsaved_changes: 1 });
    expect(wrapper.find(".wf-card__cover--empty").exists()).toBe(true);
    expect(badges(wrapper)).toHaveLength(1);
  });

  it("follows the ComfyUI mark, so that one never moves", () => {
    const start = mountCard({
      ...base,
      origin_category: "comfyui",
      unsaved_changes: 2,
    }).find(".wf-card__start");
    // The favourite heart leads the row (#1578); the two badges follow it.
    expect(
      [...start.element.children].slice(1).map((el) => el.dataset.testid),
    ).toEqual(["wf-card-comfyui", "wf-card-unsaved"]);
  });

  it("lays the top-start badges in a row rather than on one spot", () => {
    // The shared badge rule is `position: absolute`, so two of them in one
    // corner would be drawn on top of each other.
    expect(rule(".wf-card__start").display).toBe("flex");
    expect(rule(".wf-card__start").gap).toBe("var(--space-2)");
    expect(rule(".wf-card__start > .wf-card__badge").position).toBe("static");
    // A right-click on the badge still reaches the picture under it.
    expect(rule(".wf-card__start")["pointer-events"]).toBe("none");
  });
});

// #1839: the Run popup closes on submit, so the card is where a run that ended
// without a picture is still said to have.
describe("a run that ended without a picture", () => {
  const base = { id: "w", name: "Flux", manual: true, picture_count: 2, covers: [] };
  const chips = (w) => w.findComponent({ name: "ChipRow" }).props("items");

  it("is the first chip of the facts row, on the error wash", () => {
    const wrapper = mountCard(base, {
      runFailure: { message: "KSampler failed: RuntimeError boom", stopped: false },
    });
    const [first, second] = chips(wrapper);
    expect(first).toMatchObject({
      label: "Run failed",
      title: "KSampler failed: RuntimeError boom",
      error: true,
    });
    // Ahead of "Manual": the row clips to "+N" from the end.
    expect(second.label).toBe("Manual");
    expect(wrapper.find(".chip-row__chip--error").text()).toBe("Run failed");
    // The chips are aria-hidden, so the name is where it is spoken.
    expect(wrapper.find("article").attributes("aria-label")).toContain(
      "last run failed: KSampler failed: RuntimeError boom",
    );
  });

  it("says stopped, without the error hue, for a run somebody interrupted", () => {
    const wrapper = mountCard(base, {
      runFailure: { message: "Interrupted at KSampler", stopped: true },
    });
    expect(chips(wrapper)[0]).toMatchObject({ label: "Run stopped", error: false });
    expect(wrapper.find(".chip-row__chip--error").exists()).toBe(false);
    expect(wrapper.find("article").attributes("aria-label")).toContain(
      "last run stopped: Interrupted at KSampler",
    );
  });

  it("draws nothing for a workflow whose last run is not on record", () => {
    const wrapper = mountCard(base);
    expect(chips(wrapper).map((chip) => chip.label)).toEqual(["Manual"]);
    expect(wrapper.find("article").attributes("aria-label")).not.toContain(
      "last run",
    );
  });
});

// #2000: a workflow made from a ComfyUI template that PixlStash could not
// convert has no graph to run until ComfyUI has saved it.
describe("a draft", () => {
  beforeEach(() => setActivePinia(createPinia()));
  const draft = {
    id: "manual:abc",
    name: "Flux.1 Krea Dev",
    manual: true,
    draft: true,
    picture_count: 0,
    covers: [],
  };

  it("is hatched, says why it cannot run and offers Finish where Run would be", () => {
    const wrapper = mountCard(draft);
    const cover = wrapper.find('[data-testid="wf-card-draft"]');
    expect(cover.exists()).toBe(true);
    expect(cover.text()).toContain("Not runnable until ComfyUI has saved it");
    expect(wrapper.find('[data-testid="wf-card-finish"]').text()).toContain(
      "Finish in ComfyUI…",
    );
    expect(wrapper.text()).not.toContain("Run it…");
    expect(
      wrapper.findComponent({ name: "ChipRow" }).props("items")[0].label,
    ).toBe("Draft · from a template");
    expect(wrapper.find("article").attributes("aria-label")).toContain(
      "Draft · from a template",
    );
  });

  it("opens it in ComfyUI, the one way a draft is finished", async () => {
    const { useFilterStore } = await import("../../stores/useFilterStore");
    useFilterStore().comfyuiUrl = "http://127.0.0.1:8188";
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    try {
      const wrapper = mountCard(draft);
      await wrapper.find('[data-testid="wf-card-finish"]').trigger("click");
      expect(open).toHaveBeenCalledTimes(1);
      expect(open.mock.calls[0][0]).toContain("pixlstash_workflow=manual%3Aabc");
    } finally {
      open.mockRestore();
    }
  });

  it("is an ordinary card once it is not a draft", () => {
    const wrapper = mountCard({ ...draft, draft: false });
    expect(wrapper.find('[data-testid="wf-card-draft"]').exists()).toBe(false);
    expect(wrapper.text()).toContain("Run it…");
  });
});

// #1578: the heart, shown with its activator rendered (the stub above drops it).
const ActivatorTooltip = {
  template: '<span><slot name="activator" :props="{}" /></span>',
};
const mountFav = (card, props = {}) =>
  mount(WorkflowCard, {
    props: { card, ...props },
    global: { stubs: { Tooltip: ActivatorTooltip } },
  });
const heart = (w) => w.find('[data-testid="favourite-heart"]');

describe("the favourite heart (#1578)", () => {
  const base = { id: "w", name: "Flux", picture_count: 2, covers: [] };

  it("is filled when the workflow is a favourite, and outlined when not", () => {
    const on = mountFav(base, { favourite: true });
    expect(heart(on).attributes("aria-pressed")).toBe("true");
    expect(heart(on).text()).toBe("mdi-heart");
    expect(heart(on).classes()).not.toContain("fav-heart--off");

    const off = mountFav(base);
    expect(heart(off).attributes("aria-pressed")).toBe("false");
    expect(heart(off).text()).toBe("mdi-heart-outline");
    expect(heart(off).classes()).toContain("fav-heart--off");
  });

  it("leads the top-start row, on a card with no pictures too", () => {
    const empty = mountFav({ ...base, picture_count: 0 });
    const start = empty.find(".wf-card__start").element;
    expect(start.firstElementChild.contains(heart(empty).element)).toBe(true);
    expect(empty.find(".wf-card__cover--empty").exists()).toBe(true);
    expect(heart(empty).exists()).toBe(true);
  });

  it("is named in the card's accessible name only while it is one", () => {
    expect(mountFav(base, { favourite: true }).attributes("aria-label")).toContain(
      "Favourite",
    );
    expect(mountFav(base).attributes("aria-label")).not.toContain("Favourite");
  });

  it("asks the view to toggle the card, and does not bubble a click", async () => {
    const wrapper = mountFav(base);
    await heart(wrapper).trigger("click");
    expect(wrapper.emitted("toggle-favourite")).toHaveLength(1);
    expect(wrapper.emitted("run")).toBeUndefined();
  });

  it("the card carries the fav-host class the outline reveals on", () => {
    expect(mountFav(base).classes()).toContain("fav-host");
  });
});

// The workflow's GPU need is the fourth corner of the cover: the same pill as
// the picture count, in the bottom-left, on a cover with pictures and on an
// empty one (#GPU queue). Nothing is added to the meta block or facts row.
describe("the GPU need pill", () => {
  const vram = (over = {}) => ({
    need_mb: 9800,
    measured_runs: 12,
    exclusive: false,
    exclusive_source: null,
    exclusive_at: null,
    trend: "flat",
    peaks: [],
    ...over,
  });
  const pill = (w) => w.find('[data-testid="wf-card-need"]');

  it("shows the need, as GB, in the bottom-left of a cover with pictures", () => {
    const w = mountCard({ ...BARE, vram: vram() });
    expect(pill(w).exists()).toBe(true);
    expect(pill(w).text()).toContain("9.6 GB");
    // Inside the cover, so it is positioned against the cover's corner.
    expect(pill(w).element.parentElement.classList.contains("wf-card__cover")).toBe(true);
  });

  it("draws no pill while the need is unknown, rather than a label or zero", () => {
    const w = mountCard({ ...BARE, vram: vram({ need_mb: null, measured_runs: 0 }) });
    expect(pill(w).exists()).toBe(false);
    const empty = mountCard({
      ...BARE,
      picture_count: 0,
      covers: [],
      vram: vram({ need_mb: null, measured_runs: 0 }),
    });
    expect(empty.find(".wf-card__cover--empty").exists()).toBe(true);
    expect(pill(empty).exists()).toBe(false);
  });

  it("keeps the lock, with no figure, for an unmeasured workflow that runs alone", () => {
    const w = mountCard({
      ...BARE,
      vram: vram({ need_mb: null, measured_runs: 0, exclusive: true }),
    });
    expect(w.find('[data-testid="wf-card-need-lock"]').exists()).toBe(true);
    expect(pill(w).text()).not.toMatch(/GB|measured/i);
  });

  it("adds a lock inside the pill when the workflow runs alone", () => {
    const alone = mountCard({ ...BARE, vram: vram({ exclusive: true }) });
    expect(alone.find('[data-testid="wf-card-need-lock"]').exists()).toBe(true);
    const shared = mountCard({ ...BARE, vram: vram({ exclusive: false }) });
    expect(shared.find('[data-testid="wf-card-need-lock"]').exists()).toBe(false);
  });

  it("wears the same pill on an empty cover, in the same corner", () => {
    const w = mountCard({ ...BARE, picture_count: 0, covers: [], vram: vram() });
    expect(w.find(".wf-card__cover--empty").exists()).toBe(true);
    expect(pill(w).exists()).toBe(true);
    expect(pill(w).element.parentElement.classList.contains("wf-card__cover--empty")).toBe(true);
  });

  it("draws nothing for a card the server sent with no vram field", () => {
    const w = mountCard({ ...BARE });
    expect(pill(w).exists()).toBe(false);
  });
});

