- Fixed: reading a picture's embedding over the API before it was worked out
  (`GET /pictures/{id}/image_embedding`, and the same for `text_embedding` and
  `likeness_parameters`) failed with a server error. It now reads as null.
