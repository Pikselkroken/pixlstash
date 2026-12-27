- Fixed: Abort on an export only hid the progress card. The server still built
  the whole ZIP, or wrote every picture into the folder and then opened it.
  Abort now stops the export. A folder export keeps the pictures it already
  wrote and says so.
