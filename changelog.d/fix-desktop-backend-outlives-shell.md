- Fixed: on macOS and Linux, a desktop app that crashed or was killed left its
  server running in the background, holding the library open. The server now
  stops itself when the app is gone.
