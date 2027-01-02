- Fixed: a video made of millions of tiny container elements took minutes to
  read for its embedded workflow, at import and whenever its metadata was read
  again. Such a file is now read as carrying none.
