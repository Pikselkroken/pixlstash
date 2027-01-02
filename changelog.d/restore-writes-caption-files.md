- Restored tags and descriptions stay when caption files are synced. The restore
  now writes them to the caption files too. Before, the next folder scan read the
  newer text back from those files. A caption file that was added after the
  snapshot is left as it is, and the next folder scan reads it in.
- The restore menu no longer shows a picture as changed only because its caption
  files were written again.
