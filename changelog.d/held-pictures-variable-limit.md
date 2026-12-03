- Fixed: when tens of thousands of pictures could not be read, for example a
  large folder on an unplugged drive, the background work that makes
  thumbnails, tags, faces and search data failed on every pass and made no
  progress. It now skips those pictures and goes on with the rest.
