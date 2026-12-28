// A chosen expiry day is a day on this device, not a day in UTC.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  expiryDayError,
  expiryTime,
  firstExpiryDay,
  lastExpiryDay,
} from "./expiryDay";

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
});

// 8 pm on 10 March in New York is already 11 March in UTC. 7 am on 11 March in
// Tokyo is still 10 March in UTC.
describe.each([
  ["America/New_York", "2026-03-11T00:00:00Z", "2026-03-10", "2026-03-11", "2027-03-10"],
  ["Asia/Tokyo", "2026-03-10T22:00:00Z", "2026-03-11", "2026-03-12", "2027-03-11"],
])("in %s", (zone, now, today, tomorrow, yearAhead) => {
  beforeEach(() => {
    vi.stubEnv("TZ", zone);
    vi.setSystemTime(new Date(now));
  });

  it("offers tomorrow up to a year from today", () => {
    expect(firstExpiryDay()).toBe(tomorrow);
    expect(lastExpiryDay()).toBe(yearAhead);
  });

  it("takes today and a year from today, and no day outside them", () => {
    expect(expiryDayError(today)).toBe("");
    expect(expiryDayError(yearAhead)).toBe("");
    expect(expiryDayError("2026-03-09")).toMatch(/in the future/);
    expect(expiryDayError("2027-03-12")).toMatch(/more than 1 year/);
  });

  it("ends at the last second of the day here", () => {
    const end = new Date(expiryTime(tomorrow));
    expect([end.getDate(), end.getHours(), end.getMinutes(), end.getSeconds()]).toEqual([
      Number(tomorrow.slice(-2)), 23, 59, 59,
    ]);
  });
});

it("sends the end of the day as a time in UTC", () => {
  vi.stubEnv("TZ", "America/New_York");
  expect(expiryTime("2026-12-25")).toBe("2026-12-26T04:59:59.000Z");
  vi.stubEnv("TZ", "Asia/Tokyo");
  expect(expiryTime("2026-12-25")).toBe("2026-12-25T14:59:59.000Z");
});

it("leaves an empty field without an expiry", () => {
  expect(expiryTime("")).toBeNull();
  expect(expiryTime(null)).toBeNull();
  expect(expiryDayError(null)).toBe("");
});
