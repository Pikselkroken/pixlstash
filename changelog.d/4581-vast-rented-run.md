- Added: Start now trains on a rented Vast.ai GPU when Vast.ai is chosen.
  PixlStash rents the quoted machine, trains, puts the LoRA on the model shelf
  and destroys the machine. A rented machine also destroys itself when
  PixlStash has not been heard from for a time you choose, 2 hours by default.
- Added: Settings › Training can store your own HuggingFace token for
  training on this computer.
