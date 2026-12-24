import { computed, ref, watch } from "vue";
import { defineStore } from "pinia";

export const useExportStore = defineStore("export", () => {
  const exportMenuOpen = ref(false);
  const exportType = ref("full");
  const exportCaptionMode = ref("description");
  const exportTagFormat = ref("spaces");
  const exportIncludeCharacterName = ref(true);
  const exportUseOriginalFileNames = ref(false);
  // Off: a stack exports its cover, or the members picked from it.
  const exportIncludeStackMembers = ref(false);
  const exportResolution = ref("original");
  const exportBboxMode = ref("none");
  // Each as { covers, all }: what an export writes without whole stacks,
  // and with them.
  const exportSelectedCount = ref({ covers: 0, all: 0 });
  const exportTotalCount = ref({ covers: 0, all: 0 });

  const exportCount = computed(() => {
    const key = exportIncludeStackMembers.value ? "all" : "covers";
    return exportSelectedCount.value.covers > 0
      ? exportSelectedCount.value[key]
      : exportTotalCount.value[key];
  });

  const exportTypeLocksCaptions = computed(() => exportType.value !== "full");

  const exportCaptionOptions = [
    { title: "No Captions", value: "none" },
    { title: "Description", value: "description" },
    { title: "Tags", value: "tags" },
  ];
  const exportTypeOptions = [
    { title: "Full images", value: "full" },
    { title: "Face crops", value: "face" },
  ];
  const exportResolutionOptions = [
    { title: "Original", value: "original" },
    { title: "Half Size", value: "half" },
    { title: "Quarter Size", value: "quarter" },
  ];
  const exportTagFormatOptions = [
    { title: "Spaces", value: "spaces" },
    { title: "Underscores", value: "underscores" },
  ];
  const exportBboxOptions = [
    { title: "None", value: "none" },
    { title: "COCO JSON", value: "coco-json" },
    { title: "Ideogram 4 JSON", value: "ideogram-json" },
  ];

  watch(
    exportType,
    (value) => {
      if (value !== "full") {
        exportCaptionMode.value = "tags";
        exportIncludeCharacterName.value = false;
      }
    },
    { immediate: true },
  );

  return {
    exportMenuOpen,
    exportType,
    exportCaptionMode,
    exportTagFormat,
    exportIncludeCharacterName,
    exportUseOriginalFileNames,
    exportIncludeStackMembers,
    exportResolution,
    exportBboxMode,
    exportSelectedCount,
    exportTotalCount,
    exportCount,
    exportTypeLocksCaptions,
    exportCaptionOptions,
    exportTypeOptions,
    exportResolutionOptions,
    exportTagFormatOptions,
    exportBboxOptions,
  };
});
