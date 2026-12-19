- Fixed: an id too large for the database, such as `1e999` or a number past
  the 64-bit integer range, made the server answer with a server error in many
  requests that change pictures, sets, people or stacks. Those requests are
  now refused as invalid.
