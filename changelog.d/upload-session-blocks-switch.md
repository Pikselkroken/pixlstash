- Fixed: switching library while pictures were still being uploaded deleted
  the files already sent, and the upload could not be finished. The switch is
  now refused until the upload is imported, cancelled or left idle for an hour.
