import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { confirmRedescribe } from "./confirmRedescribe";
import { confirmRetag } from "./confirmRetag";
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

describe("confirmRedescribe", () => {
  it("says that Undo does not help, pluralised for a selection", async () => {
    const one = confirmRedescribe(1);
    expect(activeConfirm.value.options.title).toBe(
      "Generate a new description?",
    );
    expect(activeConfirm.value.options.message).toBe(
      "A description this picture already has is replaced. Undo does not bring it back.",
    );
    resolveConfirm(false);
    await expect(one).resolves.toBe(false);

    const many = confirmRedescribe(12);
    expect(activeConfirm.value.options.title).toBe(
      "Generate descriptions for 12 pictures?",
    );
    expect(activeConfirm.value.options.message).toBe(
      "Descriptions these pictures already have are replaced. Undo does not bring them back.",
    );
    expect(activeConfirm.value.options.danger).toBe(true);
    resolveConfirm(true);
    await expect(many).resolves.toBe(true);
  });

  it("stops asking once confirmed with don't-show-again, retag still asks", async () => {
    const first = confirmRedescribe(3);
    resolveConfirm(true, true);
    await expect(first).resolves.toBe(true);

    await expect(confirmRedescribe(3)).resolves.toBe(true);
    expect(activeConfirm.value).toBeNull();

    const retag = confirmRetag(3);
    expect(activeConfirm.value.options.title).toBe("Retag 3 pictures?");
    resolveConfirm(false);
    await expect(retag).resolves.toBe(false);
  });
});
