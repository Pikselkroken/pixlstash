/**
 * The name a picture goes by, the one Info's File row shows (RailPicture.vue):
 * the name it was imported with, or else the stored file's own name.
 */
export function pictureFileName(image) {
  const imported = String(image?.original_file_name ?? "").trim();
  if (imported) return imported;
  const path = String(image?.file_path ?? "").trim();
  return path ? path.split(/[\\/]/).filter(Boolean).pop() || "" : "";
}

/** A stable, concise name for a picture tile when no authored caption exists. */
export function pictureGridLabel(image, { video = false } = {}) {
  const filename = pictureFileName(image);
  const ordinal = Number.isFinite(Number(image?.idx))
    ? Number(image.idx) + 1
    : null;
  const id = image?.id != null ? String(image.id) : "";
  const identity = filename || (ordinal ? `item ${ordinal}` : id ? `ID ${id}` : "item");
  const parts = [`${video ? "Video" : "Picture"} ${identity}`];

  const width = Number(image?.width);
  const height = Number(image?.height);
  if (width > 0 && height > 0) parts.push(`${width} by ${height} pixels`);

  return parts.join(", ");
}

/**
 * Roving-tabindex rule for a virtualized grid: one operable rendered tile is in
 * the document tab order, while placeholders and undo ghosts remain inert.
 */
export function pictureGridTabIndex(
  image,
  { cursorIndex = null, fallbackIndex = -1, ghosted = false } = {},
) {
  if (!image?.id || ghosted) return -1;
  const activeIndex = cursorIndex == null ? fallbackIndex : cursorIndex;
  return Number(image.idx) === Number(activeIndex) ? 0 : -1;
}
