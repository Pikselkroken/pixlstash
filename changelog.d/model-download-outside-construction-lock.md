- Fixed: on the first run, while the CLIP model behind picture embeddings and
  search was downloading, every other model PixlStash loads (the tagger, the
  captioner, the model behind text search) waited for the download to finish.
  They now load while it downloads.
