- Fixed: importing a PNG, or reading its orientation or metadata, decoded the
  whole picture just to read its EXIF. A PNG is now decoded for its EXIF only
  when metadata is stored after its pixels.
