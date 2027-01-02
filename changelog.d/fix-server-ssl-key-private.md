- Fixed: on Linux and macOS, a generated self-signed HTTPS key and any folder
  created for it were saved with permissions that let other accounts on the
  machine read them. They are now private to the account that runs PixlStash.
- Fixed: with HTTPS on, PixlStash overwrote your own private key when the
  certificate file was missing. It now makes a key and certificate only when
  both are missing. When one is missing, it stops and names the file.
- Fixed: when the disk was full, a cut HTTPS key or certificate could stay and
  stop every later start.
