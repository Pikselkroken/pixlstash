- Fixed: one picture a tagger plugin could not take stopped the pictures around
  it from being tagged. The others are now tagged, and that picture is tried
  again after a restart, or when the tagger settings are saved.
- Fixed: a description model that failed three times stayed off until a
  restart, even after its settings were changed or its download finished. Both
  now start it again.
- Fixed: after a face model could not be loaded, face detection waited ten
  minutes even when the model's files were put in place. It now starts again
  about ten seconds after they arrive.
- Fixed: face detection for drawn characters paused for ten minutes when
  ComfyUI took the graphics card or its memory was full for a moment. It now
  carries on as soon as there is room.
