- Fixed: on the built-in CPU runtime, the first search after start-up no longer
  waits for the search models to load, and no longer fails with a timeout when
  the tagger is loading at the same time. The models now load while the server
  starts.
