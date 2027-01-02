- Fixed: a run stopped, or aborted, just as it left the GPU wait and was being
  sent to ComfyUI was not stopped: the stop said nothing was stopped and the
  run went on to draw. It is now stopped as soon as ComfyUI has it.
