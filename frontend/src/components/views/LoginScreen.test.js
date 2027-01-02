// The password field tells a password manager whether to offer a new password
// or to fill the saved one.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

const checkLoginStatus = vi.hoisted(() => vi.fn());
vi.mock("../../utils/apiClient", () => ({ checkLoginStatus, login: vi.fn() }));

import LoginScreen from "./LoginScreen.vue";

async function passwordField(needsRegistration) {
  checkLoginStatus.mockResolvedValue({ needs_registration: needsRegistration });
  const wrapper = mount(LoginScreen, {
    global: { stubs: { "v-icon": true, WordmarkLogo: true } },
  });
  await flushPromises();
  return wrapper.find("input[type=password]");
}

describe("the password field's hint", () => {
  beforeEach(() => checkLoginStatus.mockReset());

  it("asks for a new password while registering", async () => {
    const field = await passwordField(true);
    expect(field.attributes("autocomplete")).toBe("new-password");
  });

  it("asks for the saved password when logging in", async () => {
    const field = await passwordField(false);
    expect(field.attributes("autocomplete")).toBe("current-password");
  });
});
