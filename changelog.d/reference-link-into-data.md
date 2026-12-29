- Fixed: a file in a reference folder that is a link into a library's folder,
  PixlStash's own settings or data folder, or a system folder (such as `/etc`)
  is no longer indexed, thumbnailed or served, so whoever can write to the
  reference folder cannot expose those files, for example through a share
  link. You can still open a link to anywhere else. A share link still shows
  only files inside the library and its reference folders.
