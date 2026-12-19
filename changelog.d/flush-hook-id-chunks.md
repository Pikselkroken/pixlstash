- Fixed: on the desktop app, one change to more than 32,766 pictures at
  once, such as a smart set taking in that many pictures in a library with a
  folder layout, or a restore of that many pictures' faces, failed with "too
  many SQL variables" and was undone. Such changes now go through.
