- Fixed: a search made while models were being unloaded (with "keep models in
  memory" off, or to make room for a training run or ComfyUI) could fail, or
  quietly lose its CLIP matches.
