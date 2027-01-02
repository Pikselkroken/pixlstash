- Fixed: with a GPU memory limit set, captioning could start a batch of pictures
  larger than the limit allows, run out of GPU memory and carry on on the much
  slower CPU. Florence-2 now reserves the memory a caption batch actually uses.
