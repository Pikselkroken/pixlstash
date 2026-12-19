- Fixed: when the connection drops while an import is starting and the server
  refused the import, for example for lack of disk space, the import now ends
  with the server's reason rather than the lost request's error.
