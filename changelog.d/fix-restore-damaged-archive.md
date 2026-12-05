- Fixed: restoring a backup file that was cut short, or damaged where one of
  the files inside it begins, could report success after restoring only the
  pictures before that point. Such an archive is now refused and nothing is
  restored.
