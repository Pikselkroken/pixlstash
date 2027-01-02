- Fixed: a .safetensors file whose header claimed to be gigabytes long was read
  whole into memory each time a model folder scan or the downloads folder
  checked whether it had finished arriving. A header past the 16 MiB the model
  reader accepts is now refused without reading it.
