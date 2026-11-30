- Fixed: a configured log file now gets the server's whole log at the
  configured `log_level`. Before, it was never created at the default level,
  and at other levels it stopped getting anything once the server started,
  when the level also went back to INFO. The console keeps the log as well.
