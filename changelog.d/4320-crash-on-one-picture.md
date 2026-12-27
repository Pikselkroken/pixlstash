- Fixed: a picture or video that crashes PixlStash while it is prepared for
  search no longer does so at every start. PixlStash reads the pictures it was
  working on one at a time after a crash. One that crashes it twice is left out
  of background work, and the log names it. It is tried again when its file
  changes, or after an update of a library that reads pictures.
- PixlStash now keeps a crash log, `crash.log`, in its settings folder. Add it
  to a bug report about a crash.
