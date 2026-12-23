- Fixed: a snapshot that was cut off when PixlStash stopped could leave large
  files on the drive for good. PixlStash now removes them after a week.
- Fixed: if PixlStash stopped in the middle of a full restore, the newer
  snapshots and the safety snapshot could disappear from the list. They are
  listed again at the next start.
