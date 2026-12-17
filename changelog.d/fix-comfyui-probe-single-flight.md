- Fixed: the training runs page and a run's live view no longer freeze for up
  to ten seconds at a time while ComfyUI is not answering.
- Fixed: after you change the ComfyUI address, PixlStash no longer judges the
  new ComfyUI by answers from the old one. It could take a local ComfyUI for a
  remote one for a minute, and when asked to make room for training it could
  quit the old ComfyUI in the middle of a job.
