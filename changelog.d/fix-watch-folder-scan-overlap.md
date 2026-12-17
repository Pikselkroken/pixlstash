- Fixed: a watch folder that now overlaps a library, a reference folder or
  another watch folder, through a link or mount changed after it was added, is
  no longer scanned; the log says which folder and why. One set to delete after
  import could otherwise import and delete files another folder owns.
