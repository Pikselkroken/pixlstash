- Fixed: adding a face box that reached past the picture's own pixels, such as
  one with a coordinate of 1e300, was stored as given. It is now refused as
  invalid.
