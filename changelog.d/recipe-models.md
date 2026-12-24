- Fixed: a saved recipe now runs on the model it was saved with. Opening it from
  the Recipes tab used the workflow's own checkpoint instead. Replacing a recipe
  now also replaces its model, and the same look on another checkpoint can be
  saved as its own recipe.
- Fixed: a recipe saved after you emptied the negative prompt now runs without
  one. It went back to the workflow's own negative prompt.
