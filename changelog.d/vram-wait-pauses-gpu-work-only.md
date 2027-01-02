- Fixed: while a training or ComfyUI run waited for room on the graphics card,
  all background work stopped, sometimes for a whole night. Now only the work
  that needs the graphics card waits. Watch folder imports, thumbnails, file
  checks and folder scans go on.
