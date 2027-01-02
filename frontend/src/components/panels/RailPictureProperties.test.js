// One picture's File section, in the grid rail and the lightbox's Info alike:
// what the file is, frames only where they say something, what has it locked,
// and the id last (#1379).

import { describe, it, expect, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("../../api/pictures", () => ({
  openPictureLocation: vi.fn(),
  pictureThumbnailUrl: (id) => `/thumbnails/${id}.webp`,
}));
vi.mock("../../api/characters", () => ({
  addCharacterFacesByFaceId: vi.fn(),
  removeCharacterFacesByFaceId: vi.fn(),
}));

import { foldSection, resetFoldSections } from "../../composables/useFoldSections";
import FoldList from "../widgets/FoldList.vue";
import RailPicture from "./RailPicture.vue";

const STUBS = {
  RailTags: {
    template: '<div><slot name="lead" /><slot name="sections" /></div>',
  },
  LightboxDescriptionPanel: true,
  StarRatingOverlay: true,
  FacesPanel: true,
  Tooltip: true,
  "v-icon": true,
};

function rows(image, props = {}) {
  setActivePinia(createPinia());
  const wrapper = mount(RailPicture, {
    props: { pictureId: image.id ?? 1, image, ...props },
    global: { stubs: STUBS },
  });
  const labels = wrapper.findAll(".rail-picture__props dt").map((d) => d.text());
  const values = wrapper.findAll(".rail-picture__props dd").map((d) => d.text());
  return labels.map((label, i) => ({ label, value: values[i] }));
}

const value = (image, label, props) =>
  rows(image, props).find((r) => r.label === label)?.value;

describe("RailPicture's File", () => {
  it("reads name, dimensions with the aspect, type with the size, and the id last", () => {
    const list = rows({ id: 4217, width: 10, height: 20, file_path: "/home/me/a.png" });
    expect(list.map((r) => r.label)).toEqual(["Name", "Dimensions", "Type, size", "ID"]);
    expect(list.at(-1).value).toBe("4217");
    expect(value({ id: 1, width: 1600, height: 1200 }, "Dimensions")).toBe(
      "1600 × 1200 (4:3)",
    );
    expect(
      value({ id: 1, format: "png", size_bytes: 3_000_000 }, "Type, size"),
    ).toMatch(/^PNG, .*MB$/);
  });

  it("gives a quarter-turned photo's size as it is shown", () => {
    // A phone's portrait photo is stored on its side with orientation 6 or 8;
    // its stored width and height are the sideways ones.
    const turned = { id: 1, width: 4032, height: 3024, orientation: 6 };
    expect(value(turned, "Dimensions")).toBe("3024 × 4032 (3:4)");
    expect(value({ ...turned, orientation: 1 }, "Dimensions")).toBe("4032 × 3024 (4:3)");
    // Its one line while folded says the same size.
    foldSection("file");
    const wrapper = mount(
      {
        components: { FoldList, RailPicture },
        data: () => ({ image: turned }),
        template: '<FoldList><RailPicture :picture-id="1" :image="image" /></FoldList>',
      },
      { global: { stubs: STUBS } },
    );
    expect(wrapper.text()).toContain("3024 × 4032");
    resetFoldSections();
  });

  it("has no id row without an id", () => {
    expect(rows({ width: 10, height: 20 }).map((r) => r.label)).not.toContain("ID");
  });

  it("shows a video's frame count and runtime", () => {
    const video = { id: 1, format: "mp4", frame_count: 1440 };
    expect(value(video, "Frames")).toBe((1440).toLocaleString());
    expect(value(video, "Type, size")).toBe("MP4");
    expect(value(video, "Runtime", { videoDuration: 3725 })).toBe("1:02:05");
    expect(value(video, "Runtime", { videoDuration: 65 })).toBe("1:05");
  });

  it("shows a one-frame video's count, but not an unknown one", () => {
    expect(value({ id: 1, format: "mp4", frame_count: 1 }, "Frames")).toBe("1");
    expect(value({ id: 1, format: "mp4", frame_count: null }, "Frames")).toBeUndefined();
  });

  it("shows an animated GIF's frame count, and none for a still", () => {
    expect(value({ id: 1, format: "gif", frame_count: 12 }, "Frames")).toBe("12");
    expect(value({ id: 1, format: "png", frame_count: 1 }, "Frames")).toBeUndefined();
    expect(value({ id: 1, format: "gif", frame_count: 1 }, "Frames")).toBeUndefined();
    expect(value({ id: 1, format: "png" }, "Runtime", { videoDuration: 9 })).toBeUndefined();
  });

  it("names the sets locking it, and reads the lightbox's smart score", () => {
    const image = {
      id: 1,
      smartScore: 3.6912,
      locked_by_sets: [{ name: "Keepers" }, { name: "Final" }],
    };
    expect(value(image, "Locked by")).toBe("Keepers, Final");
    expect(value(image, "Quality")).toBe("3.69");
  });
});
