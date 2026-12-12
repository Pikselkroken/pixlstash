- Fixed: a picture could show as changed against a snapshot when only data
  PixlStash recalculates on its own had changed, such as its likeness data,
  thumbnail size, pixel hashes or prompt match. "Restore from snapshot" stayed
  available for it, and the restore preview listed those fields as changed.
  That data is now ignored when a picture is compared with a snapshot.
- After this update, snapshots taken before it list every picture as changed,
  with no changed fields shown, until those snapshots are retired. Snapshots
  from before version 1.5.0 are the exception: each one is checked again the
  first time the "Restore from snapshot" menu compares a picture with it, and
  matches from then on. Snapshots taken after the update are not affected.
