- Fixed: a picture count or stream given text for its `offset` or `limit`, or
  any listing or text search given an `offset` such as `1.0`, failed with a
  server error; it is now refused as invalid or read as the number. A stream
  also given a `limit` no longer skips pictures.
