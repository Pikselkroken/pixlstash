/**
 * Glyphs drawn as paths instead of from the icon font, for `<v-icon>`
 * (`svg:…`) or, with `iconPath`, for a bare `<path>`. All on MDI's 24px grid.
 */

// A font glyph's baseline snaps to the device pixel grid, which at a
// fractional display scale sits these up to 2px high in a tight pill. MDI paths.
export const STAR =
  "svg:M12,17.27L18.18,21L16.54,13.97L22,9.24L14.81,8.62L12,2L9.19,8.62L2,9.24L7.45,13.97L5.82,21L12,17.27Z";
export const HEART =
  "svg:M12,21.35L10.55,20.03C5.4,15.36 2,12.27 2,8.5C2,5.41 4.42,3 7.5,3C9.24,3 10.91,3.81 12,4.88C13.09,3.81 14.76,3 16.5,3C19.58,3 22,5.41 22,8.5C22,12.27 18.6,15.36 13.45,20.03L12,21.35Z";
export const HEART_OUTLINE =
  "svg:M12.1,18.55L12,18.65L11.89,18.55C7.14,14.24 4,11.39 4,8.5C4,6.5 5.5,5 7.5,5C9.04,5 10.54,6 11.07,7.36H12.93C13.46,6 14.96,5 16.5,5C18.5,5 20,6.5 20,8.5C20,11.39 16.86,14.24 12.1,18.55M16.5,3C14.76,3 13.09,3.81 12,5.08C10.91,3.81 9.24,3 7.5,3C4.42,3 2,5.41 2,8.5C2,12.27 5.4,15.36 10.55,20.03L12,21.35L13.45,20.03C18.6,15.36 22,12.27 22,8.5C22,5.41 19.58,3 16.5,3Z";

// The cover of a stack: a closed stack as the grid draws it, one picture in
// front and the edges of two more behind. The app's own mark (#3826): every
// close MDI glyph already means something else here. Filled says "this is the
// cover", the outline says "make this the cover".
export const COVER =
  "svg:M8,2H16V4H8V2M5,5.5H19V7.5H5V5.5M5,9H19A2,2 0 0,1 21,11V19A2,2 0 0,1 19,21H5A2,2 0 0,1 3,19V11A2,2 0 0,1 5,9";
export const COVER_OUTLINE = `${COVER}M5,11V19H19V11H5`;

/** The bare path data of one of the icons above. */
export const iconPath = (icon) => icon.replace(/^svg:/, "");
