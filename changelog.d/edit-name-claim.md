- Fixed: two edits of one reference-folder picture saved at the same moment
  each keep their own file. One of them could take the other's `_edit` name,
  and its bytes were then never written.
