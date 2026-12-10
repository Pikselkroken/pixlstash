- Fixed: while a picture was set aside because its drive was unplugged or its
  file could not be read, the Tags, Tag Prediction Backfill and Text embeddings
  rows in the Tasks panel never finished, and a grid sorted by smart score did
  not refresh when re-scoring finished. Those pictures no longer count as work
  left.
