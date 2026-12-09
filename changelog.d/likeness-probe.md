- Fixed: the background check for new likeness work counted the whole
  likeness queue, every ready picture and every stored likeness pair each
  time it ran, only to learn whether any existed. It now stops at the first
  row of each.
