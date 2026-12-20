- Fixed: a picture still being copied into a reference folder could be indexed
  half-written, and renaming it later lost its tags, score and sets. A new
  file is now indexed once nothing has written to it for two seconds.
- Fixed: a picture whose file date is in the future was not added to the library
  until that date came.
