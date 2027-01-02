- Fixed: while background work such as tagging ran, the app asked the server
  for task progress every two seconds even with the task list closed, and each
  ask counted the whole library. It now asks every five seconds unless the task
  list is open or a ComfyUI run, model download or training is in flight.
