- Fixed: when the WD14 tagger ran out of GPU memory, it skipped the pictures
  without saying so and picked the same ones up again straight away, so
  tagging could stop moving forward. A batch that does not fit is now run in
  smaller parts, so a model heavier than the bundled one, such as
  wd-eva02-large-tagger-v3, finishes tagging. A single picture that still does
  not fit waits and is tried again, with the out-of-GPU-memory notice the
  other models show.
