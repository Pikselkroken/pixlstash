- Fixed: on macOS and Windows the desktop app could turn remote access on while
  another program used the same port on this computer. A ComfyUI linked to
  PixlStash then sent its requests, with its key, to that program. Remote access
  now stays off, and Settings → Server says why.
