- Fixed: when a model such as JoyCaption needed more GPU memory than the VRAM
  limit or the card itself allows, its work waited forever and nothing said why.
  PixlStash now writes a warning to its log. It says how much memory the work
  needs and what to change.
