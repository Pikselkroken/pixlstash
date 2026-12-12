- Fixed: "Use this step" in Training runs could refuse a step still attached
  to a deleted set, yet take the run's LoRA off the set it trained for and make
  the refused step the run's cover on the model shelf. A refused step now
  changes nothing.
