- Fixed: a new weight for a penalised tag, or a new threshold offset for the
  tagger, no longer recomputes the smart score of a picture where the tagger
  only guessed that tag and did not add it. Such a guess cannot move the score.
