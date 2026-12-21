- Fixed: when the CLIP model could not be loaded, the background pass that
  makes picture embeddings took the same pictures again on every round and
  tried to load the model each time. It now pauses and tries again ten minutes
  later.
- Fixed: one picture the CLIP model could not take stopped the pictures
  around it from getting an embedding, or paused all embedding when it was
  the only picture in its batch. The others now get one, and that picture is
  tried again after a restart.
- Fixed: when the tagger could not be loaded, a tagger plugin failed, or the
  chosen tagger plugin was not installed, the background tagging pass took
  the same pictures again on every round. It now pauses that tagger and tries
  again ten minutes later. Another tagger still starts at once. Saving the
  tagger settings or finishing a tagger's download starts it again at once.
- Fixed: when the face model could not be loaded, face detection took the
  same pictures again on every round. It now pauses and tries again ten
  minutes later.
