- Fixed: on Linux and macOS a library backup could not be restored when a file
  or folder in the library had a name such as `9:16`. A file with a backslash
  in its name came back under another name or also stopped the restore. Both
  now come back under their own names. Nothing changes on Windows, which cannot
  store such names.
