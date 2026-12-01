- Fixed: a requested duplicate scan never started while any picture without a
  duplicate fingerprint was in a reference folder on an unplugged drive, or had
  a path that is not a regular file or a file PixlStash may not read. Such a
  picture is now skipped until its drive comes back, its file changes or
  PixlStash restarts, and the scan goes ahead.
