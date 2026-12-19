- Fixed: when a workflow run or a training run took over the graphics card
  while PixlStash was finding faces again (after a switch of face model, or for
  *Detect faces again*), the pictures it had not reached yet lost their faces,
  and after a switch of face model the people named on them too. Those
  pictures now keep their faces as they were.
