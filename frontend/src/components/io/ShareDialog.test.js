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

  it("remembers an untick for the next link", async () => {
    const wrapper = await dialog({ resourceFormat: "png" });
    await stripBox(wrapper).trigger("click");
    expect((await create(wrapper)).strip_metadata).toBe(false);

    const next = await dialog({ resourceFormat: "png" });
    expect(stripBox(next).attributes("aria-checked")).toBe("false");
  });

  it("is offered for a TIFF, which is sent as a PNG without metadata", async () => {
    const wrapper = await dialog({ resourceFormat: "TIF" });
    expect(stripBox(wrapper).attributes("aria-checked")).toBe("true");
    expect(wrapper.text()).not.toMatch(/exactly as stored/);
    expect((await create(wrapper)).strip_metadata).toBe(true);
  });

  it("is offered for an MPO, which is a JPEG with several pictures", async () => {
    const wrapper = await dialog({ resourceFormat: "mpo" });
    expect(stripBox(wrapper).attributes("aria-checked")).toBe("true");
    expect((await create(wrapper)).strip_metadata).toBe(true);
  });

  it.each(["mp4", "avif"])("is greyed and off for %s, which is sent as stored", async (format) => {
    const wrapper = await dialog({ resourceFormat: format });
    expect(stripBox(wrapper).attributes("disabled")).toBeDefined();
    expect(stripBox(wrapper).attributes("aria-checked")).toBe("false");
    expect(wrapper.text()).toMatch(/shared exactly as stored/);
    expect((await create(wrapper)).strip_metadata).toBe(false);
  });

  it("names what a gallery still shares as stored", async () => {
    const wrapper = await dialog({ resourceType: "project" });
    const kept = "Videos, GIFs and AVIF pictures in it are shared as stored.";
    expect(wrapper.text()).toContain(kept);
    expect(wrapper.text()).not.toContain("Project attachments are also shared as stored.");

    await wrapper.find('[aria-label="Include project attachments"]').trigger("click");
    expect(wrapper.text()).toMatch(/shared as stored\.\s+Project attachments are also shared as stored\./);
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
