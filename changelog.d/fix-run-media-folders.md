- Fixed: a folder on a removable drive that Linux mounts under `/run/media`
  (Fedora, Arch, openSUSE) was refused as a restricted system directory. It
  can now be a library, watch, reference or model folder, or an export
  destination, as it already could under `/media` on Debian and Ubuntu.
