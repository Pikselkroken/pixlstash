- Fixed: when face detection failed on one picture, every picture scanned with
  it (up to 100) was recorded as having no faces and never scanned again. Only
  the picture that fails is recorded that way now.
