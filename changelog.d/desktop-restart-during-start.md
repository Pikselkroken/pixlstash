- Fixed: turning remote access on or off from the tray while the desktop app was
  still starting could run two servers on one library, show a start error and
  turn GPU acceleration off. The start under way now ends first, and only the
  newest one opens the window. Closing the app during a start no longer reports
  a failed start either.
- Fixed: the tray offered to turn the server on before the first setup was
  finished. Doing so ended the setup without a library folder. The tray item now
  becomes available when the setup is done.
