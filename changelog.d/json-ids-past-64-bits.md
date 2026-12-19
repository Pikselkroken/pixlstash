- Fixed: an id too large for the database, such as `1e999` or a number past
  the 64-bit integer range, in a request that changes pictures, sets, people
  or stacks made the server answer with a server error. Such a request is now
  refused as invalid.
