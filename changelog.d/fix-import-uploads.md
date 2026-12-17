- Fixed: an import could fail with "stalled (no progress)" or "timed out"
  while its upload was still healthy. A batch waiting its turn for a
  connection to the server no longer counts as stalled, and big files on a
  slow link are no longer cut off while they are still being sent.
