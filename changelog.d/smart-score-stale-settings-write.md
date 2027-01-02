- Fixed: changing a penalised tag's weight or the tagger threshold offset while
  Smart scores were still being worked out could leave some pictures with a
  Smart score based on the old setting, and it was never worked out again.
