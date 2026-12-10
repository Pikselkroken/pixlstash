- Fixed: retagging a picture could wait for the tag model to load before it
  answered, and background tagging held up the queueing of other background
  work while the model loaded. The model now loads when the tag task starts.
