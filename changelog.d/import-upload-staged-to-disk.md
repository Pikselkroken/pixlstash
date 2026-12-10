- Fixed: importing pictures writes each uploaded file to disk as it arrives
  instead of holding the whole upload in memory until the import ends. A
  disk that fills while receiving the upload is reported as such.
