- Fixed: while the GPU is full, tagging and captioning on the CPU now keep their
  model loaded between batches when enough memory is free. They loaded it again
  for every batch longer than 8 seconds. The model leaves memory a few minutes
  after the last batch.
