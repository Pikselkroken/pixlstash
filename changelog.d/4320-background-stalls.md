- Fixed: the grid, search and picture details no longer freeze for a quarter
  of a second each time a background task finishes. PixlStash cleaned up
  memory after every task in a way that stopped everything else while it ran.
- Fixed: saving the results of background work no longer holds up other
  saves for seconds. Reading ComfyUI workflows from new pictures was the
  slowest, and other background saves get quicker too.
