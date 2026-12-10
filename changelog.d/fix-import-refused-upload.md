- Fixed: when the server, or a proxy in front of it, refuses an upload, for
  example a zip with too many files, the import now stops at once and shows the
  reason it gave. Before, it could send the files up to three times, and then
  showed only a status code.
