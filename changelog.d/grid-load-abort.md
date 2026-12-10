- Fixed: switching views while a large view or a search was still loading
  left the old view's reads running, so the new view's pictures waited behind
  them. Starting a new view now cancels the reads of the one it replaces.
