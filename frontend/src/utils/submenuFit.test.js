import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { vSubmenuFit } from "./submenuFit";

const SRC = dirname(dirname(fileURLToPath(import.meta.url)));
const WINDOW_HEIGHT = 800;

/**
 * A row at `rowTop` (32px tall, 200-400 across) with a submenu of `height`
 * (190 wide) beside it, inside `host` when given.
 */
function place(rowTop, height, host = null) {
  const row = document.createElement("div");
  const sub = document.createElement("div");
  row.appendChild(sub);
  if (host) host.appendChild(row);
  row.getBoundingClientRect = () => ({ top: rowTop, bottom: rowTop + 32, left: 200, right: 400 });
  Object.defineProperty(sub, "offsetHeight", { value: height, configurable: true });
  Object.defineProperty(sub, "offsetWidth", { value: 190, configurable: true });
  vSubmenuFit.mounted(sub);
  return sub;
}

/** The declarations of the first rule for `selector` in `css`, comments dropped. */
function rule(css, selector) {
  const plain = css.replace(/\/\*[\s\S]*?\*\//g, "");
  const at = plain.search(new RegExp(`(^|\\n)${selector.replace(".", "\\.")}\\s*\\{`));
  expect(at).toBeGreaterThanOrEqual(0);
  const open = plain.indexOf("{", at);
  return plain.slice(open + 1, plain.indexOf("}", open));
}

describe("vSubmenuFit", () => {
  const original = window.innerHeight;
  beforeAll(() => {
    window.innerHeight = WINDOW_HEIGHT;
  });
  afterAll(() => {
    window.innerHeight = original;
  });

  it("hangs down from its row, on its right, when it fits below", () => {
    const sub = place(100, 300);
    expect(sub.style.top).toBe("100px");
    expect(sub.style.left).toBe("400px");
  });

  it("opens to the left of its row under .ctx-flip-sub", () => {
    const host = document.createElement("div");
    host.className = "ctx-flip-sub";
    expect(place(100, 300, host).style.left).toBe("10px");
  });

  it("opens upwards, its bottom level with its row's, when it does not fit below", () => {
    // Row 600-632: 300 down would end at 900; up, it spans 332-632.
    expect(place(600, 300).style.top).toBe("332px");
  });

  it("is pushed on screen from the top when it fits neither way", () => {
    // Row 400-432, 700 tall: down ends at 1100, up starts at -268.
    expect(place(400, 700).style.top).toBe("8px");
  });

  it("is placed against a transformed or contained ancestor, not the window", () => {
    // Vuetify's overlay content has `contain: layout`, so a fixed submenu in a
    // v-menu is placed against it.
    const host = document.createElement("div");
    host.style.contain = "layout";
    host.getBoundingClientRect = () => ({ top: 50, left: 120 });
    document.body.appendChild(host);
    const sub = place(100, 300, host);
    expect(sub.style.top).toBe("50px");
    expect(sub.style.left).toBe("280px");
    host.remove();
  });

  it("measures again on update", () => {
    const sub = place(600, 300);
    sub.style.top = "-999px";
    Object.defineProperty(sub, "offsetHeight", { value: 100 });
    vSubmenuFit.updated(sub);
    expect(sub.style.top).toBe("600px");
  });

  it("measures again on resize while open, and stops once unmounted", () => {
    const sub = place(100, 300);
    expect(sub.style.top).toBe("100px");
    window.innerHeight = 350;
    window.dispatchEvent(new Event("resize"));
    // Row 100-132, 300 tall: down ends at 400 > 342; up would start at -168.
    expect(sub.style.top).toBe("8px");
    vSubmenuFit.unmounted(sub);
    window.innerHeight = WINDOW_HEIGHT;
    window.dispatchEvent(new Event("resize"));
    expect(sub.style.top).toBe("8px");
  });
});

// On a window too short for a long menu (the grid's right-click menu, the
// selection menu) its last rows were out of reach. The menu now has the
// Filters menu's cap and scrolls; its submenus are fixed, so the scroll does
// not clip them.
describe("context-menu.css", () => {
  const css = readFileSync(join(SRC, "styles", "context-menu.css"), "utf8");

  it("caps .ctx-menu and scrolls it", () => {
    const menu = rule(css, ".ctx-menu");
    expect(menu).toMatch(/max-height:\s*min\(80vh,\s*760px\)/);
    expect(menu).toMatch(/overflow-y:\s*auto/);
  });

  it("keeps .ctx-submenu out of the menu's scroll", () => {
    const sub = rule(css, ".ctx-submenu");
    expect(sub).toMatch(/position:\s*fixed/);
    expect(sub).toMatch(/max-height:\s*min\(80vh,\s*760px\)/);
  });
});

function vueFiles(dir = SRC) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return vueFiles(path);
    return entry.name.endsWith(".vue") ? [path] : [];
  });
}

// Every `.ctx-submenu` hangs from its row, so one without the directive runs
// off the bottom of the window again.
it("every .ctx-submenu carries v-submenu-fit", () => {
  const count = (text, re) => (text.match(re) ?? []).length;
  const missing = vueFiles().flatMap((path) => {
    const text = readFileSync(path, "utf8");
    const submenus =
      count(text, /class="ctx-submenu(?![-\w])/g) +
      count(text, /class: "ctx-submenu"/g);
    const fitted =
      count(text, /(?<=\s)v-submenu-fit(?=[\s>])/g) +
      count(text, /\[\[vSubmenuFit\]\]/g);
    return submenus === fitted ? [] : [relative(SRC, path)];
  });
  expect(missing).toEqual([]);
});
