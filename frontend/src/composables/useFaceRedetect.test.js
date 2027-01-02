import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { effectScope, nextTick } from "vue";

vi.mock("../api/pictures", () => ({ detectFaces: vi.fn(async () => ({})) }));

import { detectFaces } from "../api/pictures";
import { useNoticeStore } from "../stores/useNoticeStore";
import { useWsStore } from "../stores/useWsStore";
import { useFaceRedetect } from "./useFaceRedetect";

function setup() {
  const scope = effectScope();
  const api = scope.run(() => useFaceRedetect());
  return { api, ws: useWsStore(), notices: useNoticeStore() };
}

async function land(ws, { newFaces, origin = ws.clientId, ids = [1, 2] }) {
  ws.wsFacesUpdate = {
    key: ws.wsFacesUpdate.key + 1,
    pictureIds: ids,
    newFaces,
    originClientId: origin,
  };
  await nextTick();
}

describe("useFaceRedetect", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    detectFaces.mockClear();
  });

  it("offers a more sensitive run when this tab's run found nothing new", async () => {
    const { api, ws, notices } = setup();
    await api.detectFacesAgain([1, 2]);
    expect(detectFaces).toHaveBeenLastCalledWith([1, 2], { sensitive: false });

    await land(ws, { newFaces: 0 });
    const notice = notices.notices.at(-1);
    expect(notice.text).toBe("No new faces found in these 2 pictures.");
    expect(notice.action.label).toBe("Try more sensitive");

    notices.invokeAction(notice.id);
    await nextTick();
    expect(detectFaces).toHaveBeenLastCalledWith([1, 2], { sensitive: true });

    // The sensitive run finding nothing says so, and offers nothing more.
    await land(ws, { newFaces: 0 });
    const last = notices.notices.at(-1);
    expect(last.text).toContain("even on the more sensitive setting");
    expect(last.action).toBeNull();
  });

  it("keeps each run's offer on its own card, for its own pictures", async () => {
    const { api, ws, notices } = setup();
    await api.detectFacesAgain([1]);
    await land(ws, { newFaces: 0, ids: [1] });
    await api.detectFacesAgain([2, 3]);
    await land(ws, { newFaces: 0, ids: [2, 3] });
    expect(notices.notices.map((n) => n.text)).toEqual([
      "No new faces found in this picture.",
      "No new faces found in these 2 pictures.",
    ]);

    notices.invokeAction(notices.notices[0].id);
    await nextTick();
    expect(detectFaces).toHaveBeenLastCalledWith([1], { sensitive: true });
  });

  it("stays quiet when new faces were found, or the run was another tab's", async () => {
    const { api, ws, notices } = setup();
    await api.detectFacesAgain([1]);
    await land(ws, { newFaces: 0, origin: "another-tab" });
    await land(ws, { newFaces: 2, ids: [1] });
    await land(ws, { newFaces: 0, ids: [1] });
    expect(notices.notices).toEqual([]);
  });

  it("splits a large selection and answers once, for all of it", async () => {
    const { api, ws, notices } = setup();
    const ids = Array.from({ length: 2500 }, (_, i) => i + 1);
    await api.detectFacesAgain(ids);
    expect(detectFaces.mock.calls.map(([chunk]) => chunk.length)).toEqual([
      1000, 1000, 500,
    ]);

    // The runs land in any order, and one names only the pictures it changed.
    await land(ws, { newFaces: 0, ids: ids.slice(2000) });
    await land(ws, { newFaces: 0, ids: [1, 2] });
    expect(notices.notices).toEqual([]);
    await land(ws, { newFaces: 0, ids: ids.slice(1000, 2000) });
    expect(notices.notices.at(-1).text).toBe(
      "No new faces found in these 2,500 pictures.",
    );
  });

  it("stays quiet when only one part of a large selection had new faces", async () => {
    const { api, ws, notices } = setup();
    const ids = Array.from({ length: 1500 }, (_, i) => i + 1);
    await api.detectFacesAgain(ids);
    await land(ws, { newFaces: 3, ids: ids.slice(0, 1000) });
    await land(ws, { newFaces: 0, ids: ids.slice(1000) });
    expect(notices.notices).toEqual([]);
  });

  it("says how much was started when a later request fails", async () => {
    const { api, notices } = setup();
    vi.spyOn(console, "error").mockImplementationOnce(() => {});
    detectFaces
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce({ response: { data: { detail: "Busy." } } });
    await api.detectFacesAgain(Array.from({ length: 1500 }, (_, i) => i + 1));
    expect(notices.notices.at(-1).text).toBe(
      "Face detection started for only 1,000 of 1,500 pictures. Busy.",
    );
  });
});
