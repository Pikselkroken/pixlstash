- Fixed: while a picture was set aside, before its quality score, because its
  drive was unplugged or its file could not be read, the Likeness params row in
  the Tasks panel never finished and no pictures were compared for likeness, so
  likeness groups and near-duplicates stopped updating. That picture no longer
  counts as work left.
