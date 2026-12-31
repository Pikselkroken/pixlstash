- Fixed: undoing the delete of a model could lose the model if the power failed
  while it came back from the trash to another drive. The copy is now flushed to
  disk before the trash entry is removed.
