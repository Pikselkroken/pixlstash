- Fixed: a tagger plugin that tries to quit no longer stops background work.
  Tagging, captions, face detection, text recognition and search data used to
  stop until PixlStash restarted, with nothing in the log. Now that plugin's
  task fails with an error in the log, and the next task starts.
