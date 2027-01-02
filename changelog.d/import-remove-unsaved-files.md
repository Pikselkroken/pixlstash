- Fixed: an import whose save failed left the files it had already written in
  the library, where the next library scan added them as pictures without the
  import's captions, project or set. Those files are now removed.
