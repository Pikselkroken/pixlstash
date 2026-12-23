- Fixed: if `pixlstash libraries restore` was stopped, or the disk filled up,
  while it wrote the new server settings, PixlStash could be left with a
  half-written `server-config.json` and refuse to start until the file was
  fixed by hand.
