- Fixed: on Windows, a desktop app that crashed or was ended in Task Manager
  left its server running in the background, holding the library open. The
  server now stops itself when the app is gone.
