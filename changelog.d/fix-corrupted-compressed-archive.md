- Fixed: a compressed library backup or vault snapshot with a byte changed on
  disk could be restored without any error, with a wrong picture or database in
  it. Backups and snapshots now carry a checksum, so such a file is refused and
  nothing is restored. Files written before this release have no checksum and
  restore as before.
