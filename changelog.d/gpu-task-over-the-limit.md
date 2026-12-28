- When a model such as JoyCaption needs more GPU memory than the VRAM limit
  allows, its work waited forever and nothing said why. PixlStash now writes a
  warning to its log with the limit it needs.
