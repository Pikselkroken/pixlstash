- Fixed: PixlStash now reads the LoRAs in ComfyUI's newer "Load LoRA (Model)"
  and "Load LoRA (Text Encoder)" nodes. They show in a picture's recipe and can
  be changed before a run, and a missing file is found before the run starts. A
  LoRA that belongs to a person is no longer saved in a workflow that loads it
  this way.
