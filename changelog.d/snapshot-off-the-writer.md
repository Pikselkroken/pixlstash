- Edits, tags and imports wait less while a snapshot is taken. They now wait
  only while the library's database is read and copied, not while the copy is
  cleaned and compressed.
