- Fixed: when the server refuses an upload, for example a zip with too many
  files, the import now stops at once and shows the server's reason. Before, it
  sent the files up to three times and then showed only a status code.
- Fixed: an import no longer stops when the connection drops while the server
  is importing. The Tasks row says "Reconnecting to the server…" and the import
  finishes when the server answers again. If the answer to starting the import
  is lost, the import also goes on instead of being cancelled.
