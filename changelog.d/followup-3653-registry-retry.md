- Fixed: a picture that tagging could not read for a reason other than a broken
  file, for example one it had no permission to read, was picked up again on
  every pass and never tagged. It is now left alone until the file changes or
  the server restarts, as the other background steps already did; a read that
  fails because the server ran out of memory, or because a network drive failed
  for a moment, is tried a few more times first, and one that fails because the
  server ran out of open files is tried again for as long as that lasts.
