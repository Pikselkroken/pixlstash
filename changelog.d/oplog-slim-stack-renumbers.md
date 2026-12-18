- Fixed: moving a picture out of a stack no longer stores a new position for
  every other picture in that stack. The undo history of a library with large
  stacks now grows much more slowly.
- Undo now keeps a stack order you changed after the action, instead of
  putting the old order back.
