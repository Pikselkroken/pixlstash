- Fixed: restoring a backup whose hub database was damaged could stop with a
  Python traceback instead of a message. Such a backup is now refused with
  "The archived hub is not readable", and nothing is restored.
