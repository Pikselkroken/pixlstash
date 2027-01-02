- Fixed: a power cut just as a folder's first import finished could leave the
  library pointing at a `vault.db` that was not there, with the database still
  under its temporary name.
