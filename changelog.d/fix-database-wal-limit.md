- Fixed: after a large import or edit, the library database's journal file
  could stay at that size on disk until PixlStash closed. It now shrinks back
  to a few megabytes.
