- Fixed: `pixlstash libraries restore` now refuses an archive that holds two
  copies of one file. Before asking to go ahead it described the first copy of
  the user database, and then it installed the last one. It also refuses two
  names that are one file on your system, such as `A.png` and `a.png` on
  Windows and macOS. One of the two pictures was lost before.
