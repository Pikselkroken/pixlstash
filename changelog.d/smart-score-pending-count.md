- Fixed: when many pictures were waiting for a Smart score, for example after
  scores were reset for the whole library, each scored batch of pictures
  counted every picture still waiting, so the rescore slowed down as the
  library grew. Each batch now only checks whether one picture still waits.
