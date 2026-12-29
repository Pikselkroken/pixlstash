// The Workflows sidebar's header slot (#2166): the one ComfyUI connection, or
// an amber Set up ComfyUI with none saved. What can silently go wrong is the
// status: an instance that does not answer must read Offline in the slot and
// in the menu, never Connected.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const probeComfyui = vi.fn();
const listComfyuiConnections = vi.fn();
const addComfyuiConnection = vi.fn();
const connectComfyCloud = vi.fn();
vi.mock("../../api/comfyui", () => ({
  probeComfyui: (...args) => probeComfyui(...args),
  listComfyuiConnections: (...args) => listComfyuiConnections(...args),
  addComfyuiConnection: (...args) => addComfyuiConnection(...args),
  connectComfyCloud: (...args) => connectComfyCloud(...args),
}));
const patchUserConfig = vi.fn();
vi.mock("../../api/config", () => ({
  patchUserConfig: (...args) => patchUserConfig(...args),
}));

import WorkflowsComfyuiSlot from "./WorkflowsComfyuiSlot.vue";
import { useFilterStore } from "../../stores/useFilterStore";

const LOCAL = "http://127.0.0.1:8188/";

async function mountSlot({ url = LOCAL, configRead = true } = {}) {
  const pinia = createPinia();
  setActivePinia(pinia);
  const filterStore = useFilterStore();
  filterStore.comfyuiConfigRead = configRead;
  filterStore.comfyuiConfigured = Boolean(url);
  filterStore.comfyuiUrl = url;
  const wrapper = mount(WorkflowsComfyuiSlot, {
    attachTo: document.body,
    global: {
      plugins: [pinia],
      stubs: {
        "v-icon": true,
        "v-menu": {
          props: ["modelValue"],
          emits: ["update:modelValue"],
          template:
            "<div><slot name='activator' :props='{ onClick: () => $emit(\"update:modelValue\", true) }' /><slot /></div>",
        },
        AppDialog: {
          props: ["open", "title"],
          template: "<div v-if='open' data-testid='dialog'><slot /><slot name='footer' /></div>",
        },
      },
    },
  });
  await flushPromises();
  return { wrapper, filterStore };
}

const slot = (wrapper) => wrapper.find('[data-testid="workflows-comfyui-slot"]');
const menu = (wrapper) => wrapper.find('[data-testid="workflows-comfyui-menu"]');
const item = (wrapper, label) =>
  wrapper.findAll('[role="menuitem"]').find((b) => b.text() === label);

enableAutoUnmount(afterEach);

beforeEach(() => {
  listComfyuiConnections.mockReset();
  listComfyuiConnections.mockResolvedValue({ connections: [], current: null });
  addComfyuiConnection.mockReset();
  connectComfyCloud.mockReset();
  patchUserConfig.mockReset();
  probeComfyui.mockReset();
  probeComfyui.mockImplementation(async (url) => ({
    reachable: true,
    url,
    gpu: "NVIDIA GeForce RTX 4090",
    vram_mb: 24_564,
  }));
});

describe("before the config is read", () => {
  it("offers neither Set up nor a connection", async () => {
    const { wrapper } = await mountSlot({ url: "", configRead: false });
    expect(wrapper.find('[data-testid="workflows-comfyui-setup"]').exists()).toBe(false);
    expect(slot(wrapper).exists()).toBe(false);
    expect(wrapper.text()).toBe("");
  });
});

describe("with no ComfyUI saved", () => {
  it("is an amber Set up ComfyUI that opens the ComfyUI settings", async () => {
    const { wrapper } = await mountSlot({ url: "" });
    const setup = wrapper.find('[data-testid="workflows-comfyui-setup"]');
    expect(setup.text()).toContain("Set up ComfyUI");
    expect(slot(wrapper).exists()).toBe(false);
    await setup.trigger("click");
    expect(wrapper.emitted("open-settings")).toEqual([["comfyui"]]);
    expect(probeComfyui).not.toHaveBeenCalled();
  });
});

describe("with one ComfyUI saved", () => {
  it("names this PC, connected, with its card", async () => {
    const { wrapper } = await mountSlot();
    expect(probeComfyui).toHaveBeenCalledWith(LOCAL);
    expect(slot(wrapper).text()).toContain("This PC");
    expect(slot(wrapper).text()).toContain("RTX 4090 · 24 GB");
    // The green dot says Connected; the slot's one line has no room for it.
    expect(slot(wrapper).text()).not.toContain("Connected");
    expect(slot(wrapper).find(".wcs-dot").attributes("data-state")).toBe("connected");
    expect(slot(wrapper).attributes("aria-label")).toBe("ComfyUI: This PC, Connected");
    expect(menu(wrapper).text()).toContain("Run on");
    expect(menu(wrapper).text()).toContain("127.0.0.1:8188 · RTX 4090 · 24 GB");
  });

  it("reads Offline in the slot and the menu when it does not answer", async () => {
    probeComfyui.mockImplementation(async (url) => ({ reachable: false, url, detail: "down" }));
    const { wrapper } = await mountSlot({ url: "http://192.0.2.20:8188/" });
    expect(slot(wrapper).text()).toContain("192.0.2.20");
    expect(slot(wrapper).text()).toContain("Offline");
    expect(slot(wrapper).text()).not.toContain("Connected");
    expect(slot(wrapper).find(".wcs-dot").attributes("data-state")).toBe("offline");
    expect(menu(wrapper).find(".wcs-row-status").text()).toBe("Offline");
  });

  it("says it could not check rather than guess when the probe fails", async () => {
    probeComfyui.mockRejectedValue(new Error("network"));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { wrapper } = await mountSlot();
    expect(slot(wrapper).text()).toContain("Not checked");
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });

  it("asks again on waking and on a timer while offline, then stops once connected", async () => {
    vi.useFakeTimers();
    try {
      probeComfyui.mockImplementation(async (url) => ({ reachable: false, url }));
      const { wrapper } = await mountSlot();
      expect(slot(wrapper).text()).toContain("Offline");
      // Back from sleep: the network is up again.
      probeComfyui.mockImplementation(async (url) => ({ reachable: true, url }));
      window.dispatchEvent(new Event("online"));
      await flushPromises();
      expect(slot(wrapper).find(".wcs-dot").attributes("data-state")).toBe("connected");
      // Connected: neither a wake nor the timer asks again.
      const asked = probeComfyui.mock.calls.length;
      window.dispatchEvent(new Event("focus"));
      await vi.advanceTimersByTimeAsync(60_000);
      expect(probeComfyui).toHaveBeenCalledTimes(asked);

      // Offline again: the timer alone brings it back.
      probeComfyui.mockImplementation(async (url) => ({ reachable: false, url }));
      await slot(wrapper).trigger("click");
      await flushPromises();
      expect(slot(wrapper).find(".wcs-dot").attributes("data-state")).toBe("offline");
      probeComfyui.mockImplementation(async (url) => ({ reachable: true, url }));
      await vi.advanceTimersByTimeAsync(30_000);
      expect(slot(wrapper).find(".wcs-dot").attributes("data-state")).toBe("connected");
    } finally {
      vi.useRealTimers();
    }
  });

  it("checks again when the saved address changes, and drops the old answer at once", async () => {
    const { wrapper, filterStore } = await mountSlot();
    expect(slot(wrapper).text()).toContain("RTX 4090");
    let answer;
    probeComfyui.mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    filterStore.comfyuiUrl = "http://192.0.2.20:8188/";
    await flushPromises();
    // The new address is asked about; the old one's card and status are gone
    // while the answer is out.
    expect(probeComfyui).toHaveBeenLastCalledWith("http://192.0.2.20:8188/");
    expect(slot(wrapper).text()).toContain("Checking…");
    expect(slot(wrapper).text()).not.toContain("RTX 4090");
    answer({ reachable: false, url: "http://192.0.2.20:8188/" });
    await flushPromises();
    expect(slot(wrapper).text()).toContain("Offline");
  });

  it("opens the ComfyUI settings from Settings", async () => {
    const { wrapper } = await mountSlot();
    await item(wrapper, "ComfyUI settings…").trigger("click");
    expect(wrapper.emitted("open-settings")).toEqual([["comfyui"]]);
  });
});

describe("with several ComfyUI saved (#2167)", () => {
  const BOX = "http://192.0.2.20:8188/";
  const listed = {
    connections: [
      { id: "saved", name: "This PC", url: LOCAL, status: "connected", gpu: null },
      { id: "b1", name: "Render box", url: BOX, status: "offline", gpu: null },
    ],
    current: "saved",
  };
  const rows = (wrapper) => wrapper.findAll('[role="menuitemradio"]');
  const menuOpen = async (wrapper) => {
    await slot(wrapper).trigger("click");
    await flushPromises();
  };

  beforeEach(() => {
    listComfyuiConnections.mockResolvedValue(listed);
  });

  it("lists every connection with its status, the current one checked", async () => {
    probeComfyui.mockImplementation(async (url) => ({ reachable: url === LOCAL, url }));
    const { wrapper } = await mountSlot();
    await menuOpen(wrapper);
    expect(probeComfyui).toHaveBeenCalledWith(BOX);
    expect(rows(wrapper).map((r) => r.attributes("aria-checked"))).toEqual([
      "true",
      "false",
    ]);
    expect(rows(wrapper)[1].text()).toContain("Render box");
    expect(rows(wrapper)[1].text()).toContain("192.0.2.20:8188");
    expect(rows(wrapper)[1].find(".wcs-row-status").text()).toBe("Offline");
  });

  it("shows the last status while a connection is being asked again", async () => {
    const { wrapper } = await mountSlot();
    probeComfyui.mockImplementation(() => new Promise(() => {}));
    await menuOpen(wrapper);
    expect(rows(wrapper)[1].find(".wcs-row-status").text()).toBe("Offline");
  });

  it("switches by saving the picked address, and the slot follows", async () => {
    patchUserConfig.mockResolvedValue({ config: { comfyui_url: BOX } });
    const { wrapper, filterStore } = await mountSlot();
    await rows(wrapper)[1].trigger("click");
    await flushPromises();
    expect(patchUserConfig).toHaveBeenCalledWith({ comfyui_url: BOX });
    expect(filterStore.comfyuiUrl).toBe(BOX);
    expect(slot(wrapper).text()).toContain("Render box");
  });

  it("says so in the reopened menu when the switch does not save", async () => {
    patchUserConfig.mockRejectedValue(new Error("server down"));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { wrapper, filterStore } = await mountSlot();
    await rows(wrapper)[1].trigger("click");
    await flushPromises();
    expect(filterStore.comfyuiUrl).toBe(LOCAL);
    const error = wrapper.find('[data-testid="workflows-comfyui-pick-error"]');
    expect(error.text()).toBe("Could not switch to Render box: server down");
    expect(error.attributes("role")).toBe("alert");
    warn.mockRestore();
  });

  it("picking the current one saves nothing", async () => {
    const { wrapper } = await mountSlot();
    await rows(wrapper)[0].trigger("click");
    expect(patchUserConfig).not.toHaveBeenCalled();
  });

  it("gives focus back to the slot when the new-connection dialog is cancelled", async () => {
    const { wrapper } = await mountSlot();
    await item(wrapper, "New ComfyUI connection…").trigger("click");
    const dialog = wrapper.find('[data-testid="dialog"]');
    await dialog.findAll("button").find((b) => b.text().startsWith("Cancel")).trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="dialog"]').exists()).toBe(false);
    expect(document.activeElement).toBe(slot(wrapper).element);
  });

  it("shows a fresh answer on a row whose address is spelled differently", async () => {
    probeComfyui.mockImplementation(async (url) => ({ reachable: false, url }));
    const { wrapper } = await mountSlot({ url: "HTTP://127.0.0.1:8188" });
    await menuOpen(wrapper);
    expect(rows(wrapper)).toHaveLength(2);
    expect(rows(wrapper)[0].attributes("aria-checked")).toBe("true");
    expect(rows(wrapper)[0].find(".wcs-row-status").text()).toBe("Offline");
  });

  it("New ComfyUI connection adds one without switching", async () => {
    const { wrapper, filterStore } = await mountSlot();
    await item(wrapper, "New ComfyUI connection…").trigger("click");
    const dialog = wrapper.find('[data-testid="dialog"]');
    expect(dialog.exists()).toBe(true);
    const [address, name] = dialog.findAll("input");
    await address.setValue("192.0.2.30:8188");
    await name.setValue("Laptop");
    const after = {
      connections: [
        ...listed.connections,
        { id: "c3", name: "Laptop", url: "http://192.0.2.30:8188/", status: null },
      ],
      current: "saved",
    };
    addComfyuiConnection.mockResolvedValue(after);
    listComfyuiConnections.mockResolvedValue(after);
    await dialog.findAll("button").find((b) => b.text().startsWith("Add")).trigger("click");
    await flushPromises();
    expect(addComfyuiConnection).toHaveBeenCalledWith({
      url: "http://192.0.2.30:8188",
      name: "Laptop",
    });
    expect(wrapper.find('[data-testid="dialog"]').exists()).toBe(false);
    expect(rows(wrapper).map((r) => r.text())).toEqual(
      expect.arrayContaining([expect.stringContaining("Laptop")]),
    );
    expect(patchUserConfig).not.toHaveBeenCalled();
    expect(filterStore.comfyuiUrl).toBe(LOCAL);
  });
});

describe("Comfy Cloud", () => {
  const CLOUD = "https://cloud.comfy.org/";
  const KEY = "test-comfy-cloud-key";
  const pc = { id: "saved", name: "This PC", url: LOCAL, status: "connected", gpu: null };
  const cloud = { id: "c1", name: "Comfy Cloud", url: CLOUD, status: "connected", cloud: true };
  const connect = "Connect Comfy Cloud…";
  const press = (wrapper, label) =>
    wrapper
      .find('[data-testid="dialog"]')
      .findAll("button")
      .find((b) => b.text().startsWith(label))
      .trigger("click");

  beforeEach(() => {
    listComfyuiConnections.mockResolvedValue({ connections: [pc], current: "saved" });
  });

  it("takes one key, then is the machine runs go to, listed like any other", async () => {
    const after = { connections: [pc, cloud], current: "c1" };
    connectComfyCloud.mockResolvedValue(after);
    const { wrapper, filterStore } = await mountSlot();
    await item(wrapper, connect).trigger("click");
    const inputs = wrapper.find('[data-testid="dialog"]').findAll("input");
    expect(inputs).toHaveLength(1);
    expect(inputs[0].attributes("type")).toBe("password");
    await inputs[0].setValue(` ${KEY} `);
    listComfyuiConnections.mockResolvedValue(after);
    await press(wrapper, "Connect");
    await flushPromises();

    expect(connectComfyCloud).toHaveBeenCalledWith(KEY);
    expect(filterStore.comfyuiUrl).toBe(CLOUD);
    // The server switched already.
    expect(patchUserConfig).not.toHaveBeenCalled();
    expect(slot(wrapper).text()).toContain("Comfy Cloud");
    const rows = wrapper.findAll('[role="menuitemradio"]');
    expect(rows.map((r) => r.attributes("aria-checked"))).toEqual(["false", "true"]);
    // Connected once, so not offered again.
    expect(item(wrapper, connect)).toBeUndefined();
  });

  it("keeps the dialog open and says why when the key is refused", async () => {
    connectComfyCloud.mockRejectedValue({
      response: { status: 400, data: { detail: "Comfy Cloud did not accept the API key." } },
    });
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { wrapper, filterStore } = await mountSlot();
    await item(wrapper, connect).trigger("click");
    await wrapper.find('[data-testid="dialog"] input').setValue(KEY);
    await press(wrapper, "Connect");
    await flushPromises();
    expect(wrapper.find('[data-testid="dialog"]').text()).toContain(
      "Comfy Cloud did not accept the API key.",
    );
    // Selected, so pasting another key replaces it.
    const field = wrapper.find('[data-testid="dialog"] input').element;
    expect(document.activeElement).toBe(field);
    expect([field.selectionStart, field.selectionEnd]).toEqual([0, KEY.length]);
    expect(filterStore.comfyuiUrl).toBe(LOCAL);
    // The failed request holds the key: only its status is logged.
    expect(JSON.stringify(warn.mock.calls)).not.toContain(KEY);
    warn.mockRestore();
  });
});
