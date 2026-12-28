- Fixed: on a first run, a search, a caption or a Studio tool could wait
  minutes while a different model downloaded. Models now download without
  holding up the others. They still wait for each other while one is being
  set up from files already on disk, which takes seconds.
