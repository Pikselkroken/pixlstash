- Fixed: `pixlstash libraries restore` checked that PixlStash was stopped only
  before asking to go ahead, so a server started while the question waited or
  the archive unpacked had the user database replaced under it.
