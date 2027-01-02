- Fixed: undo and redo no longer replace a description that was written since,
  such as one read from an edited caption file. The message after the undo says
  how many pictures kept their newer description.
- Fixed: with caption files switched on, undo and redo of a tag or description
  change now also update the caption files. Before, the files kept the tags and
  text you had just undone.
