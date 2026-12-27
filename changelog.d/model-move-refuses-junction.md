- Fixed: moving a model folder, a training previews folder or the face
  recognition models to another drive no longer turns a Windows junction inside
  it into a copy of what the junction points to. That folder now stays where it
  was and the move names the junction, so it can be removed or replaced first.
