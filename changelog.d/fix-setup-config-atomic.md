- Fixed: if first-run setup (or `--bootstrap`) was stopped, or the disk filled
  up, while it saved the answers, PixlStash could be left with a half-written
  `server-config.json` and refuse to start until the file was fixed by hand.
