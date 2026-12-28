- Fixed: exports that were never downloaded no longer fill the temporary disk
  for good. When PixlStash was closed by force, their ZIP files stayed there.
  It now removes them at a later start, once they are a week old. The same goes
  for what an interrupted library backup or restore left there.
