- Fixed: running Detect objects again kept no boxes on a picture whose file
  could not be read that time, whose batch failed, or that the run had not
  reached when it was stopped. Those pictures now keep the boxes they had.
- Fixed: a picture on an unplugged drive was given a tag confidence of zero for
  every tag, for good. It now waits until the drive is back.
- Fixed: reading text in pictures failed at every start when a batch held only
  pictures whose files had been deleted. Those pictures are now stored as
  having no text.
