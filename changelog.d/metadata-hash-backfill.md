- Changed: pictures whose metadata hash an upgrade reset now get it back from a
  background task, a few at a time, so the first snapshot after the upgrade no
  longer works it out for the whole library at once.
