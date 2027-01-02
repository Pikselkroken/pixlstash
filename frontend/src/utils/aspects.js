// The picture shapes people know by name, shared by the Studio's frame picker
// and the Info rail.

export const NAMED_ASPECTS = ["1:1", "4:3", "3:2", "16:9", "21:9", "3:4", "2:3", "9:16"];

/** Width over height for a shape written "16:9" or "16/9", else null. */
export function aspectRatioOf(aspect) {
  const [w, h] = String(aspect)
    .split(/[:/]/)
    .map((v) => Number(v.trim()));
  return w > 0 && h > 0 ? w / h : null;
}

/**
 * The named shape closest to *ratio* (width / height), and whether it is
 * within 0.01 of it, so 854 x 480 counts as 16:9.
 */
export function nearestNamedAspect(ratio) {
  const gap = (aspect) => Math.abs(aspectRatioOf(aspect) - ratio);
  const name = NAMED_ASPECTS.reduce((a, b) => (gap(b) < gap(a) ? b : a));
  return { name, exact: gap(name) < 0.01 };
}
