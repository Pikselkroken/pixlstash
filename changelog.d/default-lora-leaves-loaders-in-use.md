- Fixed: when a workflow loads one LoRA in several places, another LoRA of the
  recipe no longer replaces it in one of them. If there is no free loader for
  the other LoRA, PixlStash now tells you that it is not applied.
