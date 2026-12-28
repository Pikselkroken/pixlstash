- Fixed: in the desktop app, removing the compute acceleration pack in use,
  in Settings, Compute acceleration, could fail on Windows, because the
  PixlStash server was still running from its files. The server now stops
  before those files are deleted.
