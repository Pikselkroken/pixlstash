- Fixed: a caption file that another tool saved in an older text encoding (for
  example Windows-1252) was not updated when the picture's tags or description
  changed, and its accented characters were read in as `�`. PixlStash now reads
  them as they were written, and saves the file back in UTF-8 with the same
  text. A file whose characters were already read in as `�` is left as it is,
  and the server log says why.
