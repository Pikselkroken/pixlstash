- Fixed: JoyCaption never started on the GPU of an 8 GB card, because PixlStash
  asked for more memory than its VRAM limit can allow there. The smaller model
  can now start on such a card, and tags one picture at a time. The Precision
  setting now says which VRAM limit each model needs.
