- Fixed: stopping the server while background tasks would not end waited a
  minute for each of its workers in turn, up to five minutes with the default
  four CPU workers and one GPU worker. It now waits one minute in all.
