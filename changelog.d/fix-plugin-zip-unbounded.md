- Fixed: `pixlstash-cli plugins install` unpacked a zip in full before showing
  what it would install, so an archive that unpacks to far more than it weighs
  could fill the disk first. A plugin zip that declares more than 256 MiB
  unpacked is now refused before anything is written.
