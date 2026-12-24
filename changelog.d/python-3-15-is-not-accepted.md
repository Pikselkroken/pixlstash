- Fixed: the Windows server installer accepted Python 3.15, which PixlStash
  cannot run on yet, and then failed without naming the reason. It now says at
  the start that it needs Python 3.11, 3.12, 3.13 or 3.14, and it finds a Python
  3.13 or 3.14 that is installed next to 3.15.
