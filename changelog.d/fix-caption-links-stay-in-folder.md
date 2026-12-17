- Fixed: a caption file beside a picture that is a link to a file outside its
  folder, or into a system directory such as /etc, is no longer read into the
  picture's tags or description. This covers reference folders, folders being
  imported and the library. A caption linked in on purpose, as in a training
  set built from links, is skipped too, with a warning in the log; copy such
  captions into the folder instead.
