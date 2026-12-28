- Fixed: when tagging or describing pictures ran on the CPU because the GPU was
  full, the model was loaded again for almost every batch. It is now loaded
  once.
