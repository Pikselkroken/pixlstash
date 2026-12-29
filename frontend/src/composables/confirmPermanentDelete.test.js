import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { confirmPermanentDelete, trashRefused } from "./confirmPermanentDelete";
import {
  activeConfirm,
  registerConfirmHost,
  resolveConfirm,
  unregisterConfirmHost,
} from "./useConfirm";

beforeEach(() => registerConfirmHost());
afterEach(() => unregisterConfirmHost());

describe("confirmPermanentDelete", () => {
  it("says what was not moved, that it is still there and what would go", async () => {
    const asked = confirmPermanentDelete({
      what: '"Workhorse"',
      count: 1,
      label: "model and its file",
      stays: "The pictures stay.",
      trash: "Recycle Bin",
    });
    const { options } = activeConfirm.value;
    expect(options.title).toBe("Delete permanently?");
    expect(options.message).toBe(
      'PixlStash could not move "Workhorse" to the Recycle Bin. The drive has no Recycle Bin PixlStash can use, or a file is too big for it. It is still on disk. The pictures stay. Delete it permanently instead?',
    );
    expect(options.loss).toEqual({ count: 1, label: "model and its file" });
    expect(options).toMatchObject({
      confirmLabel: "Delete permanently",
      cancelLabel: "Keep it",
      danger: true,
      enterConfirms: false,
    });
    resolveConfirm(false);
    await expect(asked).resolves.toBe(false);
  });

  it("speaks of several, and gives only Windows' bin a size", async () => {
    const asked = confirmPermanentDelete({
      what: "3 models",
      count: 3,
      label: "models and their files",
      trash: "Trash",
    });
    const { options } = activeConfirm.value;
    expect(options.message).toBe(
      "PixlStash could not move 3 models to the Trash. The drive has no Trash PixlStash can use. They are still on disk. Delete them permanently instead?",
    );
    expect(options.cancelLabel).toBe("Keep them");
    resolveConfirm(true);
    await expect(asked).resolves.toBe(true);
  });
});

describe("trashRefused", () => {
  it("is true only for the server's own refusal", () => {
    const refusal = (detail) => ({
      response: { status: 409, data: { detail } },
    });
    expect(trashRefused(refusal({ code: "trash_unavailable" }))).toBe(true);
    expect(trashRefused(refusal({ code: "folder_changed" }))).toBe(false);
    expect(trashRefused(refusal("The folder changed."))).toBe(false);
    expect(trashRefused(new Error("offline"))).toBe(false);
  });
});
