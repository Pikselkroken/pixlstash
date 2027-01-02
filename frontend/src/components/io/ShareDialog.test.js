// The "Remove location and generation data" box in the share dialog (#3143).
//
// A new link removes metadata unless the owner unticks the box, the box
// remembers the last choice, and a file the server cannot clean (a video) has
// the box greyed and off, so the link never claims a removal that does not
// happen.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import { nextTick } from "vue";

vi.mock("../../utils/apiClient", () => ({ API_BASE_URL: "http://127.0.0.1:9537/api/v1" }));
vi.mock("../../api/config", () => ({ patchUserConfig: vi.fn(async () => ({})) }));
const createToken = vi.fn(async () => ({ token: "test-token" }));
vi.mock("../../api/users", () => ({ createToken: (...a) => createToken(...a) }));

import ShareDialog from "./ShareDialog.vue";

const stubs = {
  AppDialog: { template: "<div><slot /><slot name='footer' /></div>" },
  AppInput: true,
  AppButton: {
    emits: ["click"],
    template: "<button class='btn' @click=\"$emit('click')\"><slot /></button>",
  },
  "v-checkbox": {
    props: ["modelValue", "label", "disabled"],
    emits: ["update:modelValue"],
    template:
      "<button role='checkbox' :aria-label='label' :aria-checked='String(!!modelValue)' :disabled='disabled' @click=\"$emit('update:modelValue', !modelValue)\" />",
  },
};

async function dialog(props) {
  const wrapper = mount(ShareDialog, {
    props: { modelValue: false, resourceType: "picture", resourceId: 7, ...props },
    global: { stubs },
  });
  await wrapper.setProps({ modelValue: true });
  await nextTick();
  return wrapper;
}

const stripBox = (wrapper) =>
  wrapper.find('[aria-label="Remove location and generation data"]');

async function create(wrapper) {
  const button = wrapper.findAll("button.btn").find((b) => b.text() === "Create link");
  await button.trigger("click");
  for (let i = 0; i < 3; i += 1) await nextTick();
  return createToken.mock.calls.at(-1)[0];
}

beforeEach(() => {
  createToken.mockClear();
  localStorage.clear();
});

describe("the remove-metadata box", () => {
  it("is ticked for a new link, and the link asks for the strip", async () => {
    const wrapper = await dialog({ resourceFormat: "png" });
    expect(stripBox(wrapper).attributes("aria-checked")).toBe("true");
    expect((await create(wrapper)).strip_metadata).toBe(true);
  });

  it("is offered for a JPEG that holds a second image", async () => {
    const wrapper = await dialog({ resourceFormat: "MPO" });
    expect(stripBox(wrapper).attributes("aria-checked")).toBe("true");
    expect((await create(wrapper)).strip_metadata).toBe(true);
  });

  it("remembers an untick for the next link", async () => {
    const wrapper = await dialog({ resourceFormat: "png" });
    await stripBox(wrapper).trigger("click");
    expect((await create(wrapper)).strip_metadata).toBe(false);

    const next = await dialog({ resourceFormat: "png" });
    expect(stripBox(next).attributes("aria-checked")).toBe("false");
  });

  it("is greyed and off for a video, which is sent as stored", async () => {
    const wrapper = await dialog({ resourceFormat: "mp4" });
    expect(stripBox(wrapper).attributes("disabled")).toBeDefined();
    expect(stripBox(wrapper).attributes("aria-checked")).toBe("false");
    expect(wrapper.text()).toMatch(/shared exactly as stored/);
    expect((await create(wrapper)).strip_metadata).toBe(false);
  });
});

// The date field gives a bare day. The server reads a bare day as one in UTC,
// so the link would end in the afternoon for someone in New York.
it("ends a link at the end of the chosen day on this device", async () => {
  vi.stubEnv("TZ", "America/New_York");
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-03-11T00:00:00Z") });
  try {
    const wrapper = await dialog({ resourceType: "picture_set" });
    const field = wrapper.findComponent({ name: "AppInput" });
    expect(field.attributes("min")).toBe("2026-03-11");
    await field.vm.$emit("update:modelValue", "2026-03-10");
    expect((await create(wrapper)).expires_at).toBe("2026-03-11T03:59:59.000Z");
  } finally {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  }
});

// The sidebar shares any row from any page, so the page behind the dialog says
// nothing about what the link covers.
describe("the address of a new link", () => {
  async function linkFor(props) {
    window.history.pushState({}, "", "/duplicates");
    try {
      const wrapper = await dialog(props);
      await create(wrapper);
      return wrapper.find(".share-dialog-url").text();
    } finally {
      window.history.pushState({}, "", "/");
    }
  }

  it.each([
    ["picture_set", 9, "/set/9"],
    ["character", 7, "/character/7"],
    ["project", 5, "/project/5"],
    [null, null, "/"],
  ])("opens a %s link (id %s) on %s", async (resourceType, resourceId, path) => {
    expect(await linkFor({ resourceType, resourceId })).toBe(
      `${window.location.origin}${path}?token=test-token`,
    );
  });

  // The config file can hold a public URL with spaces or a trailing slash.
  it.each([
    [
      "gallery",
      { resourceType: "picture_set", resourceId: 9 },
      "https://share.example.com/set/9?token=test-token",
    ],
    [
      "direct picture",
      { resourceFormat: "PNG" },
      "https://share.example.com/share/test-token.png",
    ],
  ])("trims the public URL of a %s link", async (_kind, props, expected) => {
    const publicUrl = " https://share.example.com/ ";
    expect(await linkFor({ ...props, publicUrl })).toBe(expected);
  });
});
