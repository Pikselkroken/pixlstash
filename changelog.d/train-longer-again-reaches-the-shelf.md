- Fixed: a LoRA trained longer more than once from an earlier step did not reach
  the shelf. It does now, also after a try that stopped early. Every older file
  stays on the shelf, named for the take it came from.
- Fixed: when PixlStash closed while a trained LoRA was being copied to the
  shelf, the files that were left never arrived. They are now added at the next
  start.
