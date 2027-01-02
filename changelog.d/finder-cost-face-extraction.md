- Fixed: the background check for pictures to scan for faces read every
  picture's full row each time it ran, even when every picture had been
  scanned. It now reads only the pictures with no faces.
- Fixed: the background check for pictures to score for quality, and its
  count, read every picture's full row each time they ran, even when every
  picture had a score. They now read only the pictures without one.
- Fixed: the background check for pictures missing tag predictions read every
  picture's full row each time it ran, even when none was missing. It now
  reads only the pictures with no predictions.
