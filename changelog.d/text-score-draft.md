- Fixed: the check for text in each new picture opened every photo at full
  size, which slowed imports and kept the app busy while it ran. It now reads
  a 512-pixel copy, the size the check was tuned for.
