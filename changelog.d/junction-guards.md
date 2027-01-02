- Fixed: on Windows, clearing a training run and the one-time clean-up of old
  library snapshots now leave a folder junction alone, as they already did a
  symbolic link, instead of changing files in the folder it points to.
  Deleting a model likewise leaves a folder junction in place of its previews
  folder alone.
- Fixed: on Windows, a library backup refuses a folder junction inside the
  library, as it already refused a symbolic link, instead of packing the folder
  it points to. The scan of a reference folder or of the library folder no
  longer adds new pictures behind a folder junction, as it already did not
  behind a folder symbolic link. Pictures it found there earlier stay.
- Fixed: on Windows with Python 3.11, the model folder tree no longer offers a
  folder junction, and moving a model or folder, removing a folder or making a
  new one refuses a path through one, as on newer Python versions.
