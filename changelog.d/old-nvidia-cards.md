- Fixed: on an NVIDIA card older than the GTX 16 and RTX 20 series, such as a
  GTX 1080, tagging failed again and again and pictures were stored as having no
  faces. The models now run on the CPU there, and PixlStash says so when it
  starts. JoyCaption still uses the GPU if the card has 8 GB or more and the
  VRAM limit is high enough: 6 GB on an 8 GB card, 7 GB on a larger one. The
  desktop app no longer offers the GPU download for these cards. With a newer
  card beside it, Auto picks the newer one. On a card with less than 3 GB the
  models now run on the CPU too, because they do not fit on it.
