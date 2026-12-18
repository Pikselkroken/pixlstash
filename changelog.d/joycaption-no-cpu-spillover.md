- Fixed: with JoyCaption as the captioner and the graphics card busy, for
  example with ComfyUI, PixlStash could stop shortly after it started. It tried
  to run JoyCaption on the processor, which needs more memory than most
  computers have. JoyCaption now waits until the graphics card has room.
