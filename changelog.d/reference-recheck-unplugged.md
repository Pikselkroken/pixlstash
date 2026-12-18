- Fixed: a reference folder or network share that dropped while PixlStash was
  clearing out pictures whose files had gone could have every picture in it
  removed from the library as deleted, and a later restore would not bring
  them back. PixlStash now checks once more that the folder can be reached
  just before it removes anything, and keeps the pictures if it cannot.
