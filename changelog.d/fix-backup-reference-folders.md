- Fixed: `pixlstash libraries backup` and `restore` never warned that the
  library's reference folders are not in the archive. The backup looked for
  them under the wrong table name and always found none.
