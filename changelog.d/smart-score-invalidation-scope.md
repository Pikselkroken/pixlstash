- Fixed: changing a penalised tag's weight, or the tagger's threshold offset,
  no longer recomputes the smart score of every picture the tagger guessed one
  of those tags for. A guess the tagger did not apply cannot move a smart
  score, so only the pictures the change can affect are recomputed.
