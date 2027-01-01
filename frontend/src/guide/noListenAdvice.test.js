// PixlStash works only with a ComfyUI on this computer (#5396), so nothing the
// owner reads may suggest starting ComfyUI with --listen. The one place that
// names it is the listening warning, which says to restart ComfyUI without it.

import { describe, it, expect } from "vitest";
import { readdirSync, readFileSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const SRC = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const ALLOWED = ["components/settings/ComfyuiExposureNotice.vue"];

function sources(dir) {
  const out = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === "node_modules") continue;
    const path = join(dir, entry.name);
    if (entry.isDirectory()) out.push(...sources(path));
    else if (/\.(vue|js)$/.test(entry.name) && !entry.name.endsWith(".test.js")) {
      out.push(path);
    }
  }
  return out;
}

describe("no --listen advice", () => {
  it("only the listening warning mentions --listen", () => {
    const files = sources(SRC);
    expect(files.some((f) => f.endsWith("guide/catalogue.js"))).toBe(true);
    const offenders = files
      .map((f) => relative(SRC, f).split("\\").join("/"))
      .filter((rel) => !ALLOWED.includes(rel))
      .filter((rel) => readFileSync(resolve(SRC, rel), "utf8").includes("--listen"));
    expect(offenders).toEqual([]);
  });
});
