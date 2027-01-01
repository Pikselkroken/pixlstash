- Fixed: a power cut shortly after moving a model folder, or a model with its
  sample pictures, to another drive could lose the files. The originals were
  deleted while the copies could still be only in memory. The copies are now
  saved to the drive first, and the originals stay if that fails.
