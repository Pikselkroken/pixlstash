- Fixed: a Studio change whose save got no answer, for example on a short
  network drop, was never sent again, so the next shot left it out. The
  next save now sends it again, and Shoot stops with a message while it is
  still not saved.
