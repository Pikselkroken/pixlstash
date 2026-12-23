- Fixed: when the desktop app failed to start for a reason that had nothing to do
  with GPU acceleration, it could turn GPU acceleration off and blame it. It is
  now turned off only when the app starts without it.
