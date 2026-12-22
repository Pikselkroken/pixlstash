- Fixed: a picture uploaded with a `.txt` caption file could lose some of its
  tags. The first tag went missing when Windows Notepad had saved the file, and
  tags of four words or more, with brackets, or with accented letters were left
  out. A file with only one tag, such as a trigger word, was not read at all. An
  uploaded caption file now gives the same tags as one in a folder.
