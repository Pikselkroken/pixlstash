- Fixed: restoring a backup file with a run of zeros where one of the files
  inside it begins, or whose end had been overwritten with zeros, could report
  success after restoring only the pictures before the zeros. Such an archive
  is now refused and nothing is restored.
