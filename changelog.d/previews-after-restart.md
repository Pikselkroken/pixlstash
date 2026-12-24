- Fixed: a LoRA run that draws its previews after training now draws them even
  if PixlStash was restarted while it trained. Before, such a run ended with no
  previews at all. A run whose training ends while PixlStash is closed is still
  imported without them.
- Fixed: a run you stopped and then trained longer now also draws the previews
  for the checkpoints it had when you stopped it.
