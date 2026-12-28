- Fixed: on an NVIDIA card older than the GTX 16 and RTX 20 series, such as a
  GTX 1080, tagging failed again and again and pictures were stored as having no
  faces. The models now run on the CPU there, and PixlStash says so when it
  starts. JoyCaption still uses the GPU if the card has 8 GB or more and the
  VRAM limit is at least 6 GB. With a newer card of 4 GB or more beside the old
  one, Auto picks the newer one. JoyCaption moves to the newer card too, so that
  card then needs the 8 GB. On a card with less than 3 GB the models now run on
  the CPU too, because they do not fit on it. The desktop app no longer offers
  the GPU download for such old or small cards.
