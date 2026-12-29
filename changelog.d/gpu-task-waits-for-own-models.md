- Fixed: on a GPU with little memory, some background work could wait until you
  restarted PixlStash, because PixlStash's own idle models filled the card.
  Search by description then missed new pictures. PixlStash now unloads its
  idle models for the next work. Tags and captions also stay on the GPU then,
  where they moved to the much slower CPU before.
