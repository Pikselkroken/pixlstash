- Fixed: running a filter such as Rotate or Brightness on an animated GIF,
  WebP or PNG saved only its first frame. The result now plays every frame,
  at the same speed and with the same loop count. A filter that cannot keep
  the frames now says so and does not run.
