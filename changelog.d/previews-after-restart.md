- Fixed: a LoRA run that draws its previews after training now draws them even
  if PixlStash was restarted while it trained. Before, such a run ended with no
  previews at all.
- Fixed: a run you stopped and then trained longer now also draws the previews
  for the checkpoints it had when you stopped it.
