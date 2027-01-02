- Fixed: rotating several pictures at once no longer fails as a whole when one
  of them is a JPEG whose EXIF details PixlStash can read but not write back.
  That picture is skipped and its file left as it was; the others turn and the
  rotate can be undone.
