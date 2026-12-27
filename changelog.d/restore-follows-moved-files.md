- Restoring a snapshot keeps pictures whose files were moved after it was made,
  for example by renaming a project or changing the folder layout. They used to
  be treated as deleted: the restore left them out, and the next scan added them
  again without their score, tags and sets. If most files had moved, the restore
  refused to run.
- After a full restore, pictures on an unplugged drive below a reference folder
  are no longer taken for deleted.
- A reference folder whose original files are protected from deletion keeps that
  protection after a full restore, also when the snapshot is older than the
  protection.
