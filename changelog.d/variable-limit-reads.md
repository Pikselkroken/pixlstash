- Fixed: starting PixlStash with `--cleanup-missing-pictures` failed when more
  pictures had lost their files than SQLite can take in one query.
- Fixed: a share link to a very large set could not list the checkpoints, LoRAs
  and tags its filter menus offer.
- Fixed: the menus that add a selection to a project or a person could not load
  when the selection held more pictures than SQLite can take in one query.
- Fixed: restoring more pictures from the Scrapheap at once than SQLite can
  take in one query failed.
