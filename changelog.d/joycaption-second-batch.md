- Fixed: JoyCaption did one batch of pictures and then waited forever on a card
  with little memory to spare, such as the smaller model on a 12 GB card or the
  larger one on a 16 GB card. PixlStash counted the memory of the model that was
  already loaded as memory the next batch still needed.
