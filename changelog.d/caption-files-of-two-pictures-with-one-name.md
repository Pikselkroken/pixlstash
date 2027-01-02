- Fixed: two pictures in one folder with the same name, such as `photo.jpg` and
  `photo.mov`, no longer overwrite each other's tags and description when
  caption files are kept in sync. One keeps the caption files it has. The other
  one's files are named after its full file name, such as `photo.mov_tags.txt`.
  An upload reads the tags in such a file too.
