- Fixed: a tag review kept two copies of the library's picture data in memory
  while it compared pictures, and briefly four. It now keeps one, and briefly
  two. On Linux it also gives the freed memory back while it still compares.
