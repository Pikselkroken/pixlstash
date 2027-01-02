- Fixed: after an update, PixlStash upgraded a library's database in place even
  on a drive too full to finish. It now checks first: with less free space than
  the database's size and half again (at most 100 MB more), it does not open
  the library, and says how much space it needs.
