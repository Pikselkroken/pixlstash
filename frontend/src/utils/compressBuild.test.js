// @vitest-environment node
import { mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { gunzipSync } from "node:zlib";
import { afterEach, beforeEach, expect, it } from "vitest";
import { build, resolveConfig } from "vite";
import compressBuild from "../../compressBuild.js";

let root;
beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), "compress-build-"));
});
afterEach(() => rmSync(root, { recursive: true, force: true }));

it("writes a gzip copy of each script and style sheet, and of nothing else", async () => {
  writeFileSync(
    join(root, "index.html"),
    '<script type="module" src="./main.js"></script>',
  );
  writeFileSync(
    join(root, "main.js"),
    'import "./main.css";\nimport("./later.js").then((m) => m.default());\n',
  );
  writeFileSync(join(root, "later.js"), 'export default () => alert("later");\n');
  writeFileSync(join(root, "main.css"), "body { color: red }\n");

  await build({
    root,
    configFile: false,
    logLevel: "silent",
    plugins: [compressBuild()],
  });

  const dist = join(root, "dist");
  const files = readdirSync(dist, { recursive: true });
  const packed = files.filter((name) => /\.(js|css)$/.test(name)).sort();
  // The entry script, the script loaded later, and the style sheet.
  expect(packed).toHaveLength(3);
  expect(files.filter((name) => name.endsWith(".gz")).sort()).toEqual(
    packed.map((name) => `${name}.gz`),
  );
  for (const name of packed) {
    expect(gunzipSync(readFileSync(join(dist, `${name}.gz`)))).toEqual(
      readFileSync(join(dist, name)),
    );
  }
});

it("is part of the app's own build", async () => {
  const { plugins } = await resolveConfig({ logLevel: "silent" }, "build");
  expect(plugins.map((plugin) => plugin.name)).toContain(compressBuild().name);
});
