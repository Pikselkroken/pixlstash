- Fixed: adding a face box with a coordinate or frame index too large to be a
  number got a server error. Such a coordinate is now refused as invalid, and
  such a frame index is read as frame 0, as one that is not a number already was.
