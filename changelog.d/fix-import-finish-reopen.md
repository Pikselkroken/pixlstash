- Fixed: when PixlStash could not record that a folder's first import had
  finished, it shut down and left a stray `.vault.db.importing` file in the
  folder. It now keeps serving the new library, and the next start records the
  import as finished.
