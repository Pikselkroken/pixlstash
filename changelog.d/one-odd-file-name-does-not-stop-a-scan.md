- Fixed: on Linux, one file or folder whose name is not valid text no longer
  stops the scan of a reference folder, a watch folder, the folder picker or
  the folder structure page. It is left out, and the log names it.
- Changed: the start-up cleanup and a restore no longer delete a picture whose
  file is missing while its library folder holds such a name, a part that
  cannot be read, or a drive that is not mounted. The picture may only have
  been renamed or moved there.
