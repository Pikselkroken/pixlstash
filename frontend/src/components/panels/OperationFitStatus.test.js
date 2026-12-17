// A row's fit on an operation's page: a row held back only by models
// PixlStash can fetch offers to download them, and nothing else does.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import OperationFitStatus from "./OperationFitStatus.vue";
import { startModelDownload } from "../../api/modelDownloads";

vi.mock("../../api/modelDownloads", () => ({
  startModelDownload: vi.fn(),
  cancelModelDownload: vi.fn(),
}));
vi.mock("../../api/workers", () => ({ getWorkerProgress: vi.fn() }));

const stubs = { "v-icon": true, "v-progress-circular": true, Tooltip: true };
const missing = {
  fits: false,
  checked: true,
  text: "Missing model",
  tip: "",
  download: ["unet/a.safetensors", "b.safetensors"],
};

const mountFit = (fit) =>
  mount(OperationFitStatus, { props: { fit }, global: { stubs } });
const button = (wrapper) => wrapper.find('[data-testid="fit-download"]');

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

describe("OperationFitStatus", () => {
  it("downloads every missing model the row lists, then is busy", async () => {
    startModelDownload.mockImplementation(async (file) => ({
      id: file,
      file: file.split("/").pop(),
      status: "running",
    }));
    const wrapper = mountFit(missing);
    expect(wrapper.text()).toContain("Missing model");
    expect(button(wrapper).attributes("aria-label")).toBe(
      "Download a.safetensors, b.safetensors",
    );
    await button(wrapper).trigger("click");
    await flushPromises();
    expect(startModelDownload.mock.calls.map(([file]) => file)).toEqual([
      "unet/a.safetensors",
      "b.safetensors",
    ]);
    expect(button(wrapper).attributes("aria-label")).toBe(
      "Downloading a.safetensors, b.safetensors",
    );
  });

  it("offers nothing with no file to fetch, or while the row is checked", () => {
    expect(button(mountFit({ ...missing, download: [] })).exists()).toBe(false);
    expect(button(mountFit({ ...missing, download: undefined })).exists()).toBe(
      false,
    );
    expect(button(mountFit({ ...missing, busy: true })).exists()).toBe(false);
  });
});
