- Fixed: on a GPU with little memory, some background work could wait until you
  restarted PixlStash, because PixlStash's own idle models filled the card.
  Search by description then missed new pictures. PixlStash now unloads its
  models when such work has waited for about 30 seconds.
