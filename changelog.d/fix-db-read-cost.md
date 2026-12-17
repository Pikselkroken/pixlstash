- Fixed: Undo and redo stay quick on a long edit history. Each undo, each redo
  and each change you made read the whole history to find one entry, so they
  slowed down as the history grew.
