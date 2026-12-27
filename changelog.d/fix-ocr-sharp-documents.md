- Fixed: text was never read from sharp documents and screenshots, such as a
  PDF page saved as a picture, a scan or a screen capture, so a search for
  their words found nothing. After the upgrade, pictures already in the
  library that scored no text are scored again in the background, and the
  pages among them are read. Most pictures hold no text, so this covers nearly
  the whole library. It happens once, and takes from minutes to a few hours on
  a large library. Until it is done, no text is read, not even from pictures
  you have just added.
