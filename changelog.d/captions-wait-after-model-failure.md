- Fixed: a picture is no longer marked as captioned when the caption model
  failed on it. One broken picture, or a full graphics card, could leave a whole
  batch with empty captions that were never tried again. The pictures around it
  now get their captions. The failed one is tried again after a restart, after
  you save the tagger settings, when you ask for its description again, or with
  another captioner.
- Fixed: Florence-2 now captions a video on the processor when the graphics card
  is full, as it already did for pictures.
