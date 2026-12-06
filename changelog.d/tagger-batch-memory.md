- Fixed: when the WD14 tagger ran out of GPU memory, it skipped the pictures
  without saying so and picked the same ones up again straight away, so
  tagging could stop moving forward. It now waits and tries again, and shows
  the out-of-GPU-memory notice as the other models do.
