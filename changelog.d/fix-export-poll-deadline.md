- Fixed: an export that took longer than ten minutes was reported as failed
  while the server was still working on it. The ZIP never downloaded, and a
  folder export went on writing after the app said it had failed. The app now
  waits until the server says the export is done or has failed.
