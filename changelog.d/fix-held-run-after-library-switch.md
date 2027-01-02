- Fixed: runs still waiting for the GPU when the library was switched were
  drawn once the card was free, and their pictures were then thrown away. They
  now end without drawing, saying the library changed before they started.
