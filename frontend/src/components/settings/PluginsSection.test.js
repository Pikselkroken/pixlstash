// Settings › Plugins (#3297): the published catalogue, one-click install, and
// pip's answer shown only when an installed package would change.
//
// The install routes are on the §16.3 locality tier, so a remote owner reads
// the catalogue with `can_install: false`: no Install button, and no call to
// the install status route, which would answer 403.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

const getPluginCatalogue = vi.fn();
const getPluginInstall = vi.fn();
const installPlugin = vi.fn();

vi.mock("../../api/plugins", () => ({
  getPluginCatalogue: (...a) => getPluginCatalogue(...a),
  getPluginInstall: (...a) => getPluginInstall(...a),
  installPlugin: (...a) => installPlugin(...a),
}));

import PluginsSection from "./PluginsSection.vue";

const globalOpts = {
  global: {
    stubs: { "v-icon": true, "v-progress-linear": true, Tooltip: true },
  },
};

const SEPIA = {
  kind: "image",
  name: "sepia",
  display_name: "Sepia",
  summary: "Warm brown tones.",
  author: "Test Author",
  license: "MIT",
  installed: false,
  problem: null,
};
const BOORU = {
  kind: "captioning",
  name: "booru_plugin",
  display_name: "Booru tagger",
  summary: "Booru-style tags.",
  author: "",
  license: "",
  installed: false,
  problem: null,
};
const BLUR = { ...SEPIA, name: "blur", display_name: "Blur", installed: true };

function catalogue(overrides = {}) {
  return {
    plugins: [SEPIA, BOORU, BLUR],
    can_install: true,
    ...overrides,
  };
}

function idle(overrides = {}) {
  return { status: "idle", pending_restart: [], ...overrides };
}

async function mountPane() {
  const wrapper = mount(PluginsSection, { props: { open: true }, ...globalOpts });
  await flushPromises();
  return wrapper;
}

function rowNames(wrapper) {
  return wrapper
    .findAll(".pl-row")
    .map((row) => row.attributes("data-testid").replace("plugin-row-", ""));
}

beforeEach(() => {
  getPluginCatalogue.mockReset().mockResolvedValue(catalogue());
  getPluginInstall.mockReset().mockResolvedValue(idle());
  installPlugin.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("PluginsSection", () => {
  it("lists the catalogue and filters it by kind and by text", async () => {
    const wrapper = await mountPane();

    expect(rowNames(wrapper)).toEqual(["sepia", "booru_plugin", "blur"]);
    expect(
      wrapper.findAll(".seg__opt").map((o) => o.text()),
    ).toEqual(["All 3", "Captioning 1", "Filters 2", "Installed 1"]);
    expect(wrapper.find("[data-testid='plugin-installed-blur']").exists()).toBe(
      true,
    );
    expect(wrapper.find("[data-testid='plugin-install-blur']").exists()).toBe(
      false,
    );

    await wrapper.findAll(".seg__opt")[1].trigger("click");
    expect(rowNames(wrapper)).toEqual(["booru_plugin"]);

    await wrapper.findAll(".seg__opt")[0].trigger("click");
    await wrapper.find("input").setValue("warm");
    expect(rowNames(wrapper)).toEqual(["sepia", "blur"]);
  });

  it("gives a remote session no Install button, and says why", async () => {
    getPluginCatalogue.mockResolvedValue(catalogue({ can_install: false }));
    const wrapper = await mountPane();

    expect(rowNames(wrapper)).toEqual(["sepia", "booru_plugin", "blur"]);
    expect(wrapper.find("[data-testid^='plugin-install-']").exists()).toBe(
      false,
    );
    expect(wrapper.text()).toContain("allow_remote_host_ops");
    expect(getPluginInstall).not.toHaveBeenCalled();
  });

  it("installs with one click and polls until it is done", async () => {
    vi.useFakeTimers();
    installPlugin.mockResolvedValue({
      status: "running",
      name: "sepia",
      step: "fetching",
      pending_restart: [],
    });
    getPluginInstall.mockResolvedValueOnce(idle()).mockResolvedValueOnce({
      status: "done",
      name: "sepia",
      plugin_installed: true,
      changes: [],
      pending_restart: [],
    });
    const wrapper = await mountPane();

    await wrapper.find("[data-testid='plugin-install-sepia']").trigger("click");
    await flushPromises();
    expect(installPlugin).toHaveBeenCalledWith("sepia", {});
    expect(wrapper.find("[data-testid='plugin-row-sepia']").text()).toContain(
      "Downloading…",
    );
    // A second install cannot start while one runs.
    expect(
      wrapper.find("[data-testid='plugin-install-booru_plugin']").attributes(),
    ).toHaveProperty("disabled");

    await vi.advanceTimersByTimeAsync(1000);
    await flushPromises();
    expect(
      wrapper.find("[data-testid='plugin-installed-sepia']").exists(),
    ).toBe(true);
    expect(wrapper.find("[data-testid='plugins-restart-bar']").exists()).toBe(
      false,
    );
  });

  it("keeps polling after one status request fails", async () => {
    vi.useFakeTimers();
    installPlugin.mockResolvedValue({
      status: "running",
      name: "sepia",
      step: "fetching",
      pending_restart: [],
    });
    getPluginInstall
      .mockResolvedValueOnce(idle())
      .mockRejectedValueOnce(new Error("Network Error"))
      .mockResolvedValueOnce({
        status: "done",
        name: "sepia",
        plugin_installed: true,
        changes: [],
        pending_restart: [],
      });
    const wrapper = await mountPane();

    await wrapper.find("[data-testid='plugin-install-sepia']").trigger("click");
    await flushPromises();
    await vi.advanceTimersByTimeAsync(1000);
    await flushPromises();
    await vi.advanceTimersByTimeAsync(1000);
    await flushPromises();
    expect(
      wrapper.find("[data-testid='plugin-installed-sepia']").exists(),
    ).toBe(true);
  });

  it("lists the packages and sends every key back", async () => {
    installPlugin.mockResolvedValueOnce({
      status: "needs_confirmation",
      name: "sepia",
      changes: [
        {
          name: "torch",
          version: "9.9.9",
          installed: "2.4.0",
          moves: true,
          url: null,
          key: "torch==9.9.9 --hash=sha256:test-hash",
        },
        {
          name: "tinylib",
          version: "1.0",
          installed: null,
          moves: false,
          url: null,
          key: "tinylib==1.0",
        },
      ],
      options: [],
      pending_restart: [],
    });
    installPlugin.mockResolvedValue({
      status: "running",
      name: "sepia",
      pending_restart: [],
    });
    const wrapper = await mountPane();

    await wrapper.find("[data-testid='plugin-install-sepia']").trigger("click");
    await flushPromises();
    const panel = wrapper.find("[data-testid='plugin-confirm-sepia']");
    expect(panel.exists()).toBe(true);
    expect(panel.text()).toContain("Replaces torch");
    expect(panel.text()).toContain("2.4.0 →");
    expect(panel.text()).toContain("new");
    expect(wrapper.find("[data-testid='plugin-confirm-booru_plugin']").exists())
      .toBe(false);

    await panel.find("[data-testid='plugin-confirm-all']").trigger("click");
    expect(installPlugin).toHaveBeenLastCalledWith("sepia", {
      accept: ["torch==9.9.9 --hash=sha256:test-hash", "tinylib==1.0"],
    });
  });

  it("asks before it installs a package that replaces nothing", async () => {
    installPlugin.mockResolvedValueOnce({
      status: "needs_confirmation",
      name: "sepia",
      changes: [
        {
          name: "opencv-python-headless",
          version: "4.0",
          installed: null,
          moves: false,
          url: null,
          key: "opencv-python-headless==4.0",
        },
      ],
      options: [],
      pending_restart: [],
    });
    const wrapper = await mountPane();

    await wrapper.find("[data-testid='plugin-install-sepia']").trigger("click");
    await flushPromises();
    const panel = wrapper.find("[data-testid='plugin-confirm-sepia']");
    expect(panel.text()).toContain("Installs opencv-python-headless");
    expect(panel.text()).not.toContain("can stop it starting");
  });

  it("skips the packages, or cancels, from the same panel", async () => {
    installPlugin.mockResolvedValue({
      status: "needs_confirmation",
      name: "sepia",
      changes: [
        {
          name: "lib",
          version: "1.0",
          installed: null,
          moves: false,
          url: "https://example.invalid/lib.whl",
          key: "lib @ https://example.invalid/lib.whl",
        },
      ],
      options: ["--extra-index-url https://example.invalid/simple"],
      pending_restart: [],
    });
    const wrapper = await mountPane();

    await wrapper.find("[data-testid='plugin-install-sepia']").trigger("click");
    await flushPromises();
    const panel = wrapper.find("[data-testid='plugin-confirm-sepia']");
    expect(panel.text()).toContain("Installs lib from outside PyPI");
    expect(panel.text()).toContain("https://example.invalid/lib.whl");
    expect(panel.text()).toContain("--extra-index-url");

    await panel.find("[data-testid='plugin-confirm-skip']").trigger("click");
    expect(installPlugin).toHaveBeenLastCalledWith("sepia", {
      skipPackages: true,
    });
    await flushPromises();

    await wrapper
      .find("[data-testid='plugin-confirm-cancel']")
      .trigger("click");
    expect(wrapper.find("[data-testid='plugin-confirm-sepia']").exists()).toBe(
      false,
    );
  });

  it("shows one restart bar for every plugin that waits on a restart", async () => {
    getPluginInstall.mockResolvedValue(
      idle({ pending_restart: ["Booru tagger", "Other tagger"] }),
    );
    const wrapper = await mountPane();

    const bar = wrapper.find("[data-testid='plugins-restart-bar']");
    expect(bar.text()).toContain("Booru tagger and Other tagger load after a restart.");
    // Headless: no desktop bridge, so it says what to do instead of a button.
    expect(bar.text()).toContain("Restart PixlStash to load them.");
    expect(wrapper.find("[data-testid='plugins-restart']").exists()).toBe(false);
  });

  it("does not restart while an install runs, nor install while it restarts", async () => {
    // The desktop bridge is read when the pane's module loads.
    let restarted;
    window.pixlstashDesktop = {
      listAccelerators: vi
        .fn()
        .mockResolvedValue({ bundled: { active: true } }),
      useAccelerator: vi.fn(
        () => new Promise((resolve) => (restarted = resolve)),
      ),
    };
    vi.resetModules();
    const { default: Pane } = await import("./PluginsSection.vue");
    try {
      getPluginInstall.mockResolvedValue(
        idle({
          status: "running",
          name: "sepia",
          pending_restart: ["Booru tagger"],
        }),
      );
      let wrapper = mount(Pane, { props: { open: true }, ...globalOpts });
      await flushPromises();
      // A restart now would stop the server under the running install.
      expect(
        wrapper.find("[data-testid='plugins-restart']").attributes(),
      ).toHaveProperty("disabled");
      wrapper.unmount();

      getPluginInstall.mockResolvedValue(
        idle({ pending_restart: ["Booru tagger"] }),
      );
      wrapper = mount(Pane, { props: { open: true }, ...globalOpts });
      await flushPromises();
      await wrapper.find("[data-testid='plugins-restart']").trigger("click");
      await flushPromises();
      expect(
        wrapper.find("[data-testid='plugin-install-sepia']").attributes(),
      ).toHaveProperty("disabled");
      restarted();
      await flushPromises();
      expect(
        wrapper.find("[data-testid='plugin-install-sepia']").attributes(),
      ).not.toHaveProperty("disabled");
      wrapper.unmount();
    } finally {
      delete window.pixlstashDesktop;
      vi.resetModules();
    }
  });

  it("shows why the catalogue could not be read", async () => {
    getPluginCatalogue.mockRejectedValue({
      response: { data: { detail: "Could not download the plugins repository." } },
    });
    const wrapper = await mountPane();

    expect(wrapper.find("[role='alert']").text()).toBe(
      "Could not download the plugins repository.",
    );
    expect(wrapper.find(".pl-list").exists()).toBe(false);
  });
});
