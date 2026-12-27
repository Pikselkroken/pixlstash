- The desktop app now checks that the NVIDIA GPU pack has every library the
  models need. Packs installed by version 2.0 or earlier on Windows, and by
  version 2.1.0 on Linux, lack some. PixlStash turns such a pack off, tells you,
  and runs on the CPU. Remove the pack in Settings and install it again to use
  the GPU.
