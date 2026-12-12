- Fixed: stopping PixlStash during a full restore could leave every API token
  and share link from before the restore working in the restored library. The
  restore now ends them in the same step that replaces the database.
