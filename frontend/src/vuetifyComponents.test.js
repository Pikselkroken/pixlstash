// Vue looks a tag up by its name at run time when the component's script does
// not import it. A name that is not registered becomes a plain element without
// look or behaviour, and only development builds log a warning. So the compiled
// templates are compared with the registered list.

import { describe, it, expect } from "vitest";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { capitalize, camelize } from "vue";
import { parse, compileScript, compileTemplate } from "@vue/compiler-sfc";
import * as registered from "./vuetifyComponents.js";

// vitest runs from the frontend/ package root.
const SRC = join(process.cwd(), "src");

const LOOKUP = /_resolve(Component|Directive)\("([^"]+)"/g;

/** What one template looks up by name: `[kind, name]`, kind as in LOOKUP. */
function lookups(path) {
  const { descriptor } = parse(readFileSync(path, "utf8"), { filename: path });
  if (!descriptor.template) return [];
  const { code, errors } = compileTemplate({
    source: descriptor.template.content,
    filename: path,
    id: path,
    compilerOptions: {
      // Without the script's bindings every imported tag counts as looked up.
      bindingMetadata: descriptor.scriptSetup
        ? compileScript(descriptor, { id: path }).bindings
        : undefined,
      inline: true,
      prefixIdentifiers: true,
    },
  });
  expect(errors, path).toEqual([]);
  return [...code.matchAll(LOOKUP)].map(([, kind, name]) => [kind, name]);
}

describe("Vuetify components registered for every template", () => {
  const used = readdirSync(SRC, { recursive: true })
    .filter((file) => file.endsWith(".vue"))
    .flatMap((file) =>
      lookups(join(SRC, file)).map(([kind, name]) => ({ file, kind, name })),
    );

  it("are the ones the templates use without an import, and no others", () => {
    const vuetify = used
      .filter(({ kind }) => kind === "Component")
      .map(({ name }) => capitalize(camelize(name)))
      .filter((name) => /^V[A-Z]/.test(name));

    expect([...new Set(vuetify)].sort()).toEqual(
      Object.keys(registered).sort(),
    );
  });

  it("need no registered directive beside them", () => {
    expect(used.filter(({ kind }) => kind === "Directive")).toEqual([]);
  });
});
