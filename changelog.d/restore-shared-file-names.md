- Fixed: restoring a snapshot could bring a deleted picture back with the file
  of another picture that had taken over its file name since. Such a picture now
  counts as missing and is left out.
- Fixed: a picture on a network share that dropped out for a moment could be
  removed from the library as if you had deleted its file, together with its
  score, tags and sets. PixlStash now looks for the file again once the share
  answers.
