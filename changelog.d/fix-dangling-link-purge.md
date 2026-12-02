- Fixed: pictures on an unplugged drive, whether a reference folder is on it
  or a link points to it, are no longer removed by the missing-picture check,
  the startup cleanup or a restore. A file deleted inside a reference folder
  that is still there counts as deleted, so Delete forever records it as gone
  and a restore no longer brings it back.
