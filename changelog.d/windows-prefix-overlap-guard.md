- Fixed: on Windows, a watch folder or reference folder typed with a long-path
  prefix such as `\\?\C:\...` could be added over the library folder. With
  "delete after import" on, a watch folder there could remove library files.
  The folder checks now see through the prefix and refuse it.
