- Fixed: when the caption model could not load (no network on first run, a
  download that was cut off), every picture waiting for a caption was given an
  empty one and never captioned again. Those pictures now keep waiting, and
  captioning tries again ten minutes later. After three failed tries in a row
  that caption model is not tried again until PixlStash restarts; another
  caption model can still be chosen and used.
