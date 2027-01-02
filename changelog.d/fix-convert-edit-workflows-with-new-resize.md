- Fixed: "Convert to Inpainting" works with ComfyUI's own Qwen Image Edit
  workflows. It refused them because of the node that resizes the picture. The
  size set in ComfyUI's newer resize node is now kept as well.
