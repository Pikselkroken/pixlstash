- Fixed: a 16-bit greyscale, CMYK or transparent picture was searched, compared
  with other pictures and scored for looks in the wrong colours. New pictures
  are now read in the colours you see, with white behind a transparent one. So
  is a picture uploaded to a likeness or face search. Pictures already in the
  library keep their old values until they are read again. Until then, an old
  transparent or CMYK picture is not an exact match when you upload the same
  file to a search.
