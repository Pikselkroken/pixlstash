- Fixed: a WD14 model heavier than the bundled one, such as
  wd-eva02-large-tagger-v3, could run out of GPU memory on every batch and
  never finish tagging. A batch that does not fit is now run in smaller parts.
