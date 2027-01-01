/**
 * Whether the app should move less: the system asks for it, or the owner
 * turned on Settings › Appearance › Reduced motion.
 *
 * For motion made in JS (Web Animations, smooth scrolling). CSS keeps writing
 * `@media (prefers-reduced-motion: reduce)`: the build copies those rules
 * behind the `data-reduced-motion` attribute set here (`reducedMotionCss.js`).
 */
import { computed, ref } from "vue";

const query =
  typeof window === "undefined"
    ? null
    : (window.matchMedia?.("(prefers-reduced-motion: reduce)") ?? null);

const setting = ref(false);

/** The system's own preference, which the setting never turns off. */
export const systemReducedMotion = ref(query?.matches === true);
query?.addEventListener?.("change", (event) => {
  systemReducedMotion.value = event.matches;
});

export const reducedMotion = computed(
  () => systemReducedMotion.value || setting.value,
);

/**
 * Apply the owner's setting to the whole app.
 *
 * @param {boolean} on
 */
export function applyReducedMotionSetting(on) {
  setting.value = on;
  if (typeof document === "undefined") return;
  document.documentElement.toggleAttribute("data-reduced-motion", on);
}
