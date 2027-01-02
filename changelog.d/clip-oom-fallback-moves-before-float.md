- Fixed: when the GPU ran out of memory while making picture embeddings, the
  retry on the CPU first made a full-precision copy of the model on that same
  GPU, so it could run out of memory again and lose the batch. The model now
  leaves the GPU before it is converted.
