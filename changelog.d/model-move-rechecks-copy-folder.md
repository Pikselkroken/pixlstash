- Fixed: moving a model file to another drive, importing a training run that
  deletes after import, or taking a download in from another drive could
  delete the original when a folder on the way to the new place was replaced
  by a link back to the original's folder during the move. The original is
  now kept.
