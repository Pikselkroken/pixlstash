- Fixed: a workflow whose graph held an impossible megapixels value (negative,
  not a number, or absurdly large), as a picture's embedded workflow can, could
  not be opened, run or converted to inpainting. The value is now ignored and
  no size is read from it.
