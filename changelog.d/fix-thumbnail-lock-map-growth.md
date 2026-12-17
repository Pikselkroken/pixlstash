- Fixed: the server kept a small lock for every picture whose thumbnail it
  built while you scrolled, and freed them only on a library switch, so its
  memory crept up over a long session on a large library. A lock now goes
  once no request is using it.
