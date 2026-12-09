- Fixed: a picture could show as changed against a snapshot when only its
  likeness data had been recalculated. "Restore from snapshot" stayed available
  for it, and the restore preview listed likeness fields as changed. Likeness
  data is now ignored when a picture is compared with a snapshot.
