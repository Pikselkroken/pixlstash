- Fixed: with two or more NVIDIA cards and `CUDA_VISIBLE_DEVICES` set to a
  number, PixlStash could measure one card and run on another. The number now
  always means the card that `nvidia-smi` shows under it. If PixlStash now runs
  on the wrong card, change the number.
