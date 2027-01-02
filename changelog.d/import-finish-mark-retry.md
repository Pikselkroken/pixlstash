- Fixed: when another program held the library list for a moment at the end of a
  first import, the new library was used but still counted as unfinished until
  the next start. PixlStash now tries that step a second time.
