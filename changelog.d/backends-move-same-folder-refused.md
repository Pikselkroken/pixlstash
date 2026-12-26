- Fixed: in the desktop app, choosing a new install location for the compute
  acceleration packs could delete files. A folder of your own inside it that
  has the name of a pack, such as `cu132` or `rocm`, was emptied. The installed
  packs were deleted when the chosen folder was the current one under another
  name. Such a location is now refused, in Settings and in first-run setup, and
  nothing is moved or deleted. Installing a pack also stops when a folder of
  your own has its name in the location you already use.
