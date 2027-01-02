// The "Every library" switch in the API token table (#1787).
//
// A token works only in the library it was made in unless the owner says
// otherwise, and the server lets only the owner's own session on the local
// network say so. The table has to agree with that before the request is
// made: no column with one library, no usable switch on a share link or for a
// caller the server would refuse, and a refused change must not be left
// showing as made.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { nextTick, reactive } from "vue";

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return { isReadOnly: ref(false), API_BASE_URL: "http://127.0.0.1:9537/api/v1" };
});
vi.mock("../../api/config", () => ({
  getUserConfig: vi.fn(async () => ({ data: {} })),
  patchUserConfig: vi.fn(async () => ({ data: {} })),
}));

const setTokenLibraries = vi.fn();
vi.mock("../../api/users", () => ({
  getAuthState: vi.fn(async () => ({ username: "owner", has_password: true })),
  changePassword: vi.fn(),
  listTokens: vi.fn(async () => [
    { id: 1, description: "agent", scope: "ALL", resource_type: null, all_libraries: false },
    { id: 2, description: "share", scope: "READ", resource_type: "picture_set", resource_id: 3, all_libraries: false },
    { id: 3, description: "ComfyUI link", scope: "ALL", resource_type: null, all_libraries: false, source_bound: true },
    { id: 4, description: "ComfyUI link", scope: "COMFYUI", resource_type: null, all_libraries: false, source_bound: true },
  ]),
  createToken: vi.fn(),
  patchToken: vi.fn(),
  deleteToken: vi.fn(),
  setTokenLibraries: (...args) => setTokenLibraries(...args),
  uploadWatermark: vi.fn(),
  deleteWatermark: vi.fn(),
}));
vi.mock("../../api/pictureSets", () => ({ listPictureSets: vi.fn(async () => []) }));
vi.mock("../../api/projects", () => ({ listProjects: vi.fn(async () => []) }));
vi.mock("../../api/characters", () => ({ listCharacters: vi.fn(async () => []) }));
vi.mock("../../utils/clipboard", () => ({ copyText: vi.fn() }));
const prefs = vi.hoisted(() => ({ publicUrl: null }));
vi.mock("../../stores/useUserPrefsStore", () => ({
  useUserPrefsStore: () => prefs,
}));

const store = reactive({ libraries: [], canManage: true });
vi.mock("../../stores/useLibrariesStore", () => ({
  useLibrariesStore: () => store,
}));

vi.mock("vuetify/components", () => ({
  VSwitch: {
    name: "v-switch",
    props: ["modelValue", "disabled"],
    emits: ["update:modelValue"],
    template:
      '<button role="switch" :aria-checked="String(!!modelValue)" :disabled="disabled" @click="$emit(\'update:modelValue\', !modelValue)" />',
  },
  VTooltip: {
    name: "VTooltip",
    props: ["text"],
    setup: (_p, { slots }) => () => slots.default?.(),
  },
}));

import AccountSection from "./AccountSection.vue";
import Tooltip from "../widgets/Tooltip.vue";
import { createToken, getAuthState } from "../../api/users";
import { listCharacters } from "../../api/characters";
import { listPictureSets } from "../../api/pictureSets";

const stubs = {
  VIcon: true,
  "v-icon": true,
  AppDialog: true,
  AppSelect: true,
  AppInput: true,
  AppButton: true,
  ConnectAgentDialog: true,
};

async function table() {
  const wrapper = mount(AccountSection, { props: { open: true }, global: { stubs } });
  for (let i = 0; i < 4; i += 1) await nextTick();
  return wrapper;
}

// The first switch in a row is "Every library"; the second is the watermark.
const librarySwitch = (wrapper, row) =>
  wrapper.findAll("tbody tr")[row].findAll('[role="switch"]')[0];
// What hovering that row's switch says. Read off the tip rather than the
// page: a tip draws nothing until it is hovered.
const lockedReason = (wrapper, row) =>
  wrapper.findAll("tbody tr")[row].findComponent(Tooltip).props("text");

beforeEach(() => {
  setTokenLibraries.mockReset();
  setTokenLibraries.mockResolvedValue({ all_libraries: true });
  store.libraries = [{ uuid: "a" }, { uuid: "b" }];
  store.canManage = true;
});

describe("the Every library switch", () => {
  it("has no column while there is only one library", async () => {
    store.libraries = [{ uuid: "a" }];
    const wrapper = await table();

    expect(wrapper.find("thead").text()).not.toMatch(/every library/i);
    // Only the watermark and strip-metadata switches are left on each row.
    expect(wrapper.findAll("tbody tr")[0].findAll('[role="switch"]')).toHaveLength(2);
  });

  it("widens the token it is on, and shows it", async () => {
    const wrapper = await table();
    expect(wrapper.find("thead").text()).toMatch(/every library/i);

    await librarySwitch(wrapper, 0).trigger("click");
    await nextTick();

    expect(setTokenLibraries).toHaveBeenCalledWith(1, true);
    expect(librarySwitch(wrapper, 0).attributes("aria-checked")).toBe("true");

    // And off again pins it, rather than asking for the same thing twice.
    await librarySwitch(wrapper, 0).trigger("click");
    await nextTick();
    expect(setTokenLibraries).toHaveBeenLastCalledWith(1, false);
  });

  it("is locked on a share link, and says why", async () => {
    const wrapper = await table();

    expect(librarySwitch(wrapper, 0).attributes("disabled")).toBeUndefined();
    expect(librarySwitch(wrapper, 1).attributes("disabled")).toBeDefined();
    expect(lockedReason(wrapper, 1)).toMatch(/share link stays/i);
    expect(lockedReason(wrapper, 0)).toBe("");
  });

  it("is locked on a full-access ComfyUI link key from before the ComfyUI scope", async () => {
    const wrapper = await table();

    expect(librarySwitch(wrapper, 2).attributes("disabled")).toBeDefined();
    expect(lockedReason(wrapper, 2)).toMatch(/Link ComfyUI again/i);
  });

  it("works on the ComfyUI link key, which is named for what it reaches", async () => {
    const wrapper = await table();

    expect(wrapper.findAll("tbody tr")[3].text()).toContain("ComfyUI nodes");
    expect(librarySwitch(wrapper, 3).attributes("disabled")).toBeUndefined();
    expect(lockedReason(wrapper, 3)).toBe("");
    await librarySwitch(wrapper, 3).trigger("click");
    await nextTick();
    expect(setTokenLibraries).toHaveBeenCalledWith(4, true);
  });

  it("is locked for a caller the server would refuse, and says why", async () => {
    store.canManage = false;
    const wrapper = await table();

    expect(librarySwitch(wrapper, 0).attributes("disabled")).toBeDefined();
    expect(lockedReason(wrapper, 0)).toMatch(/local network/i);
  });

  it("goes back to off when the change is refused, with the reason", async () => {
    setTokenLibraries.mockRejectedValue({
      response: { data: { detail: "a token cannot" } },
    });
    const wrapper = await table();

    await librarySwitch(wrapper, 0).trigger("click");
    for (let i = 0; i < 3; i += 1) await nextTick();

    expect(librarySwitch(wrapper, 0).attributes("aria-checked")).toBe("false");
    expect(wrapper.find(".account-tokens-error").text()).toMatch(/a token cannot/);
  });
});

// A share link starts from the public URL set in Privacy & sharing, read off
// the prefs store, and never doubles the slash the path starts with.
describe("the share link", () => {
  async function shareLink(publicUrl) {
    prefs.publicUrl = publicUrl;
    const wrapper = mount(AccountSection, {
      props: { open: true },
      global: {
        stubs: { ...stubs, AppDialog: { template: "<div><slot /></div>" } },
      },
    });
    for (let i = 0; i < 4; i += 1) await nextTick();
    wrapper.vm.tokenScope = "READ";
    wrapper.vm.newlyCreatedToken = "example-token";
    await nextTick();
    const text = wrapper.find(".account-token-value--url").text();
    wrapper.unmount();
    prefs.publicUrl = null;
    return text;
  }

  it("uses the public URL, trimmed of spaces and a trailing slash", async () => {
    expect(await shareLink(" https://share.example.com/ ")).toBe(
      "https://share.example.com/?token=example-token",
    );
  });

  it("falls back to this page's address without one", async () => {
    expect(await shareLink(null)).toBe(
      `${window.location.origin}/?token=example-token`,
    );
  });
});

// A read-only share with no resource chosen reads the whole library. The form
// and the reveal have to say so, and the link must not open on the page that
// happened to be behind Settings, which looks like a share of that set.
describe("a read-only share made from Settings", () => {
  async function createShare(resource) {
    createToken.mockResolvedValue({ token: "example-token" });
    window.history.pushState({}, "", "/set/10");
    const wrapper = mount(AccountSection, {
      props: { open: true },
      global: {
        stubs: { ...stubs, AppDialog: { template: "<div><slot /></div>" } },
      },
    });
    for (let i = 0; i < 4; i += 1) await nextTick();
    wrapper.vm.tokenScope = "READ";
    await nextTick();
    if (resource) {
      wrapper.vm.tokenResourceType = resource.type;
      await nextTick();
      wrapper.vm.tokenResourceId = resource.id;
      await nextTick();
    }
    const formText = wrapper.find(".account-token-form").text();
    await wrapper.vm.createUserToken();
    await nextTick();
    const url = wrapper.find(".account-token-value--url").text();
    const reveal = wrapper.find(".account-token-reveal").text();
    wrapper.unmount();
    window.history.pushState({}, "", "/");
    return { formText, url, reveal };
  }

  it("says in the form that no resource means the whole library", async () => {
    const { formText } = await createShare(null);
    expect(formText).toMatch(/whole library/i);
  });

  it("opens a whole-library link on the front page and names what it shares", async () => {
    const { url, reveal } = await createShare(null);
    expect(url).toBe(`${window.location.origin}/?token=example-token`);
    expect(reveal).toMatch(/your whole library/i);
    expect(reveal).not.toMatch(/selected resource/i);
  });

  it("opens a set link on that set, whatever page was behind Settings", async () => {
    const { formText, url, reveal } = await createShare({ type: "picture_set", id: 7 });
    expect(formText).not.toMatch(/whole library/i);
    expect(url).toBe(`${window.location.origin}/set/7?token=example-token`);
    expect(reveal).toMatch(/the chosen picture set/i);
  });

  it("opens a character or project link on its own page", async () => {
    expect((await createShare({ type: "character", id: 4 })).url).toBe(
      `${window.location.origin}/character/4?token=example-token`,
    );
    expect((await createShare({ type: "project", id: 2 })).url).toBe(
      `${window.location.origin}/project/2?token=example-token`,
    );
  });
});

// The form sends a resource type and an id. A slow list of sets that lands
// after "Character" was chosen would pair a set's name with a person's id.
describe("the list of what a share link can cover", () => {
  async function openForm() {
    const wrapper = mount(AccountSection, {
      props: { open: true },
      global: {
        stubs: { ...stubs, AppDialog: { template: "<div><slot /></div>" } },
      },
    });
    for (let i = 0; i < 4; i += 1) await nextTick();
    wrapper.vm.tokenScope = "READ";
    await nextTick();
    return wrapper;
  }

  it("keeps the newest type's list when an older one lands late", async () => {
    let landSets;
    listPictureSets.mockReturnValueOnce(
      new Promise((resolve) => {
        landSets = resolve;
      }),
    );
    listCharacters.mockResolvedValueOnce([{ id: 3, name: "Ada" }]);
    const wrapper = await openForm();

    wrapper.vm.tokenResourceType = "picture_set";
    await nextTick();
    wrapper.vm.tokenResourceType = "character";
    await flushPromises();
    expect(wrapper.vm.shareResourceOptions).toEqual([{ id: 3, label: "Ada" }]);

    landSets([{ id: 3, name: "Holiday" }]);
    await flushPromises();
    expect(wrapper.vm.shareResourceOptions).toEqual([{ id: 3, label: "Ada" }]);
    expect(wrapper.vm.shareResourceLoading).toBe(false);
    wrapper.unmount();
  });

  it("says why when the list cannot be read", async () => {
    listPictureSets.mockRejectedValueOnce({
      response: { status: 500, data: { detail: "The library is busy" } },
    });
    const wrapper = await openForm();

    wrapper.vm.tokenResourceType = "picture_set";
    await flushPromises();

    expect(wrapper.vm.shareResourceOptions).toEqual([]);
    expect(wrapper.vm.tokensError).toMatch(/Couldn't read the list.*library is busy/);
    wrapper.unmount();
  });
});

// The date field gives a bare day, and the server reads a bare day as UTC.
it("ends a token at the end of the chosen day on this device", async () => {
  vi.stubEnv("TZ", "America/New_York");
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-03-11T00:00:00Z") });
  try {
    createToken.mockClear();
    createToken.mockResolvedValue({ token: "example-token" });
    const wrapper = await table();
    wrapper.vm.tokenExpiresAt = "2026-03-10";
    await wrapper.vm.createUserToken();
    expect(createToken).toHaveBeenCalledWith(
      expect.objectContaining({ expires_at: "2026-03-11T03:59:59.000Z" }),
    );
    wrapper.unmount();
  } finally {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  }
});

describe("the password form on an account without a username", () => {
  it("says before the update that it signs you out", async () => {
    getAuthState.mockResolvedValueOnce({ username: null, has_password: false });
    expect((await table()).text()).toMatch(/signs you out.*a username you choose/);
  });

  it("says nothing of the kind when there is a username", async () => {
    expect((await table()).text()).not.toMatch(/signs you out/);
  });
});
