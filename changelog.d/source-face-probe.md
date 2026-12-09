- Fixed: the background check for generated pictures awaiting a face match
  with their source picture read every picture in the library on each pass,
  even when there was nothing to match. It now reads only generated pictures.
