- Fixed: a reference folder that PixlStash is not allowed to read, such as one
  macOS keeps private or one whose Windows permissions leave PixlStash out, no
  longer counts as scanned. It waits and is tried again, so a folder you added
  back still brings its pictures back once access is granted. Such a folder is
  also refused as a model folder, with the reason.
