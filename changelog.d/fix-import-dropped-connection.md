- Fixed: an import no longer stops when the connection drops while the server
  is importing. The Tasks row says "Reconnecting to the server…" and the import
  finishes when the server answers again. If the answer to starting the import
  is lost, the import also goes on instead of being cancelled. If the server
  refused it instead, for example for lack of disk space, the import ends with
  the server's reason rather than the lost request's error.
