- Fixed: an image filter plugin that tries to quit no longer stops PixlStash.
  If it quit while loading, the server stopped as soon as the picture grid
  opened, and if it quit while running, the server stopped mid-run. Now a
  plugin that quits while loading is left out of the plugin list, with the
  reason in the server log, and one that quits while running fails that run
  with an error.
