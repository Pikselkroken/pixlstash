- Fixed: a snapshot that failed part way, for example when the disk filled up,
  left its unfinished archive in the library's snapshots folder, where nothing
  ever removed it. A failed snapshot now removes what it wrote.
