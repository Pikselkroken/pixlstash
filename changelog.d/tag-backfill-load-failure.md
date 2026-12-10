- Fixed: when the PixlStash tagger could not be loaded, or failed partway
  through a batch, the background pass that fills in tag confidences for older
  pictures gave every picture it had not scored a confidence of zero for all
  its tags, and never looked at them again. It now leaves those pictures alone
  and tries again ten minutes later. Only a picture whose file cannot be read
  as an image still gets the zero.
