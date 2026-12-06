- Fixed: a full restore no longer lets a background job that was already
  running write its results onto the restored library's pictures. The restore
  asks running jobs to stop and waits for them first, and if one is still
  running a minute later it refuses and does not replace the library.
  An import that is running stops at the file it is on, and the files it had
  not reached have to be imported again.
