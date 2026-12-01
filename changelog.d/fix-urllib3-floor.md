- PixlStash now requires urllib3 2.8.0 or newer, the HTTP library under its
  downloads, for upstream security fixes: a misbehaving server could make a
  download use unbounded memory or never finish. Please update.
