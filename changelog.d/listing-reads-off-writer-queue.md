- Fixed: the Unassigned grid, the scrapheap and grids sorted by character
  likeness could stall for seconds while an import or background task was
  writing. They now load alongside that work instead of queueing behind it.
