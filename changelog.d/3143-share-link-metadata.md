- Sharing: a new share link now removes the picture's location, camera details
  and generation data (the ComfyUI workflow, the prompt and A1111 parameters).
  Untick *Remove location and generation data* in the share dialog to send the
  file as stored. Links made before this change keep sending full metadata.
  Settings › API Tokens marks them *Sends full metadata*, and a switch there
  changes them. Videos and GIFs are still shared as stored.
