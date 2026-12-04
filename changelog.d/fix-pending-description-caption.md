- Fixed: a picture whose description was still being generated gave an
  internal `__description::` marker as its caption to an export or a training
  dataset captioned by description, to the Train dialog's sample prompts and
  checks, and to an image plugin. It now counts as having no description, so
  an export falls back to its tags.
