- Fixed: switching library while a LoRA was training left the run unwatched.
  The trainer kept going, its claim on the graphics card was given to the
  other library's work, and the LoRA was not imported until the first library
  was opened again. The switch is now refused, naming the run, until it
  finishes or is stopped. A run still waiting its turn counts too.
