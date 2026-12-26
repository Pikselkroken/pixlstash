- Fixed: when copying the AuraFace face model into place stopped part-way (a
  full disk, for example), the half-copied folder counted as installed, so
  faces could be stored without the data that groups them by person, or face
  detection never started. The files now go into a temporary folder first and
  move into place once all of them are there, so an interrupted copy is
  downloaded again.
