- Fixed: face detection could stay broken after the first download of its model
  was interrupted, for example by a full disk or a restart. PixlStash now
  notices that the model is incomplete and downloads it again.
