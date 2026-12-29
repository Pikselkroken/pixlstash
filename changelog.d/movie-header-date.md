- Fixed: a picture with no date in its EXIF data, or a video, could be dated
  decades wrong (to 1935, say) from bytes that only happened to look like a
  video's recording time. A video's date now comes from its movie header alone.
  A video from a recorder that counts its time from 1970 also gets the right
  date now, instead of one in the 1950s.
