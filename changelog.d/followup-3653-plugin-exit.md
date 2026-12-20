- Fixed: an image filter plugin whose name is not text, such as a name with a
  stray trailing comma, no longer stops the plugins after it from loading. It
  is left out of the plugin list, with the reason in the server log.
- Fixed: a tagging plugin that tries to quit no longer fails the whole tagging
  task. It is handled like a plugin that raises an error: that batch gets no
  tags from it, and the reason is in the server log.
- Fixed: with "Keep models in memory" off, a tagger plugin that tries to quit
  while it is unloaded no longer keeps the other models in memory.
