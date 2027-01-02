- Fixed: an HDR video, such as a phone clip, got a washed-out thumbnail,
  lightbox poster and storyboard, and so did a frame extracted from it and a
  filtered copy of it. They now keep the colours you see when it plays, when the
  ffmpeg PixlStash uses has the zscale filter. Other videos are unchanged. Clips
  already in the library keep the thumbnail and storyboard they have.
