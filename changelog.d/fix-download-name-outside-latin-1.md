- Fixed: opening a picture full size failed when its original file name had
  characters outside Western European ones (Japanese, Greek, emoji...), and
  so did exporting a project named that way. The name is now sent
  percent-encoded, the way other downloads already send it.
