- Fixed: rotating a JPEG whose EXIF block is slightly malformed no longer
  wipes its other EXIF fields, such as the camera, capture date and location.
  The rotate keeps every field it can read.
