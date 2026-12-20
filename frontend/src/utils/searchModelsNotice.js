import { useNoticeStore } from "../stores/useNoticeStore";

/**
 * Say that a text search ran without its models, so fewer pictures came back.
 *
 * @param {"loading"|"failed"} state - what the server said about the models.
 */
export function noteSearchWithoutModels(state) {
  const failed = state === "failed";
  useNoticeStore().push({
    level: failed ? "warning" : "info",
    text: failed
      ? "The search models could not be loaded. Results match only tags and text."
      : "Search is still starting up. Try again in a moment for more results.",
    key: "search-models",
  });
}
