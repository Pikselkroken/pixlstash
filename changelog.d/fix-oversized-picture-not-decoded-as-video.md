- Fixed: a picture too large for the image decoder to open safely (a
  "decompression bomb") is no longer imported or read as a video, which decoded
  it in full. It is now refused, as other files that cannot be read are.
