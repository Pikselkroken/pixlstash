- Fixed: in the desktop app, the server log that "Show server logs" opens grew
  without limit, by hundreds of megabytes a day when something kept failing. It
  now rolls over at 10 MB and keeps the one before it as
  `pixlstash-server.log.1`.
