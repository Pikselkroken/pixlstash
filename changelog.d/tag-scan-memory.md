- Fixed: a tag review kept two copies of the library's picture data in memory
  while it compared pictures, and briefly four. It now keeps one, and briefly
  two: about 200 MB less per 100,000 pictures, and 400 MB less at the peak.
