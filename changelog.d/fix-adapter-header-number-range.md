- Fixed: a .safetensors adapter whose metadata gave an absurdly large or
  infinite training step, or an infinite tag count, made the scan of its whole
  model folder fail. The step is now left blank and the count ignored.
