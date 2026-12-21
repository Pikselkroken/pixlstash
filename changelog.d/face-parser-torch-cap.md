- Fixed: on new installs, freckle layers could fail on every picture. A newer
  torch release cannot read the hair finder's model file, so PixlStash now
  stays on a torch release that can. If the file still cannot be read, only
  the faces are skipped, not the whole picture.
