import { describe, expect, it } from "vitest";

import {
  fitFromPreflight,
  operationById,
  operationMenu,
  sheetFit,
} from "./workflowOperations";

const model = (family, base = "") => [
  { kind: "unet", base_model_family: family, base_model: base },
];
const card = (id, fields = {}) => ({
  id,
  name: id,
  type: "txt2img",
  models: model("qwen"),
  ...fields,
});

const sheet = operationById("character_sheet");
const object = operationById("object_sheet");
const inpaint = operationById("inpaint");
const detailer = operationById("face_detailer");

describe("which workflows fit an operation", () => {
  it("lets a sheet draw on a known engine, or from a reference with one that keeps the person", () => {
    expect(sheet.whyNot(card("a"))).toBe("");
    expect(sheet.whyNot(card("b", { models: model("sdxl") }))).toBe(
      "Model not supported",
    );
    expect(sheet.whyNot(card("c", { reference_inputs: 1 }))).toBe("");
    expect(
      sheet.whyNot(card("d", { reference_inputs: 1, models: model("krea2") })),
    ).toBe("Model can't keep the person");
    expect(sheet.whyNot(card("e", { type: "video" }))).toBe("Makes a video");
  });

  it("counts FLUX.2 only as Klein", () => {
    expect(sheet.whyNot(card("k", { models: model("flux2", "FLUX.2 Klein 9B") }))).toBe("");
    expect(sheet.whyNot(card("d", { models: model("flux2", "FLUX.2 dev") }))).toBe(
      "Model not supported",
    );
  });

  it("keeps MOSS-Image and layout sheets off the object sheet", () => {
    expect(object.whyNot(card("a"))).toBe("");
    expect(object.whyNot(card("m", { models: model("moss_image") }))).toBe(
      "Draws people only",
    );
    expect(object.whyNot(card("r", { reference_inputs: 1 }))).toBe("Takes a picture");
  });

  it("lists only Image to Image workflows on the Image to Image menu", () => {
    const img2img = operationById("img2img");
    expect(img2img.whyNot(card("e", { type: "img2img" }))).toBe("");
    expect(img2img.whyNot(card("t"))).toBe("No picture input");
    expect(img2img.whyNot(card("i", { type: "inpaint" }))).toBe(
      "Not image to image",
    );
  });

  it("lets only inpaint workflows inpaint", () => {
    expect(inpaint.whyNot(card("i", { type: "inpaint" }))).toBe("");
    expect(inpaint.whyNot(card("t"))).toBe("No picture input");
    expect(inpaint.whyNot(card("o", { type: "outpaint" }))).toBe("Not inpaint");
  });

  it("lets only face detailers detail faces", () => {
    expect(detailer.whyNot(card("d", { type: "detailer" }))).toBe("");
    expect(detailer.whyNot(card("i", { type: "inpaint" }))).toBe(
      "Not a face detailer",
    );
    expect(detailer.whyNot(card("t"))).toBe("No picture input");
    // By its type, not its name.
    expect(
      detailer.whyNot(card("n", { type: "inpaint", name: "Face Detailer" })),
    ).toBe("Not a face detailer");
  });
});

describe("what an operation's menu lists", () => {
  const cards = [
    card("mine-1", { type: "inpaint" }),
    card("Z built", { type: "inpaint", built_in: true }),
    card("A built", { type: "inpaint", built_in: true }),
    card("mine-2", { type: "inpaint" }),
    card("unticked", { type: "inpaint" }),
    card("not-inpaint"),
  ];
  const ids = (menu) => menu.map((c) => c.id);

  it("lists PixlStash's own by name, then the owner's in their order", () => {
    const choice = { listed: ["mine-2", "mine-1", "gone", "not-inpaint"], off: [] };
    expect(ids(operationMenu(inpaint, cards, choice))).toEqual([
      "A built",
      "Z built",
      "mine-2",
      "mine-1",
    ]);
  });

  it("leaves out PixlStash's own that are switched off", () => {
    const choice = { listed: [], off: ["A built"] };
    expect(ids(operationMenu(inpaint, cards, choice))).toEqual(["Z built"]);
  });

  it("starts on the default, and ignores a default it does not list", () => {
    expect(
      ids(operationMenu(inpaint, cards, { listed: ["mine-1"], default_id: "mine-1" })),
    ).toEqual(["mine-1", "A built", "Z built"]);
    expect(
      ids(operationMenu(inpaint, cards, { listed: [], default_id: "unticked" })),
    ).toEqual(["A built", "Z built"]);
  });

  it("starts an object sheet on MiniMax H3 Image with no default", () => {
    const sheets = [
      card("Flux", { built_in: true, models: model("flux2", "Klein") }),
      card("MiniMax", { built_in: true, models: model("minimax_h3_image") }),
    ];
    expect(ids(operationMenu(object, sheets, null))).toEqual(["MiniMax", "Flux"]);
    expect(
      ids(operationMenu(object, sheets, { listed: [], default_id: "Flux" })),
    ).toEqual(["Flux", "MiniMax"]);
  });
});

describe("a row's fit, from its check", () => {
  const answer = (...codes) => ({
    groups: [{ reasons: codes.map((code) => ({ code })) }],
  });

  it("fits with no reasons, and ignores an empty picture input unless told not to", () => {
    expect(fitFromPreflight(answer()).fits).toBe(true);
    expect(fitFromPreflight(answer("picture_input_unfilled")).fits).toBe(true);
    const text = fitFromPreflight(answer("picture_input_unfilled"), {
      pictureInput: false,
    });
    expect(text.fits).toBe(false);
    expect(text.checked).toBe(true);
  });

  it("names a missing model, and says nothing is known when ComfyUI is down", () => {
    expect(fitFromPreflight(answer("missing_models")).text).toBe("Missing model");
    const down = fitFromPreflight(answer("comfyui_unreachable"));
    expect(down).toMatchObject({ fits: false, checked: false, text: "Not checked" });
  });

  it("lists the models it can download only when models are all that is wrong", () => {
    const models = (...list) => ({
      code: "missing_models",
      models: list,
    });
    const only = fitFromPreflight({
      groups: [
        {
          reasons: [
            models(
              { file: "unet/a.safetensors", downloadable: true },
              { file: "b.safetensors", downloadable: false },
            ),
            { code: "models_downloading", models: [{ file: "c.safetensors" }] },
          ],
        },
      ],
    });
    expect(only).toMatchObject({ fits: false, text: "Missing model" });
    expect(only.download).toEqual(["unet/a.safetensors"]);
    const none = fitFromPreflight({
      groups: [{ reasons: [models({ file: "b.safetensors" })] }],
    });
    expect(none.download).toEqual([]);
    const nodes = fitFromPreflight({
      groups: [
        {
          reasons: [
            models({ file: "a.safetensors", downloadable: true }),
            { code: "missing_nodes" },
          ],
        },
      ],
    });
    expect(nodes.download).toBeUndefined();
    expect(fitFromPreflight(answer()).download).toBeUndefined();
  });

  it("asks a sheet for a size and, from a reference, an input and a prompt", () => {
    const sized = { defaults: [{ input_name: "width" }] };
    expect(sheetFit({ defaults: [] }, answer(), false).text).toBe("No picture size");
    expect(sheetFit(sized, answer(), false)).toBeNull();
    expect(sheetFit(sized, answer(), true).text).toBe("No picture input");
    const ready = {
      groups: [
        { reasons: [], picture_inputs: [{ mode: "selection" }], prompt: { positive_settable: true } },
      ],
    };
    expect(sheetFit(sized, ready, true)).toBeNull();
  });
});
