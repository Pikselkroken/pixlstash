- Fixed: in the desktop app, a start that took longer than two minutes, such
  as the first start after an update while a large library is upgraded, was
  stopped and reported as "GPU acceleration unavailable". The app now waits
  for the library upgrade to finish and says so on the start screen.
