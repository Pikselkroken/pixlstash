- Fixed: a plugin run or ComfyUI import that failed part way left the files it
  had already written, and the next scan added them as pictures without their
  source, set or stack. Those files are now removed.
