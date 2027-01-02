- Fixed: the same new picture arriving twice at once (two uploads, an upload
  and a watched folder, or ComfyUI and a plugin) could be added to the
  library twice. Imports now check for and add a new file one at a time, so
  the second one finds the first.
