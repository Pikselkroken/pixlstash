- Fixed: an image filter plugin whose name is not text, such as a name with a
  stray trailing comma, no longer stops the plugins after it from loading. It
  is left out of the plugin list, with the reason in the server log.
