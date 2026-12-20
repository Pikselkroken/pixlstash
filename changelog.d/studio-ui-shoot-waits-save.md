- Fixed: a Studio shot taken right after a change to the scene could leave
  that change out. Shoot now waits for the scene's saves to answer.
- Fixed: two quick changes to the same Studio scene field could be saved
  in the wrong order, so the older text was kept. Saves now go out one at a
  time.
