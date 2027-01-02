- Fixed: if the library's `.pixlstash-share` folder was a link, copying or
  dragging pictures out could delete folders where it pointed whose names
  looked like old share batches, such as a training job's folder. A share
  folder that is a link is now left alone, and the pictures are handed over
  from the staging folder instead.
