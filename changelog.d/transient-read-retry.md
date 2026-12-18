- Fixed: a picture that could not be read for a moment, for example while
  another program had it open or the server had run out of open files, was
  skipped by similar-picture search and the other background steps until the
  server restarted, and lost its aesthetic score. It is now read again later,
  and held as before only once three reads of it have failed, not counting
  reads that failed because the server ran out of open files.
