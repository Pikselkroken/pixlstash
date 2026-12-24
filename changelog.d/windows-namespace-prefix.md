- Fixed: on Windows, a folder written with a `\\?\` or `\\.\` prefix, such as
  `\\?\C:\Windows`, is no longer let past the check that keeps PixlStash out of
  system folders, and a reference folder already in use is recognised when
  written that way, including a network share written as `\\.\UNC\server\share`.
