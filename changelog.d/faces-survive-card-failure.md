- Fixed: when the graphics card failed while PixlStash was looking for faces,
  every picture in that batch was recorded as having no faces and never scanned
  again. After a switch of face model or *Detect faces again*, their faces and
  the people named on them were removed. Those pictures now keep their faces
  and are tried again later.
