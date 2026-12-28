- Fixed: when you chose a tagger for some pictures that is not the one in
  Settings, PixlStash reserved graphics memory for the one in Settings. With
  JoyCaption that was far too little: its batch did not wait for enough free
  memory, and other models could run beside it over your VRAM limit.
