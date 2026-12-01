- Fixed: a face box added through the API with its bottom-right corner first
  was stored back to front, and one with no width or height was stored though
  face crops and tagging cannot use it; both are now refused as invalid.
