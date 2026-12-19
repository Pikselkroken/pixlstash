- Fixed: text was never read from sharp documents and screenshots, such as a
  PDF page saved as a picture, a scan or a screen capture, so a search for
  their words found nothing. After the upgrade, pictures already in the
  library that scored no text are scored again in the background, and the
  pages among them are read.
