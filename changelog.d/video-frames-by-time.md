- Fixed: on a phone video, or any video whose frame rate changes, Extract
  frame in the lightbox now saves the frame you paused on. Face detection and
  tagging now look at the right frames of such a video too, and no longer miss
  its last frame.
- Once this version has opened a library, PixlStash 2.1.0 and older can no
  longer open it. Their face refresh reads video frames the old way and could
  move a person's name to someone else's face.
