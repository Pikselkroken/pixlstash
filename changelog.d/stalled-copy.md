- Fixed: a watch folder set to delete originals now waits until a file has not
  changed for one minute before it imports and deletes it. Before, it waited two
  seconds, so a video whose copy stalled could be deleted before it was
  complete. A copy that stalls for longer than a minute is still at risk. If a
  copy goes on while its file is imported, the original is kept. The first part
  then stays in the library next to the finished picture.
