// The upload beside a LoRA Comfy Cloud lacks: it sends the shelf's digest, says
// where the file goes, and is busy while that LoRA is on its way.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import CloudUploadButton from "./CloudUploadButton.vue";
import { cancelCloudLoraUpload, uploadCloudLora } from "../../api/comfyui";
import { getWorkerProgress } from "../../api/workers";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useTasksStore } from "../../stores/useTasksStore";

vi.mock("../../api/comfyui", () => ({
  uploadCloudLora: vi.fn(),
  cancelCloudLoraUpload: vi.fn(),
}));
vi.mock("../../api/workers", () => ({ getWorkerProgress: vi.fn() }));

const sha256 = "a".repeat(64);
const upload = {
  id: "u-1",
  file: "mine.safetensors",
  sha256,
  status: "running",
  sent: 0,
  total: 100,
};

function mountButton() {
  return mount(CloudUploadButton, {
    props: { file: "sub/mine.safetensors", sha256 },
    global: { stubs: { "v-icon": true, Tooltip: true } },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

describe("CloudUploadButton", () => {
  it("sends the LoRA by digest and is busy until it is there", async () => {
    uploadCloudLora.mockResolvedValue(upload);
    const wrapper = mountButton();
    expect(wrapper.text()).toContain("Upload to Comfy Cloud");
    await wrapper.trigger("click");
    await flushPromises();
    expect(uploadCloudLora).toHaveBeenCalledWith(sha256);
    expect(wrapper.text()).toContain("Uploading…");
    await wrapper.trigger("click");
    expect(uploadCloudLora).toHaveBeenCalledTimes(1);

    // Its ending is told, and what a run lacks is asked again.
    const tasks = useTasksStore();
    const landed = tasks.downloadsLanded;
    getWorkerProgress.mockResolvedValue({
      uploads: [{ ...upload, status: "done", sent: 100 }],
    });
    tasks.startPolling();
    await flushPromises();
    tasks.stopPolling();
    expect(tasks.downloadsLanded).toBe(landed + 1);
    expect(wrapper.text()).toContain("Upload to Comfy Cloud");
  });

  it("says why the server refused it", async () => {
    uploadCloudLora.mockRejectedValue({
      response: { status: 409, data: { detail: "Comfy Cloud is not connected." } },
    });
    const wrapper = mountButton();
    await wrapper.trigger("click");
    await flushPromises();
    expect(useNoticeStore().notices[0].text).toBe("Comfy Cloud is not connected.");
    expect(wrapper.text()).toContain("Upload to Comfy Cloud");
  });

  it("names the upload first when the server never answered", async () => {
    uploadCloudLora.mockRejectedValue(
      Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" }),
    );
    const wrapper = mountButton();
    await wrapper.trigger("click");
    await flushPromises();
    expect(useNoticeStore().notices[0].text).toBe(
      "Could not upload mine.safetensors. The PixlStash server could not be reached.",
    );
  });

  it("is cancelled from its row in the task list", async () => {
    const tasks = useTasksStore();
    tasks.uploadStarted(upload);
    cancelCloudLoraUpload.mockResolvedValue({ cancelled: true });
    await tasks.cancelUpload("u-1");
    expect(cancelCloudLoraUpload).toHaveBeenCalledWith("u-1");
  });
});
