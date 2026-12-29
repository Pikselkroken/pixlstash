- Fixed: right after switching library, descriptions made on the CPU could look
  for the pictures in the old library's folder. The pictures then got an empty
  description and were not described again.
- Fixed: when switching library failed early, PixlStash closed models that the
  library still open was using. A running task could then fail.
