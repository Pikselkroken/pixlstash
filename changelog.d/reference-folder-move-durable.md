- Fixed: moving pictures between reference folders on different drives, or
  relocating a reference folder to another drive, could lose a picture to a
  power cut shortly after the move: the original was already deleted while the
  copy was still only in memory. Each copy is now flushed to disk before its
  original goes.
