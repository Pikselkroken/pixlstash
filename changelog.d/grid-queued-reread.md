- Fixed: a change made while the grid was still loading, such as removing
  pictures from a set or restoring them from the Scrapheap, could stay out of
  the grid until the next reload. The grid now reads the view once more when
  that load ends.
