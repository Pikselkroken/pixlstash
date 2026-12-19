- Fixed: a PNG whose generation tool wrote a large compressed workflow (over
  1 MiB of text) is now imported. PixlStash skips that one piece of metadata
  and logs a warning naming the file, instead of refusing the picture.
