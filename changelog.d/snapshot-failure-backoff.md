- Fixed: an automatic snapshot that failed, for example on a full disk, was
  tried again every five minutes, each time copying the whole library
  database. It now waits an hour before the next try.
