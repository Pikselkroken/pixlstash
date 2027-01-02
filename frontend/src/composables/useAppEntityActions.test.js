// A picture dropped on a person or a set in the sidebar leaves the views that
// hold only unfiled pictures. This tab ignores its own realtime echo, so
// nothing else takes the tile out.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ref } from "vue";
import { createPinia, setActivePinia } from "pinia";

import { useAppEntityActions } from "./useAppEntityActions.js";
import { useSelectionStore } from "../stores/useSelectionStore.js";

beforeEach(() => setActivePinia(createPinia()));

describe("pictures filed by a drop on the sidebar", () => {
  const FILED = [
    ["a person", (actions) =>
      actions.handleImagesAssignedToCharacter({ characterId: 4, imageIds: [1, 2] })],
    ["a set", (actions) => actions.handleImagesMoved({ imageIds: [1, 2] })],
  ];
  const VIEWS = [
    ["Unassigned", { selectedCharacter: "UNASSIGNED" }, [[[1, 2]]]],
    ["the Inbox", { selectedFolderFilter: { inbox: true, label: "Inbox" } }, [[[1, 2]]]],
    ["All Pictures", {}, []],
    ["a folder", { selectedFolderFilter: { folderId: 3 } }, []],
  ];

  it.each(
    FILED.flatMap(([target, file]) =>
      VIEWS.map(([view, selection, removed]) => [target, view, file, selection, removed]),
    ),
  )("on %s, seen from %s", async (_target, _view, file, selection, removed) => {
    Object.assign(useSelectionStore(), selection);
    const removeImagesById = vi.fn();
    const actions = useAppEntityActions({
      gridContainer: ref({ removeImagesById }),
      refreshSidebar: vi.fn(),
    });
    await file(actions);
    expect(removeImagesById.mock.calls).toEqual(removed);
  });
});
