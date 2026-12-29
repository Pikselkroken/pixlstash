- Fixed: JoyCaption never started on the GPU of an 8 GB card, because PixlStash
  asked for more memory than its VRAM limit can allow there. The smaller model
  now starts with a limit of 6 GB, on larger cards too. Where the limit has no
  room for several pictures at once, it tags one at a time. The Precision
  setting now says which VRAM limit each model needs.
