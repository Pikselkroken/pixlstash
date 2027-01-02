- Fixed: a .safetensors file whose header declared absurdly large tensor shapes
  could freeze the server for minutes on every model folder scan, or make the
  scan of its whole folder fail. Such a file is now counted as unmeasurable.
