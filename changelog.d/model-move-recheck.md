- Fixed: moving a model folder to another drive could delete the original
  when a folder on the way to the new place was replaced by a link back to
  the original during the move. The original is now kept, and the move
  says why.
- Fixed: in the same case, a model move that failed after copying to
  another drive could delete the original instead of its copy.
