- Fixed: a picture in a reference folder or the library folder keeps its tags,
  sets and scores when its file is moved after being edited in place. The scan
  now stores the new hash of a file the folder watcher saw change, so the move
  is recognised. An edit made while PixlStash was not running is still missed.
