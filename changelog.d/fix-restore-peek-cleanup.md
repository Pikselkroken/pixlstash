- Fixed: `pixlstash libraries restore` could leave a temporary copy of the
  archive's user database in the system temp folder when it refused the
  archive's manifest, or when Ctrl-C stopped it while it read the front of the
  archive.
