- Fixed: when the PixlStash tagger could not be loaded, or failed partway
  through a batch, the background pass that fills in tag confidences for older
  pictures gave every picture it had not scored a confidence of zero for all
  its tags, and never looked at them again. It now leaves those pictures alone
  and tries again ten minutes later. A picture still gets the zero when its
  file cannot be read as an image, or when the tagger has failed on it three
  times. A tagger that keeps failing for every picture still gives one
  picture the zero after every three failed passes, about one every half hour.
