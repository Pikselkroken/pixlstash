- Fixed: `PIXLSTASH_HOST` and `PIXLSTASH_PORT` now count everywhere. The check
  for a busy port at start-up looks at the port PixlStash will really use, the
  link in the log opens it, and an AI agent or a ComfyUI on your network is
  given the right address.
