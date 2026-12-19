- Fixed: in the desktop app, a failed reinstall of the GPU accelerator in use
  left PixlStash without its server until the app was restarted. The server now
  starts again, on the old accelerator if it is still there, otherwise without
  GPU acceleration.
