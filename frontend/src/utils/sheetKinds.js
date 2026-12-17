/**
 * What the sheet dialog draws besides a character: an outfit, a location or a
 * prop, each four angles that agree, drawn together two by two on one sheet
 * and cut (`POST /character-sheets/prompt` with `kind`, `POST
 * /item-sheets/rank` and `/use`). The step (CharacterSheetStep) is the same for every kind; this is
 * what differs: the words and the panels' names. An item's form is its
 * description and its name alone.
 */

export const ITEM_KINDS = {
  outfit: {
    noun: "outfit",
    title: "Outfit sheets",
    newName: "New outfit",
    intro: () =>
      "Each sheet is the outfit drawn four times on an invisible mannequin, two by two: front, three-quarter, side and back. Only the clothes you describe are drawn. Panels within one sheet agree, so you keep the sheet that looks right.",
    describe: (who) => `Describe ${who ? `${who}'s` : "the"} outfit and draw sheets`,
    descriptionPlaceholder:
      "a mustard-yellow hooded raincoat, knee length, open over a black roll-neck, dark slim jeans, black rubber boots",
    descriptionHint:
      "The clothes to draw: a jumper alone, or a whole outfit down to the shoes. Every panel's caption carries it, so every panel draws the same clothes.",
    angles: ["Front", "¾", "Side", "Back"],
    views: "angles",
  },
  location: {
    noun: "location",
    title: "Location sheets",
    newName: "New location",
    intro: () =>
      "Each sheet is one place drawn four ways: wide, the reverse view, and looking left and right. Always empty, in plain daylight, since each scene sets its own time and weather. Views within one sheet agree, so you keep the sheet that looks right.",
    describe: () => "Describe the location and draw sheets",
    descriptionPlaceholder:
      "a narrow trail through a snowy pine forest, a fallen log across the path",
    descriptionHint:
      "The place, what is in it and around it. Every view's caption carries it, so every view draws the same place.",
    angles: ["Front", "Reverse", "Left", "Right"],
    views: "views",
  },
  prop: {
    noun: "prop",
    title: "Prop sheets",
    newName: "New prop",
    intro: () =>
      "Each sheet is one prop drawn four times, on its own against a plain background: front, three-quarter, side and back. Angles within one sheet agree, so you keep the sheet that looks right.",
    describe: () => "Describe the prop and draw sheets",
    descriptionPlaceholder:
      "a red nylon stick umbrella, about 1 m across, open, with a curved wooden handle",
    descriptionHint:
      "The prop, its material and size. Every panel's caption carries it, so every panel draws the same thing.",
    angles: ["Front", "¾", "Side", "Back"],
    views: "angles",
  },
};

/**
 * How a sheet (or a new location's wide picture) is drawn. Only Photo says
 * "photo" or takes a photo look; Custom is the owner's own few words
 * (`custom_style`), offered again from those used before.
 */
export const SHEET_STYLES = [
  { id: "photo", label: "Photo" },
  { id: "render_3d", label: "3D render" },
  { id: "anime", label: "Anime" },
  { id: "cartoon", label: "Cartoon" },
  { id: "claymation", label: "Claymation" },
  { id: "custom", label: "Custom" },
];
export const CUSTOM_STYLE_EXAMPLE =
  "heraldic art: flat bright tinctures, bold black outlines, no shading, like a coat of arms";
