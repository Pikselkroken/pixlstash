- Fixed: a workflow saved by a current ComfyUI no longer runs with settings in
  the wrong place. ComfyUI also saves each setting under its name, and
  PixlStash now reads it there. Workflows that use ComfyUI's new LoRA nodes can
  be run too.
- Fixed: a prompt or size typed on a ComfyUI subgraph now reaches every part of
  the workflow that uses it. Some parts ran without it before.
- Fixed: PixlStash can now read more workflows saved by an older ComfyUI. They
  hold an Image Crop or Curve Editor node, or a paid node whose model was
  changed.
