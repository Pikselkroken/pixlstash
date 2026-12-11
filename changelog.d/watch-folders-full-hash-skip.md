- Fixed: a watch folder could leave out a new picture as one the library
  already had, when the two files were large and differed only in a few bytes.
  It now compares the whole file before it skips a picture.
