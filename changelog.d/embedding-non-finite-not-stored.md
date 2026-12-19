- Fixed: a picture the image model gave an invalid (NaN) embedding was stored
  with it, read back as unscored and embedded again on every background pass,
  keeping the GPU busy. Such a picture is now left unembedded until a restart,
  with a warning in the log.
