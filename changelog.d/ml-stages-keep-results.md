- Fixed: running Detect objects again kept no boxes on a picture whose file
  could not be read that time, whose batch failed, or that the run had not
  reached when it was stopped. Those pictures now keep the boxes they had.
- Fixed: a picture on an unplugged drive was given a tag confidence of zero for
  every tag, for good. It now waits until the drive is back.
