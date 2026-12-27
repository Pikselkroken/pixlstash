- Fixed: restoring a single picture, set or other item from a snapshot could
  change a locked set: it could put a picture back into a set locked since,
  overwrite a picture a locked set holds, or rename a locked set. Such a
  restore is now refused and changes nothing.
