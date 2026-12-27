// @vitest-environment node
import { beforeAll, describe, expect, it } from "vitest";
import { preprocessCSS, resolveConfig } from "vite";

// Through the app's own vite config, so this also fails if the plugin is not
// in it.
let config;
beforeAll(async () => {
  config = await resolveConfig({ logLevel: "silent" }, "build");
});
const run = async (css) =>
  (await preprocessCSS(css, "/a.css", config)).code.replace(/\s+/g, " ").trim();

describe("the Reduced motion setting in CSS", () => {
  it("copies a reduce rule behind the attribute and keeps the original", async () => {
    expect(
      await run("@media (prefers-reduced-motion: reduce) { .a, .b::before { x: y } }"),
    ).toBe(
      "@media (prefers-reduced-motion: reduce) { .a, .b::before { x: y } } " +
        ":where(html[data-reduced-motion]) .a, :where(html[data-reduced-motion]) .b::before { x: y }",
    );
  });

  it("turns a no-preference rule off while the attribute is there", async () => {
    expect(
      await run("@media (prefers-reduced-motion: no-preference) { .a { x: y } }"),
    ).toBe(
      "@media (prefers-reduced-motion: no-preference) { :where(html:not([data-reduced-motion])) .a { x: y } }",
    );
  });

  it("leaves other media queries alone", async () => {
    const css = "@media (max-width: 600px) { .a { x: y } }";
    expect(await run(css)).toBe(css);
  });

  it("refuses a form it cannot copy, instead of skipping it", async () => {
    await expect(
      run("@media screen and (prefers-reduced-motion: reduce) { .a { x: y } }"),
    ).rejects.toThrow("on its own");
  });
});

