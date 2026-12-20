- Fixed: when the CLIP model could not be loaded, the background pass that
  makes picture embeddings took the same pictures again on every round and
  tried to load the model each time. It now pauses and tries again ten minutes
  later.
- Fixed: when the tagger could not be loaded, or a tagger plugin failed, the
  background tagging pass took the same pictures again on every round and
  tried to load the tagger each time. It now pauses that tagger and tries
  again ten minutes later. Another tagger still starts at once.
