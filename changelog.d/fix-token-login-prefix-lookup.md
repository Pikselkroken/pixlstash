- Fixed: signing in with a token checked it against every saved token, about
  0.15 s each, so a wrong token cost more the more share links and keys were
  saved. It is now found by its prefix like every other token check.
