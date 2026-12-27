- Fixed: running a filter such as Rotate or Brightness on an animated GIF,
  WebP or PNG saved only its first frame. The result now plays every frame,
  at the same speed and with the same loop count. An animated picture that a
  filter cannot keep whole, or that is too large to hold in memory, is left as
  it was with a message, and the other selected pictures are filtered.
- An animated picture that is too large to hold in memory keeps its original
  size in a reduced-size export.
