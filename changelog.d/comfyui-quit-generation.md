- Fixed: after PixlStash quit ComfyUI to make room for training, a ComfyUI
  started again at the same address could be taken to keep the old one's
  memory after clearing, so PixlStash could ask to quit it when clearing its
  memory would have made enough room.
