- Fixed: `pixlstash libraries restore` could go ahead while PixlStash was
  running but idle, and replace the user database under the running server. It
  now refuses until PixlStash is stopped.
