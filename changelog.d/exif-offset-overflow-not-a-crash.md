- Fixed: a turned picture whose EXIF points to its camera or GPS details at an
  impossible place in the file is read the right way up by tagging, scoring,
  face detection and plugins, and is no longer left out of resized or
  watermarked share copies. Its copy goes without the EXIF.
