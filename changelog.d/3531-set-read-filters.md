- Reading a picture set through the API (`GET /picture_sets/{id}`) now applies
  every filter the picture list offers, as the grid's set view does, and
  answers a filter the picture list does not offer, such as `full_sha`, with an
  error where it used to ignore it.
