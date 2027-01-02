- Fixed: an import cut short by a restart or a crash left its uploaded files
  in the library's hidden `.staging` folder for good. PixlStash now removes
  them when it starts, once they are a week old.
