- Fixed: a library upgrade that failed part way, for example on a full disk,
  could leave the library half upgraded, so it failed to open on every later
  start. A failed upgrade is now undone in full, and the next start tries it
  again.
