- Fixed: the background check for pictures to scan for faces read every
  picture's full row each time it ran, even when every picture had been
  scanned. It now reads only the pictures with no faces.
