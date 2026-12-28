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
- Added: a rented run goes on while your computer sleeps. Its machine stops
  itself once the run has ended and keeps the results, and PixlStash collects
  them when it is back. Each run is limited by cost or by time, and the
  machine stops itself at that limit.
- Added: recipes whose model needs a HuggingFace licence can now be trained.
  Train a LoRA links to the model's page to accept it with your own account
  and checks it with your token. A rented machine gets your token only if you
  allow it in Vast.ai settings.
