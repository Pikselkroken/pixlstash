- Fixed: a share copy, a plugin's PNG output or a downloaded turned PNG of a
  picture whose orientation is in its XMP is no longer turned a second time.
  Share copies and plugin outputs made before the upgrade keep the second
  turn, and so does a turned PNG the server rendered before it, until the
  picture's file changes, as a rotate does.
