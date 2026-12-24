- Training now keeps checkpoints from the whole run, not only the last four: one
  every 500 steps at first, then one every 250 from half-way. A LoRA is often at
  its best well before the last step, and that version is now there to pick.
- MOSS-Image training runs are shorter, and Krea 2 runs on a small set of
  pictures can be too. Published comparisons found the likeness peaks earlier
  than these recipes stopped.
