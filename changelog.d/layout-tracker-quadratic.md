- Fixed: restoring thousands of pictures from the Scrapheap at once was slowed
  by a bookkeeping check whose cost grew with the square of their number. For
  5,000 pictures it took about 13 seconds and now takes under one.
