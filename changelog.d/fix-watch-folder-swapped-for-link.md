- Fixed: when a watch folder was replaced by a link after a scan, its import
  followed the link, importing the files there and, with delete after
  import, deleting them. The import now checks where the folder leads before
  it reads each file, and where the file's folder leads before it deletes
  it. A swap timed to land between a check and the read or delete after it
  can still get through.
