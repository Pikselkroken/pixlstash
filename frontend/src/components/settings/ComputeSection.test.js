// ComputeSection unified runtime list (compute view):
//   - the built-in runtime is a permanent first row and every GPU overlay is a
//     sibling row - no separate "active backend" summary row, so an active
//     overlay is never listed twice;
//   - exactly one row reads "· active" at any time (each row derives it from
//     its own `active` flag);
//   - rows keep their position when the active runtime changes (only status
//     text and action buttons swap), so the section reads correctly right
//     after a failed GPU activation reverts to the built-in runtime.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { nextTick } from "vue";

vi.mock("../../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  apiClient: { get: vi.fn().mockResolvedValue({ data: {} }) },
  login: vi.fn(),
}));

// ComputeSection (and the App* widgets it embeds) import Vuetify components
// directly, which pull in CSS vitest can't load; replace them with stubs.
vi.mock("vuetify/components", () => {
  const stub = (name) => ({ name, template: "<div><slot /></div>" });
  return {
    VSwitch: stub("v-switch"),
    VSlider: stub("v-slider"),
    VIcon: { name: "v-icon", template: "<i><slot /></i>" },
    VTooltip: stub("v-tooltip"),
    VProgressLinear: stub("v-progress-linear"),
  };
});

const compute = vi.hoisted(() => ({
  getComputeGpus: vi.fn(),
  setComputeGpu: vi.fn(),
  getUserConfig: vi.fn(),
  patchUserConfig: vi.fn(),
}));
vi.mock("../../api/compute", () => ({
  getComputeGpus: (...args) => compute.getComputeGpus(...args),
  setComputeGpu: (...args) => compute.setComputeGpu(...args),
}));
vi.mock("../../api/config", () => ({
  getUserConfig: (...args) => compute.getUserConfig(...args),
  patchUserConfig: (...args) => compute.patchUserConfig(...args),
}));

import { apiClient } from "../../utils/apiClient";
import { useNoticeStore } from "../../stores/useNoticeStore";
import ComputeSection from "./ComputeSection.vue";

function installDesktop(accelState) {
  const desktop = {
    listAccelerators: vi.fn().mockResolvedValue(accelState),
    getBackendLocation: vi.fn().mockResolvedValue({ dir: "/overlays" }),
    onProgress: vi.fn().mockReturnValue(() => {}),
    useAccelerator: vi.fn().mockResolvedValue(undefined),
    installAccelerator: vi.fn().mockResolvedValue(undefined),
    removeAccelerator: vi.fn().mockResolvedValue(undefined),
  };
  window.pixlstashDesktop = desktop;
  return desktop;
}

async function mountCompute(accelState) {
  const desktop = installDesktop(accelState);
  const wrapper = mount(ComputeSection, { props: { view: "compute" } });
  await flushPromises();
  return { wrapper, desktop };
}

// Helpers to read the SettingsRow-based runtime list.
const rows = (wrapper) => wrapper.findAll(".s-row");
// The runtime list only: the GPU picker and the sharing rows are their own
// sections above it, and carry rows of their own.
const runtimeRows = (wrapper) =>
  wrapper
    .findAll(".s-section")
    .find((section) => section.find(".s-section__title").text() === "Compute acceleration")
    .findAll(".s-row");
const rowLabel = (row) => row.find(".s-row__label").text();
const rowSub = (row) =>
  row.find(".s-row__sub").exists() ? row.find(".s-row__sub").text() : "";
const rowButtons = (row) => row.findAll("button").map((b) => b.text());

const gpuActiveState = () => ({
  bundled: { accel: "cpu", label: "Built-in (CPU)", active: false },
  items: [
    {
      accel: "cuda",
      label: "NVIDIA GPU (CUDA)",
      installed: true,
      active: true,
      recommended: true,
    },
  ],
});

const bundledActiveState = () => ({
  bundled: { accel: "cpu", label: "Built-in (CPU)", active: true },
  items: [
    {
      accel: "cuda",
      label: "NVIDIA GPU (CUDA)",
      installed: true,
      active: false,
      recommended: true,
    },
  ],
});

describe("ComputeSection unified runtime list", () => {
  beforeEach(() => {
    delete window.pixlstashDesktop;
  });

  it("draws the GPU picker as the pane's one first section", async () => {
    const { wrapper } = await mountCompute(gpuActiveState());
    const firsts = wrapper.findAll(".s-section--first").map((s) => s.find(".s-section__title").text());
    expect(firsts).toEqual(["Which GPU PixlStash uses"]);
  });

  it("lists an active GPU overlay exactly once, with the bundled runtime as first row", async () => {
    const { wrapper } = await mountCompute(gpuActiveState());
    const all = runtimeRows(wrapper);

    const gpuRows = all.filter((r) => rowLabel(r) === "NVIDIA GPU (CUDA)");
    expect(gpuRows).toHaveLength(1);

    expect(rowLabel(all[0])).toBe("Built-in (CPU)");
    expect(rowSub(all[0])).toBe("Built-in runtime");
    expect(rowSub(gpuRows[0])).toBe("Installed · active");
  });

  it("marks exactly one row active at any time", async () => {
    for (const state of [gpuActiveState(), bundledActiveState()]) {
      const { wrapper } = await mountCompute(state);
      const activeRows = rows(wrapper).filter((r) =>
        rowSub(r).includes("· active"),
      );
      expect(activeRows).toHaveLength(1);
    }
  });

  it("offers Use on the bundled row (not the active overlay) while a GPU is active", async () => {
    const { wrapper, desktop } = await mountCompute(gpuActiveState());
    const all = runtimeRows(wrapper);

    expect(rowButtons(all[0])).toEqual(["Use"]);
    const useBtn = all[0].find("button");
    expect(useBtn.attributes("aria-label")).toBe("Use Built-in (CPU)");

    // The active overlay row keeps Remove but has no redundant Use.
    const gpuRow = all.find((r) => rowLabel(r) === "NVIDIA GPU (CUDA)");
    expect(rowButtons(gpuRow)).toEqual(["Remove"]);
    expect(gpuRow.find("button").attributes("aria-label")).toBe(
      "Remove NVIDIA GPU (CUDA)",
    );

    await useBtn.trigger("click");
    expect(desktop.useAccelerator).toHaveBeenCalledWith(null);
  });

  it("reads correctly after a failed GPU activation reverts to the built-in runtime", async () => {
    // Post-reversion state: bundled active again, overlay merely installed.
    const { wrapper, desktop } = await mountCompute(bundledActiveState());
    const all = runtimeRows(wrapper);

    // Same row order as the GPU-active state - nothing moved.
    expect(rowLabel(all[0])).toBe("Built-in (CPU)");
    expect(rowSub(all[0])).toBe("Built-in runtime · active");
    expect(rowButtons(all[0])).toEqual([]);

    const gpuRow = all.find((r) => rowLabel(r) === "NVIDIA GPU (CUDA)");
    expect(rowSub(gpuRow)).toBe("Installed");
    expect(rowButtons(gpuRow)).toEqual(["Use", "Remove"]);

    const gpuUse = gpuRow.findAll("button").find((b) => b.text() === "Use");
    expect(gpuUse.attributes("aria-label")).toBe("Use NVIDIA GPU (CUDA)");
    await gpuUse.trigger("click");
    expect(desktop.useAccelerator).toHaveBeenCalledWith("cuda");
  });

  it("offers nothing to install or switch on a development run", async () => {
    // Dev runs on its own Python environment; the overlays on disk belong to
    // the installed app, so an Install here could only fail or touch them.
    const { wrapper } = await mountCompute({
      dev: true,
      bundled: { accel: null, label: "Development environment", active: true },
      items: [],
    });

    expect(runtimeRows(wrapper).map(rowLabel)).toEqual(["Development environment"]);
    expect(rowSub(runtimeRows(wrapper)[0])).toContain("Python environment");
    expect(runtimeRows(wrapper).flatMap((row) => row.findAll("button"))).toHaveLength(0);
    expect(wrapper.text()).toContain("Development run");
    expect(wrapper.text()).not.toContain("No discrete GPU detected");
  });

  it("offers Install (recommended) for an uninstalled recommended overlay", async () => {
    const { wrapper, desktop } = await mountCompute({
      bundled: { accel: "cpu", label: "Built-in (CPU)", active: true },
      items: [
        {
          accel: "cuda",
          label: "NVIDIA GPU (CUDA)",
          installed: false,
          active: false,
          recommended: true,
        },
      ],
    });
    const gpuRow = rows(wrapper).find(
      (r) => rowLabel(r) === "NVIDIA GPU (CUDA)",
    );
    expect(rowButtons(gpuRow)).toEqual(["Install (recommended)"]);
    const installBtn = gpuRow.find("button");
    expect(installBtn.attributes("aria-label")).toBe(
      "Install NVIDIA GPU (CUDA)",
    );
    await installBtn.trigger("click");
    expect(desktop.installAccelerator).toHaveBeenCalledWith("cuda");
  });
});

// The desktop CLI shim toggle. Its whole job is to be absent where there is
// nothing to install (an unpackaged dev run) - the main process signals that by
// reporting shellCommand as null rather than a boolean, and a switch that
// silently does nothing is worse than no switch.
describe("Desktop › Shell command", () => {
  async function mountBackend(prefs) {
    const desktop = installDesktop({ runtime: null, accelerators: [] });
    desktop.getDesktopPrefs = vi.fn().mockResolvedValue(prefs);
    desktop.setDesktopPrefs = vi.fn().mockResolvedValue(prefs);
    const wrapper = mount(ComputeSection, { props: { view: "backend" } });
    await flushPromises();
    return { wrapper, desktop };
  }

  const shellRow = (wrapper) =>
    rows(wrapper).find((r) => rowLabel(r) === "Shell command");

  it("is hidden where the app has no shim to install", async () => {
    const { wrapper } = await mountBackend({
      hideToTrayOnClose: true,
      shellCommand: null,
    });
    expect(shellRow(wrapper)).toBeUndefined();
  });

  it("offers the toggle, off by default, where a shim can be installed", async () => {
    const { wrapper } = await mountBackend({
      hideToTrayOnClose: true,
      shellCommand: false,
    });
    const row = shellRow(wrapper);
    expect(row).toBeDefined();
    // The stub declares no props, so the bound value arrives as an attr.
    expect(
      row.findComponent({ name: "v-switch" }).vm.$attrs["model-value"],
    ).toBe(false);
  });

  it("names the directory it is about to write, per platform", async () => {
    // The destination differs by platform (#1060 gave Windows a bin directory
    // of its own and put it on PATH), so the row reads it from the main process
    // rather than hardcoding the POSIX one. A PATH change only reaches a shell
    // started after it, which is why the row says to open a new terminal.
    const { wrapper } = await mountBackend({
      hideToTrayOnClose: true,
      shellCommand: false,
      shellCommandDir: "C:\\Users\\me\\AppData\\Local\\PixlStash\\bin",
    });
    const sub = rowSub(shellRow(wrapper));
    expect(sub).toContain("C:\\Users\\me\\AppData\\Local\\PixlStash\\bin");
    expect(sub).toContain("new terminal");
  });

  it("turning it on asks the main process to install the shim", async () => {
    const { wrapper, desktop } = await mountBackend({
      hideToTrayOnClose: true,
      shellCommand: false,
    });
    await shellRow(wrapper)
      .findComponent({ name: "v-switch" })
      .vm.$emit("update:modelValue", true);
    expect(desktop.setDesktopPrefs).toHaveBeenCalledWith({
      shellCommand: true,
    });
  });

  it("snaps back with a reason when the install is refused", async () => {
    // A `pixlstash` the user wrote themselves is never overwritten, so enabling
    // can fail. A switch left sitting on over a command that does not exist is
    // the failure worth avoiding.
    const { wrapper, desktop } = await mountBackend({
      hideToTrayOnClose: true,
      shellCommand: false,
    });
    desktop.setDesktopPrefs.mockRejectedValue(
      new Error("~/.local/bin/pixlstash already exists"),
    );

    await shellRow(wrapper)
      .findComponent({ name: "v-switch" })
      .vm.$emit("update:modelValue", true);
    await flushPromises();

    expect(
      shellRow(wrapper).findComponent({ name: "v-switch" }).vm.$attrs[
        "model-value"
      ],
    ).toBe(false);
    expect(wrapper.text()).toContain("already exists");
  });

  it("follows the state the main process reports, not the one requested", async () => {
    const { wrapper, desktop } = await mountBackend({
      hideToTrayOnClose: true,
      shellCommand: false,
    });
    desktop.setDesktopPrefs.mockResolvedValue({
      hideToTrayOnClose: true,
      shellCommand: true,
    });

    await shellRow(wrapper)
      .findComponent({ name: "v-switch" })
      .vm.$emit("update:modelValue", true);
    await flushPromises();

    expect(
      shellRow(wrapper).findComponent({ name: "v-switch" }).vm.$attrs[
        "model-value"
      ],
    ).toBe(true);
  });
});

// The GPU picker and the sharing controls are the server's, so they are on a
// headless install too; only the acceleration runtime needs the desktop bridge.
const GPU_4090 = {
  uuid: "GPU-4090",
  name: "NVIDIA GeForce RTX 4090",
  vendor: "nvidia",
  total_mb: 24576,
  free_mb: 10000,
  integrated: false,
  backend: "cu128",
  backend_installed: true,
  backend_active: true,
  used_by: ["comfyui"],
  pickable: true,
  reason: null,
};
const GPU_3060 = { ...GPU_4090, uuid: "GPU-3060", name: "NVIDIA GeForce RTX 3060", total_mb: 12288, used_by: [], };
const GPU_UHD = {
  ...GPU_4090,
  uuid: "GPU-UHD",
  name: "Intel UHD Graphics 770",
  vendor: "intel",
  integrated: true,
  pickable: false,
  reason: "Integrated graphics share the computer's RAM and can't be used.",
};

function gpuAnswer(over = {}) {
  return {
    gpus: [GPU_4090, GPU_3060, GPU_UHD],
    selected: "auto",
    resolved: "GPU-3060",
    auto_reason: "Picks RTX 3060 (12.0 GB), which nothing else is using",
    suggestions: [],
    restart_required: false,
    ...over,
  };
}

describe("Which GPU PixlStash uses", () => {
  beforeEach(() => {
    compute.getComputeGpus.mockReset().mockResolvedValue(gpuAnswer());
    compute.setComputeGpu.mockReset().mockResolvedValue({ status: "success", selected: "GPU-3060", restart_required: true });
    compute.getUserConfig.mockReset().mockResolvedValue({ auto_exclusive_after_oom: true, max_vram_gb: 8 });
    compute.patchUserConfig.mockReset().mockResolvedValue({});
    delete window.pixlstashDesktop;
  });

  it("is on a headless install, with Auto first and an integrated GPU listed but not pickable", async () => {
    const wrapper = mount(ComputeSection, { props: { view: "compute" } });
    await flushPromises();
    const radios = wrapper.findAll('input[name="gpu-pick"]');
    expect(radios.map((r) => r.attributes("value"))).toEqual(["auto", "GPU-4090", "GPU-3060", "GPU-UHD"]);
    expect(radios[3].attributes("disabled")).toBeDefined();
    expect(wrapper.text()).toContain("Integrated graphics share the computer's RAM");
    // The runtime list is desktop-only and is not drawn here.
    expect(wrapper.text()).not.toContain("Compute acceleration");
  });

  it("is not committed until a different GPU is chosen, then Apply & restart is the one write", async () => {
    const wrapper = mount(ComputeSection, { props: { view: "compute" } });
    await flushPromises();
    const apply = () => wrapper.findAll("button").find((b) => b.text() === "Apply & restart");
    expect(apply().attributes("disabled")).toBeDefined();
    expect(compute.setComputeGpu).not.toHaveBeenCalled();

    await wrapper.find('input[value="GPU-3060"]').setValue(true);
    expect(apply().attributes("disabled")).toBeUndefined();
    compute.getComputeGpus.mockResolvedValue(gpuAnswer({ selected: "GPU-3060", restart_required: true }));
    await apply().trigger("click");
    await flushPromises();
    expect(compute.setComputeGpu).toHaveBeenCalledWith("GPU-3060");
    // Headless cannot restart itself: it says so, once.
    expect(wrapper.text().split("Restart PixlStash to use it.").length - 1).toBe(1);
  });

  it("restarts through the accelerator already in use on desktop", async () => {
    const desktop = installDesktop({
      bundled: { accel: "cpu", label: "Built-in (CPU)", active: false },
      items: [{ accel: "cuda", label: "NVIDIA GPU (CUDA)", installed: true, active: true, recommended: true }],
    });
    const wrapper = mount(ComputeSection, { props: { view: "compute" } });
    await flushPromises();
    await wrapper.find('input[value="GPU-3060"]').setValue(true);
    await wrapper.findAll("button").find((b) => b.text() === "Apply & restart").trigger("click");
    await flushPromises();
    expect(compute.setComputeGpu).toHaveBeenCalledWith("GPU-3060");
    expect(desktop.useAccelerator).toHaveBeenCalledWith("cuda");
  });

  it("reads the stored GPU back when the restart after Apply fails", async () => {
    const desktop = installDesktop({
      bundled: { accel: "cpu", label: "Built-in (CPU)", active: false },
      items: [{ accel: "cuda", label: "NVIDIA GPU (CUDA)", installed: true, active: true, recommended: true }],
    });
    desktop.useAccelerator.mockRejectedValue(new Error("restart failed"));
    compute.getComputeGpus
      .mockResolvedValueOnce(gpuAnswer())
      .mockResolvedValue(gpuAnswer({ selected: "GPU-3060" }));
    const wrapper = mount(ComputeSection, { props: { view: "compute" } });
    await flushPromises();
    await wrapper.find('input[value="GPU-3060"]').setValue(true);
    const apply = () => wrapper.findAll("button").find((b) => b.text() === "Apply & restart");
    await apply().trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("Could not change the GPU.");
    // Stored already: nothing is left staged to apply twice.
    expect(apply().attributes("disabled")).toBeDefined();
  });

  it("disables the VRAM limit when the settings it saves into cannot be read", async () => {
    compute.getUserConfig.mockReset().mockRejectedValue(new Error("offline"));
    const wrapper = mount(ComputeSection, { props: { view: "compute" } });
    await flushPromises();
    expect(wrapper.text()).toContain("Failed to load the sharing settings.");
    expect(wrapper.findComponent({ name: "v-slider" }).attributes("disabled")).toBe("true");
    // The error stands alone: no 2 GB floor and no "Loading…" that never ends.
    expect(wrapper.find(".vram-meta").text()).toBe("");
    // Nor the run-alone switch: its default is not the stored value.
    const sw = wrapper.findAllComponents({ name: "v-switch" }).find(
      (c) => c.attributes("aria-label") === "Run a workflow alone after it runs out of memory",
    );
    expect(sw.attributes("disabled")).toBe("true");
  });

  // The card's size comes from the progress poll, which can take seconds on a
  // large library. Until it lands the row's refs hold the 2 GB floor, which is
  // neither the stored limit nor the card's range.
  it("shows no VRAM limit until the card's size arrives, then the stored one", async () => {
    let answerPoll;
    const poll = new Promise((resolve) => {
      answerPoll = resolve;
    });
    apiClient.get.mockImplementation((url) =>
      url === "/workers/progress" ? poll : Promise.resolve({ data: {} }),
    );
    try {
      const wrapper = mount(ComputeSection, { props: { view: "compute" } });
      await flushPromises();
      expect(wrapper.find(".vram-value").text()).toBe("—");
      expect(wrapper.find(".vram-meta").text()).toBe("Loading…");
      expect(wrapper.findComponent({ name: "v-slider" }).attributes("disabled")).toBe("true");

      answerPoll({ data: { process: { vram_total_gb: 24 } } });
      await flushPromises();
      expect(wrapper.find(".vram-value").text()).toBe("8 GB");
      expect(wrapper.find(".vram-meta").text()).toBe("max 22 GB");
      expect(compute.patchUserConfig).not.toHaveBeenCalled();
    } finally {
      apiClient.get.mockReset().mockResolvedValue({ data: {} });
    }
  });

  it("writes the run-alone switch through the user config", async () => {
    const wrapper = mount(ComputeSection, { props: { view: "compute" } });
    await flushPromises();
    const sw = wrapper.findAllComponents({ name: "v-switch" }).find(
      (c) => c.attributes("aria-label") === "Run a workflow alone after it runs out of memory",
    );
    expect(sw).toBeDefined();
    sw.vm.$emit("update:modelValue", false);
    await flushPromises();
    expect(compute.patchUserConfig).toHaveBeenCalledWith({ auto_exclusive_after_oom: false });
  });

  // Closing Settings unmounts the pane, so a limit moved just before the
  // close is still inside the save's debounce.
  it("saves a VRAM limit still waiting to save when Settings closes", async () => {
    const wrapper = mount(ComputeSection, { props: { view: "compute", open: true } });
    await flushPromises();
    vi.useFakeTimers();
    try {
      wrapper.findComponent({ name: "v-slider" }).vm.$emit("update:modelValue", 6);
      await nextTick();
      expect(compute.patchUserConfig).not.toHaveBeenCalled();

      wrapper.unmount();
      expect(compute.patchUserConfig.mock.calls).toEqual([[{ max_vram_gb: 6 }]]);
    } finally {
      vi.useRealTimers();
    }
  });

  // With the pane gone, its own error line is drawn nowhere.
  it("says so in a notice when that save fails after Settings has closed", async () => {
    setActivePinia(createPinia());
    const notices = useNoticeStore();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    compute.patchUserConfig.mockRejectedValue(new Error("offline"));
    const wrapper = mount(ComputeSection, { props: { view: "compute", open: true } });
    await flushPromises();
    vi.useFakeTimers();
    try {
      wrapper.findComponent({ name: "v-slider" }).vm.$emit("update:modelValue", 6);
      await nextTick();
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
    await flushPromises();

    expect(notices.notices.map(({ level, text }) => ({ level, text }))).toEqual([
      { level: "error", text: "Could not save the VRAM limit." },
    ]);
    expect(warn).toHaveBeenCalledWith("Could not save the VRAM limit.", expect.any(Error));
    warn.mockRestore();
  });

  // While the pane is open its own error line says it; a notice would say it twice.
  it("shows a failed VRAM limit save in the pane, not in a notice, while Settings is open", async () => {
    setActivePinia(createPinia());
    const notices = useNoticeStore();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    compute.patchUserConfig.mockRejectedValue(new Error("offline"));
    const wrapper = mount(ComputeSection, { props: { view: "compute", open: true } });
    await flushPromises();
    vi.useFakeTimers();
    try {
      wrapper.findComponent({ name: "v-slider" }).vm.$emit("update:modelValue", 6);
      await vi.advanceTimersByTimeAsync(500);
    } finally {
      vi.useRealTimers();
    }
    await flushPromises();

    expect(wrapper.find(".vram-err").text()).toBe("Failed to update VRAM budget.");
    expect(notices.notices).toEqual([]);
    warn.mockRestore();
    wrapper.unmount();
  });
});

// The Server pane's API reference link: the one section a browser session
// sees, and the Guide's way to the API reference.
describe("Server › API reference", () => {
  beforeEach(() => {
    delete window.pixlstashDesktop;
  });

  const titles = (wrapper) =>
    wrapper.findAll(".s-section__title").map((t) => t.text());

  it("is the whole pane in a browser, and opens the server's /scalar", async () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    try {
      const wrapper = mount(ComputeSection, { props: { view: "backend" } });
      await flushPromises();
      expect(titles(wrapper)).toEqual(["API"]);
      expect(wrapper.find(".compute-links").exists()).toBe(false);
      await wrapper.find('[data-guide="api.reference"]').trigger("click");
      expect(open).toHaveBeenCalledWith("/scalar", "_blank", "noopener");
    } finally {
      open.mockRestore();
    }
  });

  it("sits below remote access and desktop on the desktop", async () => {
    const desktop = installDesktop({ runtime: null, accelerators: [] });
    desktop.getServerSettings = vi
      .fn()
      .mockResolvedValue({ enabled: false, port: 9537, ssl: false, urls: [] });
    desktop.getDesktopPrefs = vi
      .fn()
      .mockResolvedValue({ hideToTrayOnClose: true, shellCommand: null });
    const wrapper = mount(ComputeSection, { props: { view: "backend" } });
    await flushPromises();
    expect(titles(wrapper)).toEqual(["Remote access", "Desktop", "API"]);
    expect(wrapper.find('[data-guide="api.reference"]').exists()).toBe(true);
  });
});

// A row's label is a plain div beside its control, so it does not name the
// control. Each switch, radio and text box carries its own name, or a screen
// reader reads an anonymous "switch" with no hint of what it turns on.
describe("Every Server and Compute row control has a name", () => {
  // The Vuetify stubs keep their bound attrs on the root element.
  const controls = (wrapper) =>
    wrapper.findAll(".s-row").flatMap((row) => [
      ...row.findAllComponents({ name: "v-switch" }).map((sw) => ({
        row: row.find(".s-row__label").text(),
        name: sw.attributes("aria-label"),
      })),
      ...row.findAll("input").map((input) => ({
        row: row.find(".s-row__label").text(),
        name: input.attributes("aria-label"),
      })),
    ]);

  it("names the Remote access and Desktop switches and the port box", async () => {
    const desktop = installDesktop({ runtime: null, accelerators: [] });
    desktop.getServerSettings = vi
      .fn()
      .mockResolvedValue({ enabled: true, port: 9537, ssl: false, urls: [] });
    desktop.getDesktopPrefs = vi
      .fn()
      .mockResolvedValue({ hideToTrayOnClose: true, shellCommand: false });
    const wrapper = mount(ComputeSection, { props: { view: "backend" } });
    await flushPromises();
    expect(controls(wrapper)).toEqual([
      { row: "Enable server", name: "Enable server" },
      { row: "Port", name: "Port" },
      { row: "Use HTTPS (SSL)", name: "Use HTTPS (SSL)" },
      { row: "Hide to tray on close", name: "Hide to tray on close" },
      { row: "Shell command", name: "Shell command" },
    ]);
  });

  it("names each GPU choice after its row", async () => {
    compute.getComputeGpus.mockReset().mockResolvedValue(gpuAnswer());
    compute.getUserConfig
      .mockReset()
      .mockResolvedValue({ auto_exclusive_after_oom: true, max_vram_gb: 8 });
    delete window.pixlstashDesktop;
    const wrapper = mount(ComputeSection, { props: { view: "compute" } });
    await flushPromises();
    const radios = wrapper
      .findAll(".s-row")
      .filter((row) => row.find('input[name="gpu-pick"]').exists())
      .map((row) => ({
        row: row.find(".s-row__label").text(),
        name: row.find('input[name="gpu-pick"]').attributes("aria-label"),
      }));
    expect(radios).toEqual([
      { row: "Auto", name: "Auto" },
      { row: GPU_4090.name, name: GPU_4090.name },
      { row: GPU_3060.name, name: GPU_3060.name },
      { row: GPU_UHD.name, name: GPU_UHD.name },
    ]);
  });
});

describe("ComputeSection remote access", () => {
  // The owner has a login, and remote access is on over port 9537. The port
  // check answers "in use" either way: our own listener holds it, or another app.
  async function mountServer(settings) {
    apiClient.get.mockResolvedValue({ data: { username: "owner", has_password: true } });
    const desktop = installDesktop({ runtime: null, accelerators: [] });
    desktop.getServerSettings = vi
      .fn()
      .mockResolvedValue({ enabled: true, port: 9537, ssl: false, ...settings });
    desktop.checkServerPort = vi.fn().mockResolvedValue({ available: false, code: "EADDRINUSE" });
    const wrapper = mount(ComputeSection, { props: { view: "backend" } });
    await flushPromises();
    vi.advanceTimersByTime(300);
    await flushPromises();
    return wrapper;
  }

  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
    apiClient.get.mockResolvedValue({ data: {} });
  });

  it("says why it is off when another app holds the port", async () => {
    const wrapper = await mountServer({ urls: [], portError: "EADDRINUSE" });
    expect(wrapper.findAll(".settings-error").map((line) => line.text())).toEqual([
      "Remote access is enabled but not active. Port 9537 is already in use by another app. " +
        "Pick a different port, or free this one and restart PixlStash.",
    ]);
    expect(wrapper.find(".server-urls").exists()).toBe(false);
    expect(wrapper.find(".server-port-control").text()).toContain(
      "Port 9537 is already in use by another app. Pick a different port.",
    );
  });

  it("shows the address, and no warning, while our own listener holds the port", async () => {
    const wrapper = await mountServer({ urls: ["http://192.0.2.7:9537"], portError: null });
    expect(wrapper.find(".settings-error").exists()).toBe(false);
    expect(wrapper.find(".server-port-control").text()).not.toContain("already in use");
    expect(wrapper.find(".server-urls").text()).toContain("http://192.0.2.7:9537");
  });
});
