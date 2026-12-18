- Fixed: a LoRA trained with the Prodigy optimizer barely learned, because it
  was handed the recipe's learning rate, thousands of times smaller than the
  one Prodigy expects. A Prodigy run now always uses Prodigy's own, and the
  Train dialog's Learning rate row says so.
