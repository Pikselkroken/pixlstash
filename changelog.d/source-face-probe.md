- Fixed: the background check for generated pictures awaiting a face match
  with their source picture read every picture in the library on each pass,
  even when there was nothing to match. It now reads only generated pictures.
- Fixed: the background checks for text scores, text reading, pixel hashes,
  layout moves, likeness parameters and stack cohesion read every picture in
  the library on each pass, even when nothing was waiting. Each now reads only
  the pictures its own work concerns.
