/**
 * PostCSS plugin: the app's Reduced motion setting follows the same CSS rules
 * as the system's.
 *
 * A setting cannot turn a media query on. So every rule written for
 * `@media (prefers-reduced-motion: reduce)` is copied out of the query, behind
 * the attribute `utils/reducedMotion.js` puts on `<html>`, and a rule for
 * `no-preference` stops applying while that attribute is there. Components keep
 * writing the plain media query, exceptions included.
 *
 * `:where()` adds no specificity, so the copies win and lose exactly where the
 * originals do.
 */
const ON = ":where(html[data-reduced-motion])";
const OFF = ":where(html:not([data-reduced-motion]))";

const behind = (prefix, rule) => {
  rule.selectors = rule.selectors.map((selector) => `${prefix} ${selector}`);
};

export default function reducedMotionCss() {
  return {
    postcssPlugin: "pixlstash-reduced-motion",
    Once(root) {
      root.walkAtRules("media", (media) => {
        const wants = media.params.match(
          /^\(\s*prefers-reduced-motion\s*:\s*(reduce|no-preference)\s*\)$/,
        )?.[1];
        if (!wants) {
          // Left alone it would follow the system but not the setting.
          if (media.params.includes("prefers-reduced-motion")) {
            throw media.error(
              "Write this as `@media (prefers-reduced-motion: reduce)` on its own, so the Reduced motion setting can follow it.",
            );
          }
          return;
        }
        // Direct children only: a `@keyframes` in here keeps its own steps.
        const rules = media.nodes.filter((node) => node.type === "rule");
        if (wants === "no-preference") {
          rules.forEach((rule) => behind(OFF, rule));
          return;
        }
        const copies = rules.map((rule) => rule.clone());
        copies.forEach((rule) => behind(ON, rule));
        media.after(copies);
      });
    },
  };
}
