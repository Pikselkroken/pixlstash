- Fixed: a Docker container that ran out of disk space on its first start could
  not start again, even with space free. An empty settings file was left behind.
  The next start now writes the settings again.
- Fixed: PixlStash did not start when the name of the folder it is installed in,
  or of a folder above it, had a percent sign. `--help` failed the same way when
  the settings folder had one.
