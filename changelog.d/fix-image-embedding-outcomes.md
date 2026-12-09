- Fixed: a picture that could not be read for a moment, for example while
  another program had it open or the server had run out of open files, was
  skipped by similar-picture search and the other background steps until the
  server restarted, and lost its aesthetic score. It is now read again later.
- Fixed: a WebM or MKV video saved without its length, as a browser's
  recorder saves one, never took part in similar-picture search and was
  picked up again on every pass. Its first frame is now used.
