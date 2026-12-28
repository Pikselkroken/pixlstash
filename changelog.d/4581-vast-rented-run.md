- Added: Start now trains on a rented Vast.ai GPU when Vast.ai is chosen.
  PixlStash rents the quoted machine, trains, puts the LoRA on the model shelf
  and destroys the machine. A rented machine also destroys itself when
  PixlStash has not been heard from for a time you choose, 2 hours by default.
- Added: Settings › Training can store your own HuggingFace token for
  training on this computer.
- Changed: Settings' AI-toolkit tab is now Training. It says where training
  runs, where trained LoRAs go, and holds the HuggingFace token; AI-toolkit's
  setup is one row, only needed to train on this computer.
- Added: you can choose where trained LoRAs go, local or rented. By default
  they go to PixlStash's own folder, and a folder this computer cannot use now
  says so with a way out. Linking an AI-toolkit checkout no longer decides it.
