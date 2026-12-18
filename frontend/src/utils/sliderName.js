// `v-slider-name="'Size'"` on a `v-slider` names its thumb.
//
// The thumb is the `role="slider"` element a screen reader lands on, and
// Vuetify 3.6 gives it no name: `VSlider` puts its attributes, `aria-label`
// included, on the `.v-input` wrapper, its `label` prop labels a hidden
// input, and `VSliderThumb` takes no attribute, prop or slot for one. So the
// thumb was read as "slider, 4" with nothing to say what it sets. Set on mount
// and again on every update, for a name that follows a value.

function nameThumb(el, { value }) {
  const thumb = el.querySelector('[role="slider"]');
  if (!thumb) return;
  if (value) thumb.setAttribute("aria-label", value);
  else thumb.removeAttribute("aria-label");
}

export const vSliderName = {
  mounted: nameThumb,
  updated: nameThumb,
};
