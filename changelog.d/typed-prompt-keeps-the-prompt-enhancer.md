- Fixed: a prompt typed in the Run window skipped the prompt enhancer of most
  current ComfyUI templates, such as Ideogram 4.6, FLUX.3 Klein and MiniMax H3.
  The enhancer now rewrites the typed prompt, the window opens with the
  workflow's own prompt, and Enhance prompt can switch the enhancer off.
- Fixed: a run could fail, or lose a part of its workflow, when the prompt was
  empty or began with a digit and the enhancer's text also fed the negative
  prompt.
