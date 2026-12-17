- Fixed: a video whose frames are larger than the biggest picture PixlStash
  opens, or a file PixlStash cannot identify that claims such a size, is no
  longer decoded, which took gigabytes of memory per frame. It is treated like
  a video that cannot be read.
