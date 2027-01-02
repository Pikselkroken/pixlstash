- Fixed: when the GPU ran out of memory while tagging, the PixlStash tagger
  moved to the CPU and was loaded there again every time until PixlStash
  restarted. It now tries the GPU again the next time it is loaded after being
  released: when "Keep models in memory and VRAM" is off, or when PixlStash
  makes room on the GPU for another program.
