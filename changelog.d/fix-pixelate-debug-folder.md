- Fixed: the Pixelate filter's debug option, available only through the API,
  wrote a tinted copy of each picture to fixed names in the shared /tmp
  folder, readable by other accounts on the machine. Its masks now go to a new
  folder only the server's account can open, named in the server log.
