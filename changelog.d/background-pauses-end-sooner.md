- Fixed: one picture a tagger plugin could not take stopped the pictures around
  it from being tagged. The others are now tagged, and that picture is tried
  again after a restart, or when the tagger settings are saved.
- Fixed: a description model that failed three times stayed off until a
  restart, even after its settings were changed or its download finished. Both
  now start it again.
- Fixed: face detection for drawn characters paused for ten minutes when
  ComfyUI took the graphics card or its memory was full for a moment. It now
  carries on as soon as there is room.
