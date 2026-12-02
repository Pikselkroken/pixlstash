/**
 * True for a keydown that belongs to an input method's composition (typing
 * Japanese, Chinese or Korean, for example): the Enter that picks a candidate
 * or the Escape that drops the composition is the input method's, not a submit
 * or cancel. Safari sends the keydown that ends a composition with isComposing
 * false and keyCode 229.
 *
 * Android keyboards also report keyCode 229 for most keys, but Enter arrives
 * there as 13.
 */
export function isImeKey(e) {
  return e.isComposing || e.keyCode === 229;
}
