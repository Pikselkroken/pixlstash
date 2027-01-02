- Fixed: a training run that PixlStash picked up again after a restart, and
  that finished just as PixlStash closed, could be marked failed although its
  LoRA had been saved. Closing now waits up to 10 seconds for that run to be
  imported.
