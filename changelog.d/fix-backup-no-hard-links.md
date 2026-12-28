- Fixed: `pixlstash libraries backup` failed at the very end, after writing the
  whole archive, when the destination was a drive without hard links, such as
  a USB stick formatted as exFAT or FAT32, or some network shares.
