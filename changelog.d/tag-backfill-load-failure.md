- Fixed: when the PixlStash tagger could not be loaded, the background pass
  that fills in tag confidences for older pictures gave every picture it
  reached a confidence of zero for all its tags, and never looked at them
  again. It now leaves those pictures alone and tries again ten minutes later.
