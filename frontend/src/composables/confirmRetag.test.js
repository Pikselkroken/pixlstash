import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { alreadyTagged, confirmRetag, storeRetagMode } from "./confirmRetag";
import {
  activeConfirm,
  registerConfirmHost,
  resolveConfirm,
  unregisterConfirmHost,
} from "./useConfirm";

beforeEach(() => {
  window.localStorage.clear();
  registerConfirmHost();
});
afterEach(() => unregisterConfirmHost());

describe("confirmRetag", () => {
  const choice = (id) =>
    activeConfirm.value.options.choices.find((c) => c.id === id);

  it("says which tags go and which stay, pluralised for a selection", async () => {
    const one = confirmRetag(1);
    expect(activeConfirm.value.options.title).toBe("Retag this picture?");
    expect(activeConfirm.value.options.choice).toBe("replace");
    expect(activeConfirm.value.options.message).toContain(
      "Tags you add or confirm yourself are kept",
    );
    expect(activeConfirm.value.options.message).toContain(
      "so are tags read from caption files",
    );
    expect(activeConfirm.value.options.message).toContain(
      "from before this version",
    );
    resolveConfirm(false);
    await expect(one).resolves.toBe(false);

    const many = confirmRetag(12);
    expect(activeConfirm.value.options.title).toBe("Retag 12 pictures?");
    expect(activeConfirm.value.options.danger).toBe(true);
    expect(choice("add")).toMatchObject({
      message: expect.stringContaining("No tag is removed"),
      danger: false,
    });
    expect(choice("untagged").danger).toBe(false);
    resolveConfirm(true, false, "add");
    await expect(many).resolves.toBe("add");
  });

  it("stops asking once confirmed with don't-show-again, and keeps the pick", async () => {
    const first = confirmRetag(3);
    resolveConfirm(true, true, "untagged");
    await expect(first).resolves.toBe("untagged");

    await expect(confirmRetag(3)).resolves.toBe("untagged");
    expect(activeConfirm.value).toBeNull();

    // Settings can ask again.
    storeRetagMode(null);
    const again = confirmRetag(3);
    expect(activeConfirm.value).not.toBeNull();
    resolveConfirm(false);
    await again;
  });

  it("asks when what is stored is no mode", async () => {
    window.localStorage.setItem("pixlstash:retagMode", "everything");
    const pending = confirmRetag(3);
    expect(activeConfirm.value).not.toBeNull();
    resolveConfirm(false);
    await expect(pending).resolves.toBe(false);
  });

  it("counts the pictures a retag passed over", () => {
    expect(alreadyTagged(0)).toBe("");
    expect(alreadyTagged(1)).toBe("1 picture already has tags and stays as it is.");
    expect(alreadyTagged(4)).toContain("4 pictures already have tags");
  });
});
